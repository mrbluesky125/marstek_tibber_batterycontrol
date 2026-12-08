"""Async Shelly Pro 3EM UDP JSON-RPC emulator fed directly by Tibber Pulse Local.

Emulates a Shelly Pro 3EM smart meter over UDP (default ports 1010 & 2220) so a
Marstek Venus E 3.0 (or compatible B2500 / Jupiter battery) can run native local
Zero-Feed Self-Consumption (Auto mode) directly from Tibber Pulse Local readings
without requiring physical CT clamps or a separate Shelly Pro 3EM.

Supported JSON-RPC methods over UDP:
- ``EM.GetStatus`` (3-phase power, voltages, currents, apparent power, PF, frequency)
- ``EM1.GetStatus`` (single-phase active power compatibility)
- ``EMData.GetStatus`` (cumulative import/export Wh counters)
- ``Shelly.GetDeviceInfo`` (Gen2 Pro3EM identity & MAC)
- ``Shelly.GetStatus`` (combined ``em:0`` and ``emdata:0`` snapshot)
- ``EM.GetCTTypes`` (supported CT clamp types)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import socket
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from ..const import (
    SHELLY_EMULATOR_LIVE_CACHE_SECONDS,
    SHELLY_EMULATOR_STALE_LIMIT_SECONDS,
)
from ..core.metrics import ChannelMetricsSnapshot, ChannelMetricsTracker
from ..core.models import PulseLocalStatus, ShellyEmulatorStatus

_LOGGER = logging.getLogger(__name__)

_SHELLY_MODEL = "SPEM-003CEBEU"
_SHELLY_FW_VERSION = "1.1.0"
_SHELLY_FW_ID = "20231219-133625/1.1.0-g9eb7ffd"
_DEFAULT_VOLTAGE_V = 230.0
_DEFAULT_FREQUENCY_HZ = 50.0


def parse_udp_ports(
    raw: str | Sequence[int],
    *,
    default: tuple[int, ...] = (1010, 2220),
) -> tuple[int, ...]:
    """Parse a comma/space-separated string or sequence of valid UDP port numbers."""
    if isinstance(raw, str):
        tokens = [tok.strip() for tok in raw.replace(";", ",").replace(" ", ",").split(",")]
        tokens = [tok for tok in tokens if tok]
        if not tokens:
            return default
        ports: list[int] = []
        for tok in tokens:
            if not tok.isdigit():
                raise ValueError(f"Invalid UDP port: {tok!r}")
            port = int(tok)
            if not (1 <= port <= 65535):
                raise ValueError(f"UDP port out of range (1-65535): {port}")
            if port not in ports:
                ports.append(port)
        return tuple(ports)

    ports = []
    for item in raw:
        port = int(item)
        if not (0 <= port <= 65535):
            raise ValueError(f"UDP port out of range (0-65535): {port}")
        if port not in ports or port == 0:
            ports.append(port)
    return tuple(ports) if ports else default


def derive_shelly_mac_and_id(seed: str) -> tuple[str, str]:
    """Derive a stable locally-administered MAC and Shelly Pro 3EM device ID from ``seed``."""
    digest = hashlib.sha256((seed or "marstek-tibber-pulse").encode("utf-8")).digest()
    # Locally administered unicast MAC: bit 1 set, bit 0 cleared -> first byte 0x02
    mac_bytes = bytes([0x02]) + digest[:5]
    mac_upper = mac_bytes.hex().upper()
    device_id = f"shellypro3em-{mac_upper.lower()}"
    return mac_upper, device_id


def format_marstek_power(power_w: float) -> float:
    """Format power with a guaranteed non-zero decimal fraction for Marstek firmware.

    Several Marstek Venus / B2500 / Jupiter firmware builds fail to parse exact
    integer or zero power values in Shelly RPC replies. Adding a 0.001 W (1 mW)
    nudge on zero or integer values guarantees compatibility while remaining
    imperceptible to control logic.
    """
    if abs(power_w) < 0.1:
        return 0.001 if power_w >= 0 else -0.001
    rounded = round(float(power_w), 2)
    if rounded == int(rounded):
        return round(rounded + (0.001 if rounded >= 0 else -0.001), 3)
    return rounded


def _phase_metrics(
    power_w: float,
    voltage_v: float | None,
    current_a: float | None,
    frequency_hz: float | None,
) -> tuple[float, float, float, float, float, float]:
    """Compute (current, voltage, act_power, aprt_power, pf, freq) for one Shelly phase."""
    v = round(voltage_v, 1) if voltage_v is not None and voltage_v > 50.0 else _DEFAULT_VOLTAGE_V
    freq = (
        round(frequency_hz, 2)
        if frequency_hz is not None and 40.0 <= frequency_hz <= 70.0
        else _DEFAULT_FREQUENCY_HZ
    )
    act = format_marstek_power(power_w)
    if current_a is not None and current_a >= 0.0:
        curr = round(current_a, 3)
        aprt = round(max(abs(act), v * curr), 1)
    else:
        curr = round(abs(power_w) / v, 3) if v > 0 else 0.0
        aprt = round(abs(act), 1)
    pf = round(min(1.0, abs(act) / aprt), 2) if aprt > 0.1 else 1.0
    return curr, v, act, aprt, pf, freq


def _extract_three_phases(
    status: PulseLocalStatus, power_offset_w: float
) -> tuple[float, float, float, float]:
    """Resolve (phase_a_w, phase_b_w, phase_c_w, total_w) with optional offset applied."""
    has_three_phases = (
        status.power_l1_w is not None
        and status.power_l2_w is not None
        and status.power_l3_w is not None
    )
    if has_three_phases:
        offset_per_phase = power_offset_w / 3.0
        p_a = float(status.power_l1_w) + offset_per_phase  # type: ignore[arg-type]
        p_b = float(status.power_l2_w) + offset_per_phase  # type: ignore[arg-type]
        p_c = float(status.power_l3_w) + offset_per_phase  # type: ignore[arg-type]
        base_total = (
            float(status.total_power_w)
            if status.total_power_w is not None
            else (
                float(status.power_l1_w)  # type: ignore[arg-type]
                + float(status.power_l2_w)  # type: ignore[arg-type]
                + float(status.power_l3_w)  # type: ignore[arg-type]
            )
        )
        total = base_total + power_offset_w
        return p_a, p_b, p_c, total

    total = float(status.total_power_w or 0.0) + power_offset_w
    return total, 0.0, 0.0, total


class _ShellyDatagramProtocol(asyncio.DatagramProtocol):
    """Asyncio datagram protocol dispatching each incoming RPC packet into a tracked task."""

    def __init__(
        self,
        local_port: int,
        on_datagram: Callable[[bytes, tuple[str, int], asyncio.DatagramTransport, int], Awaitable[None]],
    ) -> None:
        self._local_port = local_port
        self._on_datagram = on_datagram
        self._transport: asyncio.DatagramTransport | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def set_bound_port(self, port: int) -> None:
        self._local_port = port

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._transport is None:
            return
        task = asyncio.create_task(
            self._on_datagram(data, addr, self._transport, self._local_port)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()


class ShellyPro3EmUdpEmulator:
    """Emulates a Shelly Pro 3EM over UDP JSON-RPC using live Tibber Pulse Local readings."""

    def __init__(
        self,
        *,
        reading_provider: Callable[[], Awaitable[PulseLocalStatus]],
        ports: Sequence[int] = (1010, 2220),
        device_seed: str = "marstek-tibber-pulse",
        bind_host: str = "0.0.0.0",
        power_offset_w: float = 0.0,
    ) -> None:
        """Initialize the virtual Shelly Pro 3EM UDP server."""
        self._reading_provider = reading_provider
        self._configured_ports = tuple(ports) if ports else (1010, 2220)
        self._bind_host = bind_host
        self._power_offset_w = float(power_offset_w)
        self._mac_address, self._device_id = derive_shelly_mac_and_id(device_seed)

        self._transports: list[asyncio.DatagramTransport] = []
        self._protocols: list[_ShellyDatagramProtocol] = []
        self._bound_ports: tuple[int, ...] = ()
        self._inflight_clients: set[tuple[str, int]] = set()
        self._running = False
        self._mdns_registered = False

        self._requests_served = 0
        self._last_source: str = "none"
        self._last_client_ip: str | None = None
        self._last_client_port: int | None = None
        self._last_request_at: datetime | None = None
        self._last_sent_total_power_w: float | None = None
        self._last_sent_phases_w: tuple[float, float, float] | None = None
        self._last_error: str | None = None
        self._metrics = ChannelMetricsTracker()

    def get_metrics(self) -> ChannelMetricsSnapshot:
        """Return an immutable snapshot of Shelly emulator UDP packet/rate metrics."""
        return self._metrics.snapshot()

    @property
    def device_id(self) -> str:
        """Return the emulated Shelly Pro 3EM device ID (e.g. shellypro3em-02a1b2c3d4e5)."""
        return self._device_id

    @property
    def mac_address(self) -> str:
        """Return the emulated uppercase 12-hex-char MAC address."""
        return self._mac_address

    @property
    def bound_ports(self) -> tuple[int, ...]:
        """Return the UDP ports currently bound and listening."""
        return self._bound_ports

    @property
    def running(self) -> bool:
        """Return True while at least one UDP port is actively listening."""
        return self._running

    @property
    def power_offset_w(self) -> float:
        """Return the active power offset added to reported grid power."""
        return self._power_offset_w

    def set_power_offset_w(self, offset_w: float) -> None:
        """Update the reported power offset live without restarting sockets."""
        self._power_offset_w = max(-2000.0, min(2000.0, float(offset_w)))

    def set_mdns_registered(self, registered: bool) -> None:
        """Record whether mDNS ``_shelly._tcp.local.`` advertisement is active."""
        self._mdns_registered = bool(registered)

    def get_status(
        self, *, enabled: bool, default_source: str = "none"
    ) -> ShellyEmulatorStatus:
        """Return an immutable snapshot of emulator runtime status and diagnostics."""
        active_source = self._last_source if self._last_source != "none" else default_source
        return ShellyEmulatorStatus(
            enabled=enabled,
            running=self._running,
            source=active_source,
            device_id=self._device_id,
            mac_address=self._mac_address,
            bound_ports=self._bound_ports,
            power_offset_w=self._power_offset_w,
            requests_served=self._requests_served,
            last_client_ip=self._last_client_ip,
            last_client_port=self._last_client_port,
            last_request_at=self._last_request_at,
            last_sent_total_power_w=self._last_sent_total_power_w,
            last_sent_phases_w=self._last_sent_phases_w,
            mdns_registered=self._mdns_registered,
            last_error=self._last_error,
        )

    async def start(self) -> tuple[int, ...]:
        """Bind UDP socket(s) and start serving Shelly Pro 3EM RPC queries."""
        if self._running:
            return self._bound_ports

        loop = asyncio.get_running_loop()
        bound: list[int] = []
        last_exc: OSError | None = None

        for port in self._configured_ports:
            sock: socket.socket | None = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.setblocking(False)
                sock.bind((self._bind_host, port))

                protocol = _ShellyDatagramProtocol(port, self._handle_datagram)
                transport, _ = await loop.create_datagram_endpoint(
                    lambda p=protocol: p,
                    sock=sock,
                )
                sockname = transport.get_extra_info("sockname")
                actual_port = int(sockname[1]) if sockname else port
                protocol.set_bound_port(actual_port)

                self._transports.append(transport)
                self._protocols.append(protocol)
                bound.append(actual_port)
            except OSError as exc:
                if sock is not None:
                    sock.close()
                last_exc = exc
                _LOGGER.warning(
                    "Shelly Pro 3EM UDP emulator could not bind %s:%d: %s",
                    self._bind_host,
                    port,
                    exc,
                )

        if not bound:
            self._running = False
            self._bound_ports = ()
            self._last_error = f"Failed to bind UDP ports {self._configured_ports}: {last_exc}"
            raise OSError(self._last_error)

        self._bound_ports = tuple(bound)
        self._running = True
        self._last_error = None
        _LOGGER.info(
            "Shelly Pro 3EM UDP emulator (%s) listening on UDP port(s): %s",
            self._device_id,
            ", ".join(str(p) for p in self._bound_ports),
        )
        return self._bound_ports

    async def stop(self) -> None:
        """Close all UDP sockets and cancel any in-flight datagram handlers."""
        self._running = False
        transports = list(self._transports)
        protocols = list(self._protocols)
        self._transports.clear()
        self._protocols.clear()
        self._bound_ports = ()
        self._inflight_clients.clear()

        for transport in transports:
            transport.close()
        for protocol in protocols:
            await protocol.drain()

        _LOGGER.info("Shelly Pro 3EM UDP emulator (%s) stopped", self._device_id)

    def build_device_info(self) -> dict[str, Any]:
        """Build standard Shelly Pro 3EM Gen2 device info dictionary."""
        return {
            "id": self._device_id,
            "mac": self._mac_address,
            "model": _SHELLY_MODEL,
            "gen": 2,
            "fw_id": _SHELLY_FW_ID,
            "ver": _SHELLY_FW_VERSION,
            "app": "Pro3EM",
            "auth_en": False,
            "auth_domain": None,
        }

    def build_em_status(self, status: PulseLocalStatus) -> tuple[dict[str, Any], float, tuple[float, float, float]]:
        """Build Shelly Pro 3EM ``EM.GetStatus`` result payload from ``PulseLocalStatus``."""
        p_a, p_b, p_c, total_w = _extract_three_phases(status, self._power_offset_w)

        a_curr, a_volt, a_act, a_aprt, a_pf, a_freq = _phase_metrics(
            p_a, status.voltage_l1_v, status.current_l1_a, status.frequency_hz
        )
        b_curr, b_volt, b_act, b_aprt, b_pf, b_freq = _phase_metrics(
            p_b, status.voltage_l2_v, status.current_l2_a, status.frequency_hz
        )
        c_curr, c_volt, c_act, c_aprt, c_pf, c_freq = _phase_metrics(
            p_c, status.voltage_l3_v, status.current_l3_a, status.frequency_hz
        )

        total_act = format_marstek_power(total_w)
        total_curr = round(a_curr + b_curr + c_curr, 3)
        total_aprt = round(max(abs(total_act), a_aprt + b_aprt + c_aprt), 1)

        result: dict[str, Any] = {
            "id": 0,
            "a_current": a_curr,
            "a_voltage": a_volt,
            "a_act_power": a_act,
            "a_aprt_power": a_aprt,
            "a_pf": a_pf,
            "a_freq": a_freq,
            "b_current": b_curr,
            "b_voltage": b_volt,
            "b_act_power": b_act,
            "b_aprt_power": b_aprt,
            "b_pf": b_pf,
            "b_freq": b_freq,
            "c_current": c_curr,
            "c_voltage": c_volt,
            "c_act_power": c_act,
            "c_aprt_power": c_aprt,
            "c_pf": c_pf,
            "c_freq": c_freq,
            "total_current": total_curr,
            "total_act_power": total_act,
            "total_aprt_power": total_aprt,
            "errors": [],
        }
        return result, round(total_w, 2), (round(p_a, 2), round(p_b, 2), round(p_c, 2))

    def build_emdata_status(self, status: PulseLocalStatus) -> dict[str, Any]:
        """Build Shelly Pro 3EM ``EMData.GetStatus`` energy counters in Wh."""
        total_imp_wh = round((status.total_import_kwh or 0.0) * 1000.0, 2)
        total_exp_wh = round((status.total_export_kwh or 0.0) * 1000.0, 2)
        return {
            "id": 0,
            "a_total_act_energy": total_imp_wh,
            "a_total_act_ret_energy": total_exp_wh,
            "b_total_act_energy": 0.0,
            "b_total_act_ret_energy": 0.0,
            "c_total_act_energy": 0.0,
            "c_total_act_ret_energy": 0.0,
            "total_act": total_imp_wh,
            "total_act_ret": total_exp_wh,
        }

    def _build_rpc_reply(
        self,
        request: dict[str, Any],
        status: PulseLocalStatus | None,
    ) -> tuple[dict[str, Any] | None, float | None, tuple[float, float, float] | None]:
        """Build the JSON-RPC response dict for a decoded Shelly UDP request."""
        method = str(request.get("method") or "")
        req_id = request.get("id", 0)
        dst = str(request.get("src") or "unknown")

        def _wrap(result: dict[str, Any]) -> dict[str, Any]:
            return {
                "id": req_id,
                "src": self._device_id,
                "dst": dst,
                "result": result,
            }

        if method == "Shelly.GetDeviceInfo":
            return _wrap(self.build_device_info()), None, None

        if method == "EM.GetCTTypes":
            return _wrap({"types": ["120A", "50A"]}), None, None

        if status is None or not status.available or status.total_power_w is None:
            return None, None, None

        if method == "EM.GetStatus":
            em_res, total_w, phases_w = self.build_em_status(status)
            return _wrap(em_res), total_w, phases_w

        if method == "EM1.GetStatus":
            _, total_w, phases_w = self.build_em_status(status)
            curr, volt, act, aprt, pf, freq = _phase_metrics(
                total_w, status.voltage_l1_v, status.current_l1_a, status.frequency_hz
            )
            return (
                _wrap(
                    {
                        "id": 0,
                        "current": curr,
                        "voltage": volt,
                        "act_power": act,
                        "aprt_power": aprt,
                        "pf": pf,
                        "freq": freq,
                        "errors": [],
                    }
                ),
                total_w,
                phases_w,
            )

        if method == "EMData.GetStatus":
            return _wrap(self.build_emdata_status(status)), None, None

        if method == "Shelly.GetStatus":
            em_res, total_w, phases_w = self.build_em_status(status)
            return (
                _wrap({"em:0": em_res, "emdata:0": self.build_emdata_status(status)}),
                total_w,
                phases_w,
            )

        return None, None, None

    async def _handle_datagram(
        self,
        data: bytes,
        addr: tuple[str, int],
        transport: asyncio.DatagramTransport,
        local_port: int,
    ) -> None:
        """Decode an incoming UDP RPC datagram and reply with live Pulse Local readings."""
        try:
            request = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._metrics.record_ignored(nbytes=len(data))
            _LOGGER.debug("Ignoring non-JSON UDP packet on port %d from %s", local_port, addr)
            return

        if not isinstance(request, dict) or not request.get("method"):
            self._metrics.record_ignored(nbytes=len(data))
            return

        method = str(request.get("method"))
        self._metrics.record_rx(method=method, nbytes=len(data))
        client_key = (addr[0], local_port)

        # Static metadata queries never need a fresh meter poll or coalescing
        needs_meter = method in ("EM.GetStatus", "EM1.GetStatus", "EMData.GetStatus", "Shelly.GetStatus")

        if needs_meter:
            # Coalesce duplicate polls from the same battery while a reading is in flight
            # so closed-loop zero-export control never receives a burst of stale replies.
            if client_key in self._inflight_clients:
                self._metrics.record_skipped(method=method)
                _LOGGER.debug(
                    "Coalescing concurrent %s poll from %s:%d on UDP port %d",
                    method,
                    addr[0],
                    addr[1],
                    local_port,
                )
                return
            self._inflight_clients.add(client_key)

        try:
            pulse_status: PulseLocalStatus | None = None
            if needs_meter:
                try:
                    pulse_status = await self._reading_provider()
                except Exception as err:
                    self._metrics.record_error(method=method)
                    self._last_error = str(err)
                    _LOGGER.warning("Shelly UDP emulator failed to read Pulse Local: %s", err)
                    return

            reply, total_w, phases_w = self._build_rpc_reply(request, pulse_status)
            if reply is None:
                return

            payload = json.dumps(reply, separators=(",", ":")).encode("utf-8")
            if self._running:
                transport.sendto(payload, addr)
                self._metrics.record_tx(method=method, nbytes=len(payload))
                self._requests_served += 1
                self._last_client_ip = addr[0]
                self._last_client_port = addr[1]
                self._last_request_at = datetime.now(UTC)
                if pulse_status is not None and pulse_status.available:
                    self._last_source = (
                        "ha_entity"
                        if pulse_status.protocol == "ha_entity"
                        else "tibber_pulse_local"
                    )
                if total_w is not None:
                    self._last_sent_total_power_w = total_w
                if phases_w is not None:
                    self._last_sent_phases_w = phases_w
                self._last_error = None
        finally:
            if needs_meter:
                self._inflight_clients.discard(client_key)


def create_pulse_backed_shelly_emulator(
    *,
    pulse_client: Any | None = None,
    fallback_power_reader: Callable[[], float | None] | None = None,
    ports: Sequence[int] = (1010, 2220),
    device_seed: str = "marstek-tibber-pulse",
    power_offset_w: float = 0.0,
    live_cache_s: float = SHELLY_EMULATOR_LIVE_CACHE_SECONDS,
    stale_limit_s: float = SHELLY_EMULATOR_STALE_LIMIT_SECONDS,
) -> ShellyPro3EmUdpEmulator:
    """Create a ``ShellyPro3EmUdpEmulator`` fed by Tibber Pulse Local and/or any HA grid sensor.

    When a local Tibber Pulse Bridge is configured and reachable, its live (and
    optionally 3-phase) readings take priority. Otherwise — or if Pulse is not
    configured — ``fallback_power_reader`` (e.g. a Home Assistant ``sensor.*``
    power entity from Tasmota/Hichi, Fronius, SMA, Sungrow, or DSMR) is served
    transparently as a virtual Shelly Pro 3EM meter.
    """

    async def _read_live() -> PulseLocalStatus:
        if pulse_client is not None and getattr(pulse_client, "configured", True):
            status = await pulse_client.async_get_live_reading(
                max_age_s=live_cache_s,
                stale_fallback_s=stale_limit_s,
            )
            if status.available and status.total_power_w is not None:
                return status

        if fallback_power_reader is not None:
            fallback_w = fallback_power_reader()
            if fallback_w is not None:
                return PulseLocalStatus(
                    configured=True,
                    available=True,
                    total_power_w=float(fallback_w),
                    protocol="ha_entity",
                )

        return PulseLocalStatus(
            configured=bool(
                (pulse_client is not None and getattr(pulse_client, "configured", False))
                or fallback_power_reader is not None
            ),
            available=False,
            last_error="No live grid power reading available from Tibber Pulse Local or HA sensor",
        )

    return ShellyPro3EmUdpEmulator(
        reading_provider=_read_live,
        ports=ports,
        device_seed=device_seed,
        power_offset_w=power_offset_w,
    )
