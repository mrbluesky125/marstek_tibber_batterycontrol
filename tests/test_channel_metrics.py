"""Unit tests for per-channel communication metrics (UDP, Shelly emulator, Pulse HTTP, Tibber API)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from custom_components.marstek_tibber_batterycontrol.core.metrics import (
    ChannelMetricsTracker,
)
from custom_components.marstek_tibber_batterycontrol.core.models import (
    ControlAction,
    ControllerConfig,
    PulseLocalStatus,
)
from custom_components.marstek_tibber_batterycontrol.drivers.marstek_udp import (
    MarstekUdpDriver,
)
from custom_components.marstek_tibber_batterycontrol.providers.shelly_udp_emulator import (
    ShellyPro3EmUdpEmulator,
)
from custom_components.marstek_tibber_batterycontrol.providers.tibber import (
    TibberGraphQLProvider,
)
from custom_components.marstek_tibber_batterycontrol.providers.tibber_pulse_local import (
    TibberPulseLocalClient,
)
from tests.test_marstek_udp_driver import _FlakyVenusUdpServer


def test_channel_metrics_tracker_sliding_window_and_rates() -> None:
    """Verify rolling 5-min rates, timestamp pruning, latency average and success rate."""
    clock = [1000.0]
    tracker = ChannelMetricsTracker(
        window_s=300.0,
        min_rate_window_s=60.0,
        monotonic_fn=lambda: clock[0],
        now_fn=lambda: datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
    )

    # First 30 seconds: 4 TX + 3 RX (1 timeout) -> divided by min_rate_window_s=60s
    for i in range(4):
        clock[0] = 1005.0 + i * 5.0
        tracker.record_tx(method="ES.GetMode", nbytes=45)
        if i < 3:
            tracker.record_rx(method="ES.GetMode", nbytes=110, latency_ms=20.0 + i * 10.0)
        else:
            tracker.record_timeout(method="ES.GetMode")

    snap1 = tracker.snapshot()
    assert snap1.tx_count == 4
    assert snap1.rx_count == 3
    assert snap1.total_packets == 7
    assert snap1.tx_bytes == 180
    assert snap1.rx_bytes == 330
    assert snap1.timeouts == 1
    assert snap1.success_rate_pct == pytest.approx(75.0)
    assert snap1.avg_latency_ms == pytest.approx(30.0)
    assert snap1.last_latency_ms == pytest.approx(40.0)
    assert snap1.tx_per_min == pytest.approx(4.0)
    assert snap1.rx_per_min == pytest.approx(3.0)
    assert snap1.total_per_min == pytest.approx(7.0)
    assert snap1.methods["ES.GetMode"]["timeouts"] == 1

    # Advance past the 300 s window -> old timestamps expire so rolling rate drops to 0
    clock[0] = 1400.0
    snap2 = tracker.snapshot()
    assert snap2.tx_count == 4  # Cumulative counters remain intact
    assert snap2.tx_per_min == 0.0
    assert snap2.rx_per_min == 0.0
    assert snap2.total_per_min == 0.0

    # New burst at t=1400..1450 (5 TX + 5 RX in 5-min window => 1.0 TX/min, 2.0 total/min)
    for i in range(5):
        clock[0] = 1400.0 + i * 10.0
        tracker.record_tx(method="ES.GetStatus", nbytes=50)
        tracker.record_rx(method="ES.GetStatus", nbytes=200, latency_ms=15.0)
    snap3 = tracker.snapshot()
    assert snap3.tx_per_min == pytest.approx(1.0)
    assert snap3.rx_per_min == pytest.approx(1.0)
    assert snap3.total_per_min == pytest.approx(2.0)
    as_dict = snap3.to_dict()
    assert as_dict["total_packets"] == 17
    assert as_dict["methods"]["ES.GetStatus"]["rx"] == 5


def test_marstek_udp_driver_tracks_packets_retries_timeouts_and_skips() -> None:
    """MarstekUdpDriver reports accurate TX/RX packets, bytes, retries, timeouts and skipped writes."""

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
                passive_refresh_interval_s=120.0,
            )

            # Drop first ES.GetMode -> 1 timeout + 1 retry + 1 success; ES.GetStatus -> 1 success
            server.drop_once_methods.add("ES.GetMode")
            status = await driver.async_get_status()
            assert status.available is True

            # Send Passive charge once, then skip an identical repeat
            cfg = ControllerConfig(max_charge_power_w=2500.0, simulation_mode=False)
            c1 = await driver.async_apply_action(
                action=ControlAction.CHARGE, config=cfg, dry_run=False
            )
            c2 = await driver.async_apply_action(
                action=ControlAction.CHARGE, config=cfg, dry_run=False
            )
            assert c1 is not None and c1.sent is True
            assert c2 is not None and c2.sent is False

            m = driver.get_metrics()
            # TX: 2x ES.GetMode + 1x ES.GetStatus + 1x ES.SetMode = 4
            # RX: 1x ES.GetMode + 1x ES.GetStatus + 1x ES.SetMode = 3
            assert m.tx_count == 4
            assert m.rx_count == 3
            assert m.total_packets == 7
            assert m.timeouts == 1
            assert m.retries == 1
            assert m.skipped == 1
            assert m.tx_bytes > 0
            assert m.rx_bytes > 0
            assert m.success_rate_pct == pytest.approx(75.0)
            assert m.avg_latency_ms is not None and m.avg_latency_ms >= 0.0
            assert m.methods["ES.GetMode"]["tx"] == 2
            assert m.methods["ES.GetMode"]["timeouts"] == 1
            assert m.methods["ES.GetMode"]["retries"] == 1
            assert m.methods["ES.SetMode"]["tx"] == 1
            assert m.methods["ES.SetMode"]["skipped"] == 1
        finally:
            transport.close()

    asyncio.run(_run())


def test_shelly_udp_emulator_tracks_rx_tx_and_ignored_packets() -> None:
    """ShellyPro3EmUdpEmulator tracks incoming UDP queries, replies, bytes and malformed packets."""

    class _UdpClient(asyncio.DatagramProtocol):
        def __init__(self) -> None:
            self.queue: asyncio.Queue[bytes] = asyncio.Queue()

        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            self.queue.put_nowait(data)

    async def _run() -> None:
        async def _provider() -> PulseLocalStatus:
            return PulseLocalStatus(
                configured=True,
                available=True,
                total_power_w=640.0,
                power_l1_w=210.0,
                power_l2_w=220.0,
                power_l3_w=210.0,
            )

        emulator = ShellyPro3EmUdpEmulator(
            reading_provider=_provider,
            ports=(0,),
            bind_host="127.0.0.1",
        )
        bound = await emulator.start()
        port = bound[0]

        loop = asyncio.get_running_loop()
        client = _UdpClient()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: client, remote_addr=("127.0.0.1", port)
        )
        try:
            # 1) Valid EM.GetStatus query
            req = json.dumps({"id": 1, "method": "EM.GetStatus", "params": {"id": 0}}).encode()
            transport.sendto(req)
            raw_reply = await asyncio.wait_for(client.queue.get(), timeout=1.5)
            assert json.loads(raw_reply.decode())["result"]["total_act_power"] == pytest.approx(
                640.0, abs=0.01
            )

            # 2) Valid Shelly.GetDeviceInfo query
            req2 = json.dumps({"id": 2, "method": "Shelly.GetDeviceInfo"}).encode()
            transport.sendto(req2)
            await asyncio.wait_for(client.queue.get(), timeout=1.5)

            # 3) Malformed non-JSON packet -> counted as ignored
            transport.sendto(b"not-json-garbage")
            await asyncio.sleep(0.05)

            m = emulator.get_metrics()
            assert m.rx_count == 2
            assert m.tx_count == 2
            assert m.total_packets == 4
            assert m.ignored == 1
            assert m.rx_bytes > 0
            assert m.tx_bytes > 0
            assert m.methods["EM.GetStatus"]["rx"] == 1
            assert m.methods["EM.GetStatus"]["tx"] == 1
            assert m.methods["Shelly.GetDeviceInfo"]["tx"] == 1
        finally:
            transport.close()
            await emulator.stop()

    asyncio.run(_run())


class _SimpleHttpResp:
    def __init__(self, status: int, body: bytes | dict[str, Any] | str) -> None:
        self.status = status
        self._body = body

    async def read(self) -> bytes:
        if isinstance(self._body, bytes):
            return self._body
        if isinstance(self._body, str):
            return self._body.encode("utf-8")
        return json.dumps(self._body).encode("utf-8")

    async def text(self, encoding: str | None = None, errors: str = "strict") -> str:
        return (await self.read()).decode(encoding or "utf-8", errors=errors)

    async def json(self, **kwargs: Any) -> Any:
        if isinstance(self._body, (dict, list)):
            return self._body
        return json.loads(await self.text())

    async def __aenter__(self) -> _SimpleHttpResp:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _SimpleHttpSession:
    def __init__(self, responses: dict[str, _SimpleHttpResp]) -> None:
        self._responses = responses

    def get(self, url: str, **kwargs: Any) -> _SimpleHttpResp:
        for key, resp in self._responses.items():
            if key in url:
                return resp
        return _SimpleHttpResp(404, b"not found")

    def post(self, url: str, **kwargs: Any) -> _SimpleHttpResp:
        return self._responses["POST"]


def test_pulse_http_and_tibber_api_track_requests_and_cache_hits() -> None:
    """Verify both TibberPulseLocalClient and TibberGraphQLProvider track HTTP calls vs cache hits."""

    async def _run() -> None:
        # 1) Tibber Pulse Local HTTP client
        plaintext_meter = (
            "/ISK5\\2MT382-1000\r\n\r\n"
            "1-0:1.8.0*255(001234.567*kWh)\r\n"
            "1-0:16.7.0*255(00420.0*W)\r\n"
            "!\r\n"
        )
        pulse_session = _SimpleHttpSession(
            {
                "test.json": _SimpleHttpResp(200, {"esp32_fw_v": "2062-abc"}),
                "node_data.json": _SimpleHttpResp(200, plaintext_meter),
            }
        )
        pulse = TibberPulseLocalClient(
            host="192.168.1.50",
            session=pulse_session,  # type: ignore[arg-type]
            api_token="secret-token",
        )
        s1 = await pulse.async_get_live_reading(max_age_s=10.0)
        s2 = await pulse.async_get_live_reading(max_age_s=10.0)  # Served from live cache!
        assert s1.available is True and s1.total_power_w == pytest.approx(420.0)
        assert s2.available is True
        pm = pulse.get_metrics()
        # 1x /test.json + 1x /node_data.json = 2 HTTP requests, 1 live_cache hit
        assert pm.tx_count == 2
        assert pm.rx_count == 2
        assert pm.skipped == 1
        assert pm.success_rate_pct == pytest.approx(100.0)
        assert pm.methods["/node_data.json"]["tx"] == 1
        assert pm.methods["live_cache"]["skipped"] == 1

        # 2) Tibber Cloud GraphQL API provider
        now = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
        tibber_payload = {
            "data": {
                "viewer": {
                    "homes": [
                        {
                            "id": "home-1",
                            "currentSubscription": {
                                "priceInfo": {
                                    "today": [
                                        {
                                            "total": 0.25,
                                            "energy": 0.12,
                                            "tax": 0.13,
                                            "startsAt": "2026-12-08T10:00:00+00:00",
                                            "level": "NORMAL",
                                        }
                                    ],
                                    "tomorrow": [],
                                }
                            },
                        }
                    ]
                }
            }
        }
        tibber_session = _SimpleHttpSession({"POST": _SimpleHttpResp(200, tibber_payload)})
        tibber = TibberGraphQLProvider(
            access_token="tok",
            session=tibber_session,  # type: ignore[arg-type]
        )
        p1 = await tibber.async_get_prices(home_id="home-1", now=now)
        p2 = await tibber.async_get_prices(home_id="home-1", now=now)  # Cache hit!
        assert len(p1) == 1 and len(p2) == 1
        tm = tibber.get_metrics()
        assert tm.tx_count == 1
        assert tm.rx_count == 1
        assert tm.skipped == 1
        assert tm.success_rate_pct == pytest.approx(100.0)
        assert tm.methods["PriceInfo:QUARTER_HOURLY"]["tx"] == 1

    asyncio.run(_run())
