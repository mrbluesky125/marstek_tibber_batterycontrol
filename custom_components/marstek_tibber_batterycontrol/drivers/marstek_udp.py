"""Local WLAN UDP JSON-RPC driver for Marstek Venus E 3.0 (Open API Port 30000)."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from dataclasses import dataclass
from typing import Any

from ..const import (
    DEFAULT_MARSTEK_PORT,
    MARSTEK_DISCOVERY_TIMEOUT_SECONDS,
    MARSTEK_INTER_REQUEST_DELAY_SECONDS,
    MARSTEK_MIN_SET_MODE_INTERVAL_SECONDS,
    MARSTEK_OFFLINE_FAILURE_THRESHOLD,
    MARSTEK_PASSIVE_CD_TIME_SECONDS,
    MARSTEK_PASSIVE_REFRESH_INTERVAL_SECONDS,
    MARSTEK_UDP_RETRIES,
    MARSTEK_UDP_TIMEOUT_SECONDS,
)
from ..core.metrics import ChannelMetricsSnapshot, ChannelMetricsTracker
from ..core.models import (
    BatteryCommand,
    BatteryStatus,
    ControlAction,
    ControllerConfig,
    DischargeMode,
)
from .base import BatteryDriverError

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DiscoveredMarstekDevice:
    """Marstek battery discovered on the local network via UDP broadcast."""

    host: str
    port: int = DEFAULT_MARSTEK_PORT
    device: str = "Marstek"
    firmware: str | None = None
    ble_mac: str | None = None
    wifi_mac: str | None = None
    wifi_name: str | None = None

    @property
    def display_label(self) -> str:
        """Return a concise label for the Home Assistant config flow dropdown."""
        parts = [self.device or "Marstek"]
        if self.firmware:
            parts.append(f"FW {self.firmware}")
        return f"{' · '.join(parts)} ({self.host})"


class _SingleReplyUdpProtocol(asyncio.DatagramProtocol):
    """Minimal asyncio UDP protocol waiting for the first valid JSON datagram."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.future: asyncio.Future[bytes] = loop.create_future()
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self.future.done() and data:
            self.future.set_result(data)

    def error_received(self, exc: Exception) -> None:
        if not self.future.done():
            self.future.set_exception(exc)


class _DiscoveryUdpProtocol(asyncio.DatagramProtocol):
    """Collects Marstek.GetDevice broadcast replies on the local LAN."""

    def __init__(self, default_port: int) -> None:
        self._default_port = default_port
        self.devices_by_host: dict[str, DiscoveredMarstekDevice] = {}

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return

        # Ignore echoed broadcast requests (which contain "method" and no "result")
        result = payload.get("result")
        if not isinstance(result, dict):
            return

        host = str(result.get("ip") or "").strip() or addr[0]
        if not host:
            return

        device_name = str(result.get("device") or "Marstek").strip() or "Marstek"
        ver_raw = result.get("ver")
        firmware = str(ver_raw).strip() if ver_raw is not None and str(ver_raw).strip() else None
        ble_mac = str(result.get("ble_mac") or "").strip() or None
        wifi_mac = str(result.get("wifi_mac") or "").strip() or None
        wifi_name = str(result.get("wifi_name") or "").strip() or None

        self.devices_by_host[host] = DiscoveredMarstekDevice(
            host=host,
            port=self._default_port,
            device=device_name,
            firmware=firmware,
            ble_mac=ble_mac,
            wifi_mac=wifi_mac,
            wifi_name=wifi_name,
        )


async def async_discover_marstek_devices(
    *,
    port: int = DEFAULT_MARSTEK_PORT,
    timeout_s: float = MARSTEK_DISCOVERY_TIMEOUT_SECONDS,
    broadcast_addr: str = "255.255.255.255",
    bind_host: str = "0.0.0.0",
    local_port: int = 0,
) -> list[DiscoveredMarstekDevice]:
    """Broadcast ``Marstek.GetDevice`` over UDP to discover local Marstek batteries.

    Returns a deduplicated list sorted by IP address. Network errors are caught
    silently so setup still succeeds in restricted/containerized networks.
    """
    probe = json.dumps(
        {"id": 1, "method": "Marstek.GetDevice", "params": {"ble_mac": "0"}},
        separators=(",", ":"),
    ).encode("utf-8")

    loop = asyncio.get_running_loop()
    protocol = _DiscoveryUdpProtocol(default_port=int(port))
    sock: socket.socket | None = None
    transport: asyncio.DatagramTransport | None = None

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setblocking(False)
        sock.bind((bind_host, int(local_port)))

        transport, _ = await loop.create_datagram_endpoint(
            lambda: protocol,
            sock=sock,
        )
        sock = None  # owned by transport now

        total_wait = max(0.1, float(timeout_s))
        first_wait = min(0.5, total_wait * 0.4)
        remaining_wait = max(0.0, total_wait - first_wait)

        transport.sendto(probe, (broadcast_addr, int(port)))
        await asyncio.sleep(first_wait)
        # Send a second probe because Wi-Fi UDP broadcast frames can be missed once
        transport.sendto(probe, (broadcast_addr, int(port)))
        if remaining_wait > 0:
            await asyncio.sleep(remaining_wait)
    except OSError as err:
        _LOGGER.debug(
            "Marstek UDP LAN discovery skipped/failed (%s:%s): %s",
            broadcast_addr,
            port,
            err,
        )
    finally:
        if transport is not None:
            transport.close()
        elif sock is not None:
            sock.close()

    return sorted(protocol.devices_by_host.values(), key=lambda d: d.host)


_STALE_STATUS_GRACE_SECONDS = 300.0
_PASSIVE_POWER_CHANGE_DEADBAND_W = 25


class MarstekUdpDriver:
    """Async local UDP JSON-RPC client for the Marstek Venus E 3.0 Open API.

    Design safeguards based on Venus E 3.0 firmware behavior:
    - Strictly sequential & globally paced requests via ``asyncio.Lock`` (default 0.8 s
      minimum spacing across all RPCs including ``ES.SetMode``) to prevent Wi-Fi
      socket buffer lockups on the ESP32.
    - One automatic retry on transient UDP packet loss before reporting an error.
    - Uses monotonically increasing integer JSON-RPC IDs (some Venus E 3.0 firmwares
      reject string IDs).
    - Reads ``ES.GetMode`` first and supplements with ``ES.GetStatus``; preserves
      recent ``operating_mode`` / ``ct_connected`` on partial timeouts and requires
      consecutive full poll failures before marking the battery offline.
    - Enforces ``dry_run=True`` strictly: never transmits ``ES.SetMode`` during
      simulation, while returning the exact payload that would be sent in live mode.
    - Deduplicates unchanged ``Auto`` and ``Passive`` writes (refreshing ``Passive``
      only every 120 s well inside the 360 s ``cd_time`` watchdog, or immediately on
      mode/power change or observed battery mode drift).
    """

    def __init__(
        self,
        *,
        host: str | None,
        port: int = DEFAULT_MARSTEK_PORT,
        timeout_s: float = MARSTEK_UDP_TIMEOUT_SECONDS,
        retries: int = MARSTEK_UDP_RETRIES,
        inter_request_delay_s: float = MARSTEK_INTER_REQUEST_DELAY_SECONDS,
        min_set_mode_interval_s: float = MARSTEK_MIN_SET_MODE_INTERVAL_SECONDS,
        passive_cd_time_s: int = MARSTEK_PASSIVE_CD_TIME_SECONDS,
        passive_refresh_interval_s: float = MARSTEK_PASSIVE_REFRESH_INTERVAL_SECONDS,
        offline_failure_threshold: int = MARSTEK_OFFLINE_FAILURE_THRESHOLD,
    ) -> None:
        """Initialize the Marstek Venus E 3.0 UDP driver."""
        self._host = host.strip() if isinstance(host, str) else ""
        self._port = int(port)
        self._timeout_s = float(timeout_s)
        self._retries = max(0, int(retries))
        self._inter_request_delay_s = max(0.0, float(inter_request_delay_s))
        self._min_set_mode_interval_s = max(0.0, float(min_set_mode_interval_s))
        self._passive_cd_time_s = max(30, int(passive_cd_time_s))
        self._passive_refresh_interval_s = max(
            0.0, min(float(passive_refresh_interval_s), self._passive_cd_time_s * 0.5)
        )
        self._offline_failure_threshold = max(1, int(offline_failure_threshold))

        self._lock = asyncio.Lock()
        self._next_id = 1
        self._last_rpc_monotonic: float = 0.0
        self._last_set_mode_monotonic: float = 0.0
        self._last_live_mode: str | None = None
        self._last_live_power_w: int | None = None
        self._last_observed_mode: str | None = None
        self._last_good_status: BatteryStatus | None = None
        self._last_good_monotonic: float = 0.0
        self._consecutive_failures: int = 0
        self._metrics = ChannelMetricsTracker()

    @property
    def host(self) -> str:
        """Return configured battery IP/hostname (empty string if offline)."""
        return self._host

    @property
    def port(self) -> int:
        """Return configured UDP port."""
        return self._port

    @property
    def is_configured(self) -> bool:
        """Return True if a physical Marstek host address is configured."""
        return bool(self._host)

    @property
    def consecutive_failures(self) -> int:
        """Return consecutive full-poll UDP failures since the last successful reply."""
        return self._consecutive_failures

    def get_metrics(self) -> ChannelMetricsSnapshot:
        """Return an immutable snapshot of Marstek UDP packet/rate/latency metrics."""
        return self._metrics.snapshot()

    def reset_live_state(self) -> None:
        """Reset cached live mode/rate-limit state when toggling simulation or override."""
        self._last_live_mode = None
        self._last_live_power_w = None
        self._last_set_mode_monotonic = 0.0

    def _allocate_id(self) -> int:
        """Return the next positive integer JSON-RPC message ID."""
        msg_id = self._next_id
        self._next_id = 1 if self._next_id >= 60000 else self._next_id + 1
        return msg_id

    async def _send_rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send a paced UDP JSON-RPC request (with retry on packet loss) and parse result."""
        if not self.is_configured:
            raise BatteryDriverError("Marstek host is not configured")

        last_err: BatteryDriverError | None = None
        async with self._lock:
            loop = asyncio.get_running_loop()
            for attempt in range(self._retries + 1):
                if attempt > 0:
                    self._metrics.record_retry(method=method)

                if self._inter_request_delay_s > 0 and self._last_rpc_monotonic > 0:
                    elapsed = time.monotonic() - self._last_rpc_monotonic
                    if elapsed < self._inter_request_delay_s:
                        await asyncio.sleep(self._inter_request_delay_s - elapsed)

                payload = {
                    "id": self._allocate_id(),
                    "method": method,
                    "params": params,
                }
                encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")

                protocol = _SingleReplyUdpProtocol(loop)
                transport: asyncio.DatagramTransport | None = None
                send_started = time.monotonic()
                try:
                    transport, _ = await loop.create_datagram_endpoint(
                        lambda p=protocol: p,
                        remote_addr=(self._host, self._port),
                    )
                    send_started = time.monotonic()
                    transport.sendto(encoded)
                    self._metrics.record_tx(method=method, nbytes=len(encoded))
                    raw = await asyncio.wait_for(protocol.future, timeout=self._timeout_s)
                except TimeoutError as err:
                    self._metrics.record_timeout(method=method)
                    last_err = BatteryDriverError(
                        f"UDP timeout waiting for {method} from {self._host}:{self._port}"
                    )
                    last_err.__cause__ = err
                except OSError as err:
                    self._metrics.record_error(method=method)
                    last_err = BatteryDriverError(
                        f"UDP network error for {method} ({self._host}:{self._port}): {err}"
                    )
                    last_err.__cause__ = err
                else:
                    latency_ms = (time.monotonic() - send_started) * 1000.0
                    self._metrics.record_rx(
                        method=method, nbytes=len(raw), latency_ms=latency_ms
                    )
                    last_err = None
                    break
                finally:
                    self._last_rpc_monotonic = time.monotonic()
                    if transport is not None:
                        transport.close()

        if last_err is not None:
            raise last_err

        try:
            response = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            self._metrics.record_error(method=method)
            raise BatteryDriverError(f"Invalid JSON response for {method}: {err}") from err

        if not isinstance(response, dict):
            self._metrics.record_error(method=method)
            raise BatteryDriverError(f"Unexpected non-dict UDP response for {method}")

        if "error" in response and response["error"] is not None:
            self._metrics.record_error(method=method)
            raise BatteryDriverError(
                f"Marstek RPC error on {method}: {response['error']}"
            )

        result = response.get("result")
        if not isinstance(result, dict):
            self._metrics.record_error(method=method)
            raise BatteryDriverError(
                f"Marstek RPC response for {method} missing 'result' object"
            )
        return result

    async def async_ping(self) -> dict[str, Any]:
        """Probe device reachability via Marstek.GetDevice or ES.GetMode."""
        try:
            return await self._send_rpc("Marstek.GetDevice", {"ble_mac": "0"})
        except BatteryDriverError:
            return await self._send_rpc("ES.GetMode", {"id": 0})

    async def async_get_status(self) -> BatteryStatus:
        """Read current live status from the Marstek Venus E 3.0 over WLAN UDP."""
        if not self.is_configured:
            return BatteryStatus(
                available=False,
                last_error="Offline simulation mode (no Marstek host configured)",
            )

        mode_data: dict[str, Any] = {}
        status_data: dict[str, Any] = {}
        errors: list[str] = []

        try:
            mode_data = await self._send_rpc("ES.GetMode", {"id": 0})
        except BatteryDriverError as err:
            errors.append(str(err))

        try:
            status_data = await self._send_rpc("ES.GetStatus", {"id": 0})
        except BatteryDriverError as err:
            errors.append(str(err))

        now_mono = time.monotonic()
        prev = self._last_good_status
        has_recent_good = (
            prev is not None
            and (now_mono - self._last_good_monotonic) <= _STALE_STATUS_GRACE_SECONDS
        )

        if not mode_data and not status_data:
            self._consecutive_failures += 1
            err_msg = "; ".join(errors) if errors else "No response from Marstek battery"
            if has_recent_good and self._consecutive_failures < self._offline_failure_threshold:
                assert prev is not None
                _LOGGER.debug(
                    "Transient Marstek UDP timeout (%d/%d), holding last known status: %s",
                    self._consecutive_failures,
                    self._offline_failure_threshold,
                    err_msg,
                )
                return BatteryStatus(
                    soc=prev.soc,
                    capacity_wh=prev.capacity_wh,
                    power_w=prev.power_w,
                    ongrid_power_w=prev.ongrid_power_w,
                    pv_power_w=prev.pv_power_w,
                    operating_mode=prev.operating_mode,
                    ct_connected=prev.ct_connected,
                    grid_import_wh=prev.grid_import_wh,
                    grid_export_wh=prev.grid_export_wh,
                    available=True,
                    last_error=err_msg,
                    raw=dict(prev.raw),
                )
            # Confirmed offline: invalidate cached live write state so we re-apply on reconnect
            self._last_live_mode = None
            self._last_live_power_w = None
            return BatteryStatus(
                available=False,
                last_error=err_msg,
            )

        self._consecutive_failures = 0
        parsed = self._parse_status(mode_data=mode_data, status_data=status_data)

        # Preserve recent fields from the last full read when only one of the two RPCs timed out
        if has_recent_good:
            assert prev is not None
            if not mode_data:
                if parsed.operating_mode is None:
                    parsed.operating_mode = prev.operating_mode
                if parsed.ct_connected is None:
                    parsed.ct_connected = prev.ct_connected
            if not status_data:
                if parsed.soc is None:
                    parsed.soc = prev.soc
                if parsed.capacity_wh is None:
                    parsed.capacity_wh = prev.capacity_wh
                # ES.GetMode omits bat_power and may report 0 W for ongrid_power on some
                # Venus E firmwares; hold the last authoritative ES.GetStatus power until
                # ES.GetStatus responds again.
                if parsed.power_w is None or (
                    parsed.power_w == 0.0
                    and prev.power_w is not None
                    and abs(prev.power_w) > 15.0
                ):
                    parsed.power_w = prev.power_w
                    parsed.ongrid_power_w = prev.ongrid_power_w
                elif parsed.ongrid_power_w is None:
                    parsed.ongrid_power_w = prev.ongrid_power_w
                if parsed.pv_power_w is None:
                    parsed.pv_power_w = prev.pv_power_w
                if parsed.grid_import_wh is None:
                    parsed.grid_import_wh = prev.grid_import_wh
                if parsed.grid_export_wh is None:
                    parsed.grid_export_wh = prev.grid_export_wh

        if parsed.operating_mode is not None:
            self._last_observed_mode = parsed.operating_mode

        self._last_good_status = parsed
        self._last_good_monotonic = now_mono
        if errors:
            parsed.last_error = "; ".join(errors)
        return parsed

    @staticmethod
    def _parse_status(
        *, mode_data: dict[str, Any], status_data: dict[str, Any]
    ) -> BatteryStatus:
        """Merge ES.GetMode and ES.GetStatus payloads into a normalized BatteryStatus."""
        soc_raw = status_data.get("bat_soc")
        if soc_raw is None:
            soc_raw = mode_data.get("bat_soc")

        ongrid_raw = status_data.get("ongrid_power")
        if ongrid_raw is None:
            ongrid_raw = mode_data.get("ongrid_power")

        bat_power_raw = status_data.get("bat_power")
        # Unified sign convention: positive = charging from grid, negative = discharging
        # On Venus E FW >= 154, bat_power is omitted and ongrid_power < 0 means charging.
        if bat_power_raw is not None:
            power_w: float | None = float(bat_power_raw)
        elif ongrid_raw is not None:
            power_w = -float(ongrid_raw)
        else:
            power_w = None

        ct_raw = mode_data.get("ct_state")
        ct_connected = bool(ct_raw) if ct_raw is not None else None

        operating_mode_raw = mode_data.get("mode")
        operating_mode = str(operating_mode_raw) if operating_mode_raw is not None else None

        return BatteryStatus(
            soc=float(soc_raw) if soc_raw is not None else None,
            capacity_wh=(
                float(status_data["bat_cap"])
                if status_data.get("bat_cap") is not None
                else None
            ),
            power_w=power_w,
            ongrid_power_w=float(ongrid_raw) if ongrid_raw is not None else None,
            pv_power_w=(
                float(status_data["pv_power"])
                if status_data.get("pv_power") is not None
                else None
            ),
            operating_mode=operating_mode,
            ct_connected=ct_connected,
            grid_import_wh=(
                float(status_data["total_grid_input_energy"])
                if status_data.get("total_grid_input_energy") is not None
                else None
            ),
            grid_export_wh=(
                float(status_data["total_grid_output_energy"])
                if status_data.get("total_grid_output_energy") is not None
                else None
            ),
            available=True,
            last_error=None,
            raw={"ES.GetMode": mode_data, "ES.GetStatus": status_data},
        )

    def build_command(
        self,
        *,
        action: ControlAction,
        config: ControllerConfig,
        grid_power_w: float | None = None,
        charge_power_w: float | None = None,
    ) -> BatteryCommand | None:
        """Build the ES.SetMode JSON-RPC payload for the desired high-level action."""
        cfg = config.sanitized()
        if action == ControlAction.IDLE:
            return None

        if action == ControlAction.CHARGE:
            # Marstek Passive mode convention: negative power = charge from grid
            eff_charge_w = (
                min(cfg.max_charge_power_w, max(100.0, float(charge_power_w)))
                if charge_power_w is not None
                else cfg.max_charge_power_w
            )
            target_w = -int(round(eff_charge_w))
            params: dict[str, Any] = {
                "id": 0,
                "config": {
                    "mode": "Passive",
                    "passive_cfg": {
                        "power": target_w,
                        "cd_time": self._passive_cd_time_s,
                    },
                },
            }
            return BatteryCommand(
                action=action,
                mode="Passive",
                power_w=target_w,
                cd_time_s=self._passive_cd_time_s,
                payload={"method": "ES.SetMode", "params": params},
                dry_run=True,
                sent=False,
            )

        if action == ControlAction.HOLD:
            params = {
                "id": 0,
                "config": {
                    "mode": "Passive",
                    "passive_cfg": {
                        "power": 0,
                        "cd_time": self._passive_cd_time_s,
                    },
                },
            }
            return BatteryCommand(
                action=action,
                mode="Passive",
                power_w=0,
                cd_time_s=self._passive_cd_time_s,
                payload={"method": "ES.SetMode", "params": params},
                dry_run=True,
                sent=False,
            )

        if action == ControlAction.DISCHARGE:
            if cfg.discharge_mode == DischargeMode.AUTO_SELF_CONSUMPTION:
                params = {
                    "id": 0,
                    "config": {
                        "mode": "Auto",
                        "auto_cfg": {"enable": 1},
                    },
                }
                return BatteryCommand(
                    action=action,
                    mode="Auto",
                    power_w=0,
                    cd_time_s=0,
                    payload={"method": "ES.SetMode", "params": params},
                    dry_run=True,
                    sent=False,
                )

            # Passive closed-loop discharge using Shelly 3EM grid import power
            house_w = max(0.0, float(grid_power_w)) if grid_power_w is not None else cfg.assumed_discharge_load_w
            target_w = int(round(min(house_w, cfg.max_discharge_power_w)))
            params = {
                "id": 0,
                "config": {
                    "mode": "Passive",
                    "passive_cfg": {
                        "power": target_w,
                        "cd_time": self._passive_cd_time_s,
                    },
                },
            }
            return BatteryCommand(
                action=action,
                mode="Passive",
                power_w=target_w,
                cd_time_s=self._passive_cd_time_s,
                payload={"method": "ES.SetMode", "params": params},
                dry_run=True,
                sent=False,
            )

        return None

    async def async_apply_action(
        self,
        *,
        action: ControlAction,
        config: ControllerConfig,
        grid_power_w: float | None = None,
        charge_power_w: float | None = None,
        dry_run: bool = True,
    ) -> BatteryCommand | None:
        """Build and optionally transmit the control command to the Venus E 3.0.

        Guaranteed read-only when ``dry_run=True`` or ``config.simulation_mode=True``.
        """
        cmd = self.build_command(
            action=action,
            config=config,
            grid_power_w=grid_power_w,
            charge_power_w=charge_power_w,
        )
        if cmd is None:
            return None

        # Double safety guard: respect both explicit dry_run and config.simulation_mode
        effective_dry_run = bool(dry_run or config.simulation_mode)
        if effective_dry_run:
            _LOGGER.debug(
                "[SIMULATION / DRY-RUN] Would send %s (action=%s, mode=%s, power=%s W)",
                cmd.payload,
                cmd.action.value,
                cmd.mode,
                cmd.power_w,
            )
            return cmd

        if not self.is_configured:
            _LOGGER.warning(
                "Live mode requested for action=%s, but no Marstek host is configured",
                cmd.action.value,
            )
            return BatteryCommand(
                action=cmd.action,
                mode=cmd.mode,
                power_w=cmd.power_w,
                cd_time_s=cmd.cd_time_s,
                payload=cmd.payload,
                dry_run=False,
                sent=False,
            )

        now_mono = time.monotonic()
        mode_matches_observed = (
            self._last_observed_mode is None or self._last_observed_mode == cmd.mode
        )

        # Auto mode should only be sent once on transition (or if battery drifted out of Auto)
        if cmd.mode == "Auto" and self._last_live_mode == "Auto" and mode_matches_observed:
            self._metrics.record_skipped(method="ES.SetMode")
            return BatteryCommand(
                action=cmd.action,
                mode=cmd.mode,
                power_w=cmd.power_w,
                cd_time_s=cmd.cd_time_s,
                payload=cmd.payload,
                dry_run=False,
                sent=False,
            )

        # Passive mode: avoid spamming unchanged ES.SetMode every poll; only refresh as
        # keep-alive well before cd_time expires, or immediately on power/mode drift.
        if (
            cmd.mode == "Passive"
            and self._last_live_mode == "Passive"
            and mode_matches_observed
            and self._last_live_power_w is not None
            and abs(cmd.power_w - self._last_live_power_w) < _PASSIVE_POWER_CHANGE_DEADBAND_W
            and self._last_set_mode_monotonic > 0
            and (now_mono - self._last_set_mode_monotonic) < self._passive_refresh_interval_s
        ):
            self._metrics.record_skipped(method="ES.SetMode")
            return BatteryCommand(
                action=cmd.action,
                mode=cmd.mode,
                power_w=cmd.power_w,
                cd_time_s=cmd.cd_time_s,
                payload=cmd.payload,
                dry_run=False,
                sent=False,
            )

        # Protect the Wi-Fi UDP stack from excessive write bursts
        if (
            self._last_set_mode_monotonic > 0
            and (now_mono - self._last_set_mode_monotonic) < self._min_set_mode_interval_s
        ):
            self._metrics.record_skipped(method="ES.SetMode")
            _LOGGER.debug(
                "Skipping ES.SetMode rate-limited write (action=%s)", cmd.action.value
            )
            return BatteryCommand(
                action=cmd.action,
                mode=cmd.mode,
                power_w=cmd.power_w,
                cd_time_s=cmd.cd_time_s,
                payload=cmd.payload,
                dry_run=False,
                sent=False,
            )

        result = await self._send_rpc("ES.SetMode", cmd.payload["params"])
        self._last_set_mode_monotonic = time.monotonic()
        self._last_live_mode = cmd.mode
        self._last_live_power_w = cmd.power_w
        self._last_observed_mode = cmd.mode
        sent_ok = bool(result.get("set_result", True))
        return BatteryCommand(
            action=cmd.action,
            mode=cmd.mode,
            power_w=cmd.power_w,
            cd_time_s=cmd.cd_time_s,
            payload=cmd.payload,
            dry_run=False,
            sent=sent_ok,
        )
