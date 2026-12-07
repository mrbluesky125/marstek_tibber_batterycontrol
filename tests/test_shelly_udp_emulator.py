"""Unit and loopback UDP integration tests for the Shelly Pro 3EM UDP emulator."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from custom_components.marstek_tibber_batterycontrol.core.models import PulseLocalStatus
from custom_components.marstek_tibber_batterycontrol.providers.shelly_udp_emulator import (
    ShellyPro3EmUdpEmulator,
    create_pulse_backed_shelly_emulator,
    derive_shelly_mac_and_id,
    format_marstek_power,
    parse_udp_ports,
)


async def _udp_rpc_call(
    port: int, payload: dict[str, Any], *, timeout: float = 1.5
) -> dict[str, Any]:
    """Send one JSON-RPC UDP datagram to 127.0.0.1:<port> and await one JSON reply."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[bytes] = loop.create_future()

    class _ClientProto(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            if not fut.done():
                fut.set_result(data)

    transport, _ = await loop.create_datagram_endpoint(
        _ClientProto, remote_addr=("127.0.0.1", port)
    )
    try:
        transport.sendto(json.dumps(payload).encode("utf-8"))
        raw = await asyncio.wait_for(fut, timeout=timeout)
        return json.loads(raw.decode("utf-8"))
    finally:
        transport.close()


def test_parse_udp_ports_and_device_id_derivation() -> None:
    """Validate port list parsing, deduplication, rejection of bad input, and MAC/ID format."""
    assert parse_udp_ports("1010, 2220") == (1010, 2220)
    assert parse_udp_ports("2220;1010 2220") == (2220, 1010)
    assert parse_udp_ports("") == (1010, 2220)

    with pytest.raises(ValueError):
        parse_udp_ports("abc")
    with pytest.raises(ValueError):
        parse_udp_ports("70000")

    mac1, dev_id1 = derive_shelly_mac_and_id("entry-123:192.168.1.50:1")
    mac2, dev_id2 = derive_shelly_mac_and_id("entry-123:192.168.1.50:1")
    assert mac1 == mac2
    assert len(mac1) == 12
    assert mac1.startswith("02")  # Locally administered unicast MAC
    assert dev_id1 == dev_id2 == f"shellypro3em-{mac1.lower()}"


def test_format_marstek_power_enforces_decimal_fraction() -> None:
    """Ensure exact zeros and integers receive a 1 mW fractional nudge for Marstek parsers."""
    assert format_marstek_power(0.0) == pytest.approx(0.001)
    assert format_marstek_power(-0.02) == pytest.approx(-0.001)
    assert format_marstek_power(450.0) == pytest.approx(450.001)
    assert format_marstek_power(-1200.0) == pytest.approx(-1200.001)
    assert format_marstek_power(325.4) == pytest.approx(325.4)
    assert format_marstek_power(-812.75) == pytest.approx(-812.75)


def test_shelly_udp_emulator_three_phase_and_rpc_methods_over_loopback() -> None:
    """Test real UDP loopback for EM.GetStatus, EM1.GetStatus, EMData.GetStatus, GetDeviceInfo, GetCTTypes, and Shelly.GetStatus."""

    async def _run() -> None:
        sample = PulseLocalStatus(
            configured=True,
            available=True,
            total_power_w=-1425.0,
            power_l1_w=320.0,
            power_l2_w=-2100.0,
            power_l3_w=355.0,
            voltage_l1_v=231.5,
            voltage_l2_v=232.4,
            voltage_l3_v=230.8,
            current_l1_a=1.45,
            current_l2_a=9.10,
            current_l3_a=1.60,
            frequency_hz=50.01,
            total_import_kwh=1234.5,
            total_export_kwh=456.25,
        )

        async def _provider() -> PulseLocalStatus:
            return sample

        emulator = ShellyPro3EmUdpEmulator(
            reading_provider=_provider,
            ports=(0,),
            device_seed="test-seed-3p",
            bind_host="127.0.0.1",
            power_offset_w=30.0,  # +10 W per phase
        )
        bound = await emulator.start()
        assert len(bound) == 1
        port = bound[0]
        assert port > 0

        try:
            # 1) EM.GetStatus (primary Marstek Venus E 3.0 poll)
            em_reply = await _udp_rpc_call(
                port,
                {"id": 7, "src": "marstek-venus", "method": "EM.GetStatus", "params": {"id": 0}},
            )
            assert em_reply["id"] == 7
            assert em_reply["src"] == emulator.device_id
            assert em_reply["dst"] == "marstek-venus"
            res = em_reply["result"]
            assert res["id"] == 0
            assert res["a_act_power"] == pytest.approx(330.001)
            assert res["b_act_power"] == pytest.approx(-2090.001)
            assert res["c_act_power"] == pytest.approx(365.001)
            assert res["total_act_power"] == pytest.approx(-1395.001)
            assert res["a_voltage"] == pytest.approx(231.5)
            assert res["b_voltage"] == pytest.approx(232.4)
            assert res["c_voltage"] == pytest.approx(230.8)
            assert res["a_current"] == pytest.approx(1.45)
            assert res["a_freq"] == pytest.approx(50.01)
            assert res["errors"] == []

            # 2) EM1.GetStatus (single-phase fallback)
            em1_reply = await _udp_rpc_call(
                port, {"id": 8, "method": "EM1.GetStatus", "params": {"id": 0}}
            )
            assert em1_reply["id"] == 8
            assert em1_reply["result"]["act_power"] == pytest.approx(-1395.001)

            # 3) EMData.GetStatus (energy totals in Wh)
            emdata_reply = await _udp_rpc_call(
                port, {"id": 9, "method": "EMData.GetStatus", "params": {"id": 0}}
            )
            assert emdata_reply["result"]["total_act"] == pytest.approx(1234500.0)
            assert emdata_reply["result"]["total_act_ret"] == pytest.approx(456250.0)

            # 4) Shelly.GetDeviceInfo
            info_reply = await _udp_rpc_call(
                port, {"id": 10, "method": "Shelly.GetDeviceInfo"}
            )
            info = info_reply["result"]
            assert info["id"] == emulator.device_id
            assert info["mac"] == emulator.mac_address
            assert info["model"] == "SPEM-003CEBEU"
            assert info["app"] == "Pro3EM"
            assert info["gen"] == 2

            # 5) EM.GetCTTypes
            ct_reply = await _udp_rpc_call(
                port, {"id": 11, "method": "EM.GetCTTypes"}
            )
            assert "120A" in ct_reply["result"]["types"]

            # 6) Shelly.GetStatus
            full_reply = await _udp_rpc_call(
                port, {"id": 12, "method": "Shelly.GetStatus"}
            )
            assert "em:0" in full_reply["result"]
            assert "emdata:0" in full_reply["result"]

            # Verify live diagnostic snapshot
            st = emulator.get_status(enabled=True)
            assert st.running is True
            assert st.requests_served == 6
            assert st.last_client_ip == "127.0.0.1"
            assert st.last_sent_total_power_w == pytest.approx(-1395.0)
            assert st.last_sent_phases_w == pytest.approx((330.0, -2090.0, 365.0))
        finally:
            await emulator.stop()
            assert emulator.running is False

    asyncio.run(_run())


def test_shelly_udp_emulator_single_phase_fallback_and_offline_silence() -> None:
    """When meter lacks L1/L2/L3, place total power on Phase A; stay silent if meter is offline."""

    async def _run() -> None:
        state = PulseLocalStatus(configured=True, available=True, total_power_w=780.0)

        async def _provider() -> PulseLocalStatus:
            return state

        emulator = ShellyPro3EmUdpEmulator(
            reading_provider=_provider,
            ports=(0,),
            device_seed="single-phase-test",
            bind_host="127.0.0.1",
        )
        (port,) = await emulator.start()
        try:
            reply = await _udp_rpc_call(
                port, {"id": 1, "method": "EM.GetStatus", "params": {"id": 0}}
            )
            res = reply["result"]
            assert res["a_act_power"] == pytest.approx(780.001)
            assert res["b_act_power"] == pytest.approx(0.001)
            assert res["c_act_power"] == pytest.approx(0.001)
            assert res["total_act_power"] == pytest.approx(780.001)

            # When Pulse becomes unavailable, emulator must NOT answer with stale zero power
            state.available = False
            with pytest.raises(TimeoutError):
                await _udp_rpc_call(
                    port,
                    {"id": 2, "method": "EM.GetStatus", "params": {"id": 0}},
                    timeout=0.25,
                )
        finally:
            await emulator.stop()

    asyncio.run(_run())


def test_shelly_udp_emulator_coalesces_concurrent_polls_and_uses_live_cache() -> None:
    """Concurrent polls from one battery coalesce into a single reply, and pulse cache is reused."""

    async def _run() -> None:
        gate = asyncio.Event()
        read_calls = 0

        class _FakePulseClient:
            async def async_get_live_reading(
                self, *, max_age_s: float = 1.5, stale_fallback_s: float = 15.0
            ) -> PulseLocalStatus:
                nonlocal read_calls
                read_calls += 1
                await gate.wait()
                return PulseLocalStatus(
                    configured=True,
                    available=True,
                    total_power_w=512.5,
                    power_l1_w=200.0,
                    power_l2_w=150.0,
                    power_l3_w=162.5,
                )

        emulator = create_pulse_backed_shelly_emulator(
            pulse_client=_FakePulseClient(),
            ports=(0,),
            device_seed="coalesce-test",
        )
        # Override bind host to loopback for test isolation
        emulator._bind_host = "127.0.0.1"
        (port,) = await emulator.start()
        try:

            async def _send(req_id: int) -> dict[str, Any] | None:
                try:
                    return await _udp_rpc_call(
                        port,
                        {"id": req_id, "method": "EM.GetStatus", "params": {"id": 0}},
                        timeout=0.5,
                    )
                except TimeoutError:
                    return None

            tasks = [asyncio.create_task(_send(i)) for i in range(4)]
            await asyncio.sleep(0.08)
            gate.set()
            results = await asyncio.gather(*tasks)

            answered = [r for r in results if r is not None]
            assert len(answered) == 1
            assert read_calls == 1
            assert answered[0]["result"]["total_act_power"] == pytest.approx(512.5)
            assert emulator.get_status(enabled=True).source == "tibber_pulse_local"
        finally:
            await emulator.stop()

    asyncio.run(_run())


def test_shelly_udp_emulator_ha_entity_only_and_pulse_failover() -> None:
    """Emulator works with any HA grid power entity alone and fails over when Pulse goes offline."""

    async def _run() -> None:
        # 1) Pure HA grid sensor mode (Pulse client unconfigured)
        class _UnconfiguredPulse:
            configured = False

            async def async_get_live_reading(self, **kwargs: Any) -> PulseLocalStatus:
                raise AssertionError("Should not poll Pulse when unconfigured")

        ha_power = {"w": 640.0}
        emu_ha = create_pulse_backed_shelly_emulator(
            pulse_client=_UnconfiguredPulse(),
            fallback_power_reader=lambda: ha_power["w"],
            ports=(0,),
            device_seed="ha-only-test",
        )
        emu_ha._bind_host = "127.0.0.1"
        (port_ha,) = await emu_ha.start()
        try:
            reply = await _udp_rpc_call(
                port_ha, {"id": 1, "method": "EM.GetStatus", "params": {"id": 0}}
            )
            assert reply["result"]["a_act_power"] == pytest.approx(640.001)
            assert reply["result"]["total_act_power"] == pytest.approx(640.001)
            st = emu_ha.get_status(enabled=True)
            assert st.source == "ha_entity"
            assert st.requests_served == 1
        finally:
            await emu_ha.stop()

        # 2) Pulse primary with automatic failover to HA grid sensor when Pulse becomes unavailable
        pulse_online = {"ok": True}

        class _FlakyPulse:
            configured = True

            async def async_get_live_reading(self, **kwargs: Any) -> PulseLocalStatus:
                if pulse_online["ok"]:
                    return PulseLocalStatus(
                        configured=True,
                        available=True,
                        total_power_w=300.0,
                        protocol="sml",
                    )
                return PulseLocalStatus(configured=True, available=False, last_error="timeout")

        emu_failover = create_pulse_backed_shelly_emulator(
            pulse_client=_FlakyPulse(),
            fallback_power_reader=lambda: 925.5,
            ports=(0,),
            device_seed="failover-test",
        )
        emu_failover._bind_host = "127.0.0.1"
        (port_fo,) = await emu_failover.start()
        try:
            r1 = await _udp_rpc_call(
                port_fo, {"id": 1, "method": "EM.GetStatus", "params": {"id": 0}}
            )
            assert r1["result"]["total_act_power"] == pytest.approx(300.001)
            assert emu_failover.get_status(enabled=True).source == "tibber_pulse_local"

            pulse_online["ok"] = False
            r2 = await _udp_rpc_call(
                port_fo, {"id": 2, "method": "EM.GetStatus", "params": {"id": 0}}
            )
            assert r2["result"]["total_act_power"] == pytest.approx(925.5)
            assert emu_failover.get_status(enabled=True).source == "ha_entity"
        finally:
            await emu_failover.stop()

    asyncio.run(_run())
