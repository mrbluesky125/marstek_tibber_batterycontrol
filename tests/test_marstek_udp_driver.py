"""Unit & loopback UDP tests for MarstekUdpDriver (Venus E 3.0 Open API Port 30000)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from custom_components.marstek_tibber_batterycontrol.core.models import (
    ControlAction,
    ControllerConfig,
    DischargeMode,
)
from custom_components.marstek_tibber_batterycontrol.drivers.marstek_udp import (
    MarstekUdpDriver,
)


class _MockVenusUdpServer(asyncio.DatagramProtocol):
    """Local UDP loopback server emulating a Marstek Venus E 3.0 (FW >= 154)."""

    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.received_requests: list[dict[str, Any]] = []

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        req = json.loads(data.decode("utf-8"))
        self.received_requests.append(req)
        method = req.get("method")

        if method == "ES.GetMode":
            # Deliberately return a device-side id (0) to verify resilient parsing
            resp = {
                "id": 0,
                "src": "VenusE3-TEST",
                "result": {
                    "id": 0,
                    "mode": "Auto",
                    "bat_soc": 42,
                    "ongrid_power": -2491,
                    "offgrid_power": 0,
                    "ct_state": 1,
                },
            }
        elif method == "ES.GetStatus":
            # Simulate FW >= 154 where bat_power is omitted and ongrid_power is negative while charging
            resp = {
                "id": req["id"],
                "src": "VenusE3-TEST",
                "result": {
                    "id": 0,
                    "bat_soc": 42,
                    "bat_cap": 5120,
                    "pv_power": 0,
                    "ongrid_power": -2491,
                    "offgrid_power": 0,
                    "total_grid_input_energy": 11088,
                    "total_grid_output_energy": 8863,
                },
            }
        elif method == "ES.SetMode":
            resp = {
                "id": req["id"],
                "src": "VenusE3-TEST",
                "result": {"id": 0, "set_result": True},
            }
        elif method == "Marstek.GetDevice":
            resp = {
                "id": req["id"],
                "src": "VenusE3-TEST",
                "result": {"device": "VenusE", "ver": 156, "ip": "127.0.0.1"},
            }
        else:
            resp = {"id": req["id"], "error": {"code": -32601, "message": "Method not found"}}

        if self.transport is not None:
            self.transport.sendto(json.dumps(resp).encode("utf-8"), addr)


def test_udp_read_status_and_strict_dry_run_guard() -> None:
    """Verify Venus E 3.0 UDP read parsing (incl. FW>=154 -ongrid_power) and strict dry-run guard."""

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        server = _MockVenusUdpServer()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: server, local_addr=("127.0.0.1", 0)
        )
        port = transport.get_extra_info("sockname")[1]

        try:
            driver = MarstekUdpDriver(
                host="127.0.0.1",
                port=port,
                timeout_s=2.0,
                inter_request_delay_s=0.0,
                min_set_mode_interval_s=0.0,
            )

            # 1) Read status over real local UDP loopback
            status = await driver.async_get_status()
            assert status.available is True
            assert status.soc == pytest.approx(42.0)
            assert status.capacity_wh == pytest.approx(5120.0)
            # FW >= 154: bat_power absent, ongrid_power=-2491 => +2491 W charging!
            assert status.power_w == pytest.approx(2491.0)
            assert status.operating_mode == "Auto"
            assert status.ct_connected is True

            # Verify integer JSON-RPC IDs were sent
            assert all(isinstance(r["id"], int) for r in server.received_requests)
            assert [r["method"] for r in server.received_requests] == [
                "ES.GetMode",
                "ES.GetStatus",
            ]

            # 2) Dry-run MUST NEVER transmit ES.SetMode to the battery
            cfg_sim = ControllerConfig(
                max_charge_power_w=2500.0,
                max_discharge_power_w=800.0,
                discharge_mode=DischargeMode.AUTO_SELF_CONSUMPTION,
                simulation_mode=True,
            )
            cmd_charge = await driver.async_apply_action(
                action=ControlAction.CHARGE,
                config=cfg_sim,
                dry_run=True,
            )
            assert cmd_charge is not None
            assert cmd_charge.dry_run is True
            assert cmd_charge.sent is False
            assert cmd_charge.mode == "Passive"
            assert cmd_charge.power_w == -2500
            assert cmd_charge.payload["params"]["config"]["passive_cfg"]["power"] == -2500

            # Even if caller passes dry_run=False, config.simulation_mode=True still blocks writes!
            cmd_blocked = await driver.async_apply_action(
                action=ControlAction.DISCHARGE,
                config=cfg_sim,
                dry_run=False,
            )
            assert cmd_blocked is not None
            assert cmd_blocked.dry_run is True
            assert cmd_blocked.sent is False
            assert cmd_blocked.mode == "Auto"

            # Confirm zero ES.SetMode packets hit the UDP server
            assert all(r["method"] != "ES.SetMode" for r in server.received_requests)

            # 3) Explicit live mode (both dry_run=False AND simulation_mode=False) transmits ES.SetMode
            cfg_live = ControllerConfig(
                max_charge_power_w=2000.0,
                max_discharge_power_w=800.0,
                discharge_mode=DischargeMode.PASSIVE_POWER,
                simulation_mode=False,
            )
            cmd_live = await driver.async_apply_action(
                action=ControlAction.DISCHARGE,
                config=cfg_live,
                grid_power_w=520.0,
                dry_run=False,
            )
            assert cmd_live is not None
            assert cmd_live.dry_run is False
            assert cmd_live.sent is True
            assert cmd_live.power_w == 520

            set_reqs = [r for r in server.received_requests if r["method"] == "ES.SetMode"]
            assert len(set_reqs) == 1
            assert set_reqs[0]["params"]["config"]["passive_cfg"]["power"] == 520

            # 4) Auto mode sends once, deduplicates repeats, and re-sends cleanly after reset_live_state()
            cfg_auto = ControllerConfig(
                discharge_mode=DischargeMode.AUTO_SELF_CONSUMPTION,
                simulation_mode=False,
            )
            a1 = await driver.async_apply_action(
                action=ControlAction.DISCHARGE, config=cfg_auto, dry_run=False
            )
            a2 = await driver.async_apply_action(
                action=ControlAction.DISCHARGE, config=cfg_auto, dry_run=False
            )
            assert a1 is not None and a1.sent is True
            assert a2 is not None and a2.sent is False  # deduplicated

            driver.reset_live_state()
            a3 = await driver.async_apply_action(
                action=ControlAction.DISCHARGE, config=cfg_auto, dry_run=False
            )
            assert a3 is not None and a3.sent is True
        finally:
            transport.close()

    asyncio.run(_run())


def test_offline_driver_without_host_returns_unavailable_without_network() -> None:
    """When no Marstek IP is configured, driver operates cleanly in offline simulation mode."""
    driver = MarstekUdpDriver(host="")
    assert driver.is_configured is False
    status = asyncio.run(driver.async_get_status())
    assert status.available is False
    assert status.soc is None
    assert status.last_error is not None


def test_udp_lan_discovery_finds_and_deduplicates_devices() -> None:
    """Verify Marstek.GetDevice UDP discovery parses replies and deduplicates repeat probes."""
    from custom_components.marstek_tibber_batterycontrol.drivers.marstek_udp import (
        async_discover_marstek_devices,
    )

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        server = _MockVenusUdpServer()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: server, local_addr=("127.0.0.1", 0)
        )
        port = transport.get_extra_info("sockname")[1]
        try:
            devices = await async_discover_marstek_devices(
                port=port,
                timeout_s=0.35,
                broadcast_addr="127.0.0.1",
                bind_host="127.0.0.1",
            )
            assert len(devices) == 1
            dev = devices[0]
            assert dev.host == "127.0.0.1"
            assert dev.port == port
            assert dev.device == "VenusE"
            assert dev.firmware == "156"
            assert dev.display_label == "VenusE · FW 156 (127.0.0.1)"
            # Verify two discovery probes were broadcast and cleanly deduplicated
            get_device_reqs = [
                r for r in server.received_requests if r.get("method") == "Marstek.GetDevice"
            ]
            assert len(get_device_reqs) == 2
        finally:
            transport.close()

    asyncio.run(_run())


class _FlakyVenusUdpServer(asyncio.DatagramProtocol):
    """Configurable UDP loopback server simulating Wi-Fi drops, partial RPC timeouts and mode drift."""

    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.received_requests: list[dict[str, Any]] = []
        self.drop_methods: set[str] = set()
        self.drop_once_methods: set[str] = set()
        self.mode: str = "Passive"
        self.mode_ongrid_power: int | None = -2500
        self.status_ongrid_power: int = -2500
        self.bat_soc: int = 55

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        req = json.loads(data.decode("utf-8"))
        self.received_requests.append(req)
        method = str(req.get("method", ""))

        if method in self.drop_methods:
            return
        if method in self.drop_once_methods:
            self.drop_once_methods.remove(method)
            return

        if method == "ES.GetMode":
            result: dict[str, Any] = {
                "id": 0,
                "mode": self.mode,
                "bat_soc": self.bat_soc,
                "ct_state": 1,
            }
            if self.mode_ongrid_power is not None:
                result["ongrid_power"] = self.mode_ongrid_power
            resp = {"id": req["id"], "src": "VenusE3-FLAKY", "result": result}
        elif method == "ES.GetStatus":
            resp = {
                "id": req["id"],
                "src": "VenusE3-FLAKY",
                "result": {
                    "id": 0,
                    "bat_soc": self.bat_soc,
                    "bat_cap": 5120,
                    "pv_power": 0,
                    "ongrid_power": self.status_ongrid_power,
                    "offgrid_power": 0,
                    "total_grid_input_energy": 12000,
                    "total_grid_output_energy": 9000,
                },
            }
        elif method == "ES.SetMode":
            cfg = req.get("params", {}).get("config", {})
            if "mode" in cfg:
                self.mode = str(cfg["mode"])
            resp = {
                "id": req["id"],
                "src": "VenusE3-FLAKY",
                "result": {"id": 0, "set_result": True},
            }
        else:
            resp = {"id": req["id"], "error": {"code": -32601, "message": "Method not found"}}

        if self.transport is not None:
            self.transport.sendto(json.dumps(resp).encode("utf-8"), addr)


def test_udp_retry_partial_status_preservation_and_offline_debounce() -> None:
    """Verify UDP retry, partial ES.GetMode/ES.GetStatus preservation, and 3-poll offline debounce."""

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        server = _FlakyVenusUdpServer()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: server, local_addr=("127.0.0.1", 0)
        )
        port = transport.get_extra_info("sockname")[1]

        try:
            driver = MarstekUdpDriver(
                host="127.0.0.1",
                port=port,
                timeout_s=0.08,
                retries=1,
                inter_request_delay_s=0.0,
                min_set_mode_interval_s=0.0,
                offline_failure_threshold=3,
            )

            # 1) Single dropped ES.GetMode packet recovers transparently via retry
            server.drop_once_methods.add("ES.GetMode")
            s1 = await driver.async_get_status()
            assert s1.available is True
            assert s1.operating_mode == "Passive"
            assert s1.power_w == pytest.approx(2500.0)
            assert s1.ct_connected is True
            assert s1.last_error is None
            get_mode_calls = [r for r in server.received_requests if r["method"] == "ES.GetMode"]
            assert len(get_mode_calls) == 2

            # 2) Complete ES.GetMode timeout while ES.GetStatus replies preserves operating_mode & ct_connected
            server.drop_methods = {"ES.GetMode"}
            s2 = await driver.async_get_status()
            assert s2.available is True
            assert s2.operating_mode == "Passive"  # Never flaps to None/unknown!
            assert s2.ct_connected is True
            assert s2.power_w == pytest.approx(2500.0)
            assert s2.last_error is not None

            # 3) Complete ES.GetStatus timeout while ES.GetMode replies with bogus 0 W holds authoritative power
            server.drop_methods = {"ES.GetStatus"}
            server.mode_ongrid_power = 0
            s3 = await driver.async_get_status()
            assert s3.available is True
            assert s3.operating_mode == "Passive"
            assert s3.power_w == pytest.approx(2500.0)
            assert s3.capacity_wh == pytest.approx(5120.0)

            # Establish live write cache before the full outage
            cfg_live = ControllerConfig(max_charge_power_w=2500.0, simulation_mode=False)
            w_before = await driver.async_apply_action(
                action=ControlAction.CHARGE, config=cfg_live, dry_run=False
            )
            assert w_before is not None and w_before.sent is True

            # 4) Full dual-RPC timeouts hold available=True for failures 1 & 2, then go offline on 3rd
            server.drop_methods = {"ES.GetMode", "ES.GetStatus"}
            f1 = await driver.async_get_status()
            assert f1.available is True
            assert f1.operating_mode == "Passive"
            assert f1.soc == pytest.approx(55.0)

            f2 = await driver.async_get_status()
            assert f2.available is True
            assert f2.operating_mode == "Passive"

            f3 = await driver.async_get_status()
            assert f3.available is False
            assert f3.last_error is not None

            # 5) Recovery resets failure counter and immediately re-applies ES.SetMode
            server.drop_methods.clear()
            server.mode_ongrid_power = -2500
            rec = await driver.async_get_status()
            assert rec.available is True
            assert rec.operating_mode == "Passive"
            assert rec.last_error is None
            w_after = await driver.async_apply_action(
                action=ControlAction.CHARGE, config=cfg_live, dry_run=False
            )
            assert w_after is not None and w_after.sent is True
        finally:
            transport.close()

    asyncio.run(_run())


def test_passive_keepalive_deduplication_deadband_and_mode_drift_recovery() -> None:
    """Unchanged Passive writes skip until refresh interval, but power changes & Auto drift send immediately."""

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        server = _FlakyVenusUdpServer()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: server, local_addr=("127.0.0.1", 0)
        )
        port = transport.get_extra_info("sockname")[1]

        try:
            driver = MarstekUdpDriver(
                host="127.0.0.1",
                port=port,
                timeout_s=0.2,
                retries=0,
                inter_request_delay_s=0.0,
                min_set_mode_interval_s=0.0,
                passive_cd_time_s=360,
                passive_refresh_interval_s=120.0,
            )

            cfg_charge = ControllerConfig(
                max_charge_power_w=2500.0,
                max_discharge_power_w=800.0,
                discharge_mode=DischargeMode.PASSIVE_POWER,
                simulation_mode=False,
            )

            # First Passive charge write is transmitted with cd_time=360
            c1 = await driver.async_apply_action(
                action=ControlAction.CHARGE, config=cfg_charge, dry_run=False
            )
            assert c1 is not None and c1.sent is True
            assert c1.cd_time_s == 360
            assert c1.power_w == -2500

            # Immediate identical Passive write is deduplicated (within 120s refresh interval)
            c2 = await driver.async_apply_action(
                action=ControlAction.CHARGE, config=cfg_charge, dry_run=False
            )
            assert c2 is not None and c2.sent is False

            # Small power tweak within 25 W deadband is also deduplicated
            cfg_tweak = ControllerConfig(
                max_charge_power_w=2490.0,
                simulation_mode=False,
            )
            c3 = await driver.async_apply_action(
                action=ControlAction.CHARGE, config=cfg_tweak, dry_run=False
            )
            assert c3 is not None and c3.sent is False

            # Significant power change (>= 25 W) is transmitted immediately
            c4 = await driver.async_apply_action(
                action=ControlAction.HOLD, config=cfg_charge, dry_run=False
            )
            assert c4 is not None and c4.sent is True
            assert c4.power_w == 0

            # Simulated keep-alive expiry triggers refresh even with unchanged power
            driver._last_set_mode_monotonic -= 125.0
            c5 = await driver.async_apply_action(
                action=ControlAction.HOLD, config=cfg_charge, dry_run=False
            )
            assert c5 is not None and c5.sent is True

            # Observed mode drift on battery (e.g. fallback to Auto) immediately re-applies Passive
            server.mode = "Auto"
            status_drift = await driver.async_get_status()
            assert status_drift.operating_mode == "Auto"
            c6 = await driver.async_apply_action(
                action=ControlAction.HOLD, config=cfg_charge, dry_run=False
            )
            assert c6 is not None and c6.sent is True
            assert server.mode == "Passive"

            set_reqs = [r for r in server.received_requests if r["method"] == "ES.SetMode"]
            assert len(set_reqs) == 4
        finally:
            transport.close()

    asyncio.run(_run())

