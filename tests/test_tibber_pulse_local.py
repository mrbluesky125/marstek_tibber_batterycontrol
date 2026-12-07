"""Unit tests for the local Tibber Pulse Bridge client, SML 1.04 & OBIS decoders."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any

import pytest

from custom_components.marstek_tibber_batterycontrol.providers.tibber_pulse_local import (
    OBIS_CURRENT_L1,
    OBIS_CURRENT_L2,
    OBIS_CURRENT_L3,
    OBIS_EXPORT_TOTAL,
    OBIS_FREQUENCY,
    OBIS_IMPORT_TOTAL,
    OBIS_METER_ID_OLD,
    OBIS_METER_MANUFACTURER,
    OBIS_POWER_L1_EXPORT,
    OBIS_POWER_L1_IMPORT,
    OBIS_POWER_L1_SIGNED,
    OBIS_POWER_L2_SIGNED,
    OBIS_POWER_L3_SIGNED,
    OBIS_POWER_TOTAL_EXPORT,
    OBIS_POWER_TOTAL_IMPORT,
    OBIS_POWER_TOTAL_SIGNED,
    OBIS_VOLTAGE_L1,
    OBIS_VOLTAGE_L2,
    OBIS_VOLTAGE_L3,
    ObisEntry,
    PulseLocalAuthError,
    PulseLocalConnectionError,
    PulseLocalParseError,
    TibberPulseLocalClient,
    apply_bridge_metrics,
    build_pulse_status_from_obis,
    crc16_x25,
    decode_pulse_payload,
    normalize_pulse_host,
    parse_plaintext_obis,
    parse_sml_frame,
)

# ---------------------------------------------------------------------------
# Minimal SML 1.04 binary encoder helpers for deterministic real-frame tests
# ---------------------------------------------------------------------------


def _encode_tl(tag_type: int, length: int) -> bytes:
    """Encode SML TL byte(s) for single- or multi-byte length."""
    if length < 16:
        return bytes([(tag_type << 4) | length])
    # Two-byte extended TL
    high = (length >> 4) & 0x0F
    low = length & 0x0F
    return bytes([0x80 | (tag_type << 4) | high, low])


def _sml_octet(data: bytes | None) -> bytes:
    if data is None:
        return b"\x01"
    # Total length includes TL bytes (1 if len <= 14 else 2)
    total_len = len(data) + (1 if len(data) + 1 < 16 else 2)
    return _encode_tl(0x0, total_len) + data


def _sml_int(value: int | None, size: int = 4) -> bytes:
    if value is None:
        return b"\x01"
    raw = int(value).to_bytes(size, "big", signed=True)
    return _encode_tl(0x5, size + 1) + raw


def _sml_uint(value: int | None, size: int = 1) -> bytes:
    if value is None:
        return b"\x01"
    raw = int(value).to_bytes(size, "big", signed=False)
    return _encode_tl(0x6, size + 1) + raw


def _sml_list(items: list[bytes]) -> bytes:
    return _encode_tl(0x7, len(items)) + b"".join(items)


def _sml_list_entry(
    obis_hex: str,
    value_bytes: bytes,
    *,
    unit: int | None = None,
    scaler: int | None = None,
) -> bytes:
    return _sml_list(
        [
            _sml_octet(bytes.fromhex(obis_hex)),
            b"\x01",  # status
            b"\x01",  # valTime
            _sml_uint(unit, 1) if unit is not None else b"\x01",
            _sml_int(scaler, 1) if scaler is not None else b"\x01",
            value_bytes,
            b"\x01",  # valueSignature
        ]
    )


def _build_sml_frame(
    val_entries: list[bytes],
    *,
    server_id: bytes = b"\x0a\x01EBZ\x01\x00\x01\x02\x03",
    big_endian_crc: bool = False,
) -> bytes:
    """Build a valid SML 1.04 transport v1 frame containing a GetListResponse."""
    get_list_res = _sml_list(
        [
            b"\x01",  # clientId
            _sml_octet(server_id),
            b"\x01",  # listName
            b"\x01",  # actSensorTime
            _sml_list(val_entries),
            b"\x01",  # listSignature
            b"\x01",  # actGatewayTime
        ]
    )
    msg_body = _sml_list([_sml_uint(0x0701, 2), get_list_res])
    sml_msg = _sml_list(
        [
            _sml_octet(b"TX01"),
            _sml_uint(0, 1),
            _sml_uint(0, 1),
            msg_body,
            _sml_uint(0, 2),  # inner message crc placeholder
            b"\x00",  # EndOfSmlMsg
        ]
    )
    escaped_body = sml_msg.replace(b"\x1b\x1b\x1b\x1b", b"\x1b\x1b\x1b\x1b\x1b\x1b\x1b\x1b")
    fill_bytes = (4 - (len(escaped_body) % 4)) % 4
    frame_no_crc = (
        b"\x1b\x1b\x1b\x1b\x01\x01\x01\x01"
        + escaped_body
        + (b"\x00" * fill_bytes)
        + b"\x1b\x1b\x1b\x1b\x1a"
        + bytes([fill_bytes])
    )
    crc = crc16_x25(frame_no_crc)
    crc_bytes = crc.to_bytes(2, "big" if big_endian_crc else "little")
    return frame_no_crc + crc_bytes


# ---------------------------------------------------------------------------
# Fake HTTP session for testing TibberPulseLocalClient
# ---------------------------------------------------------------------------


@dataclass
class _FakeResponse:
    status: int
    body: bytes | str | dict[str, Any] | list[Any] = b""

    async def read(self) -> bytes:
        if isinstance(self.body, bytes):
            return self.body
        if isinstance(self.body, str):
            return self.body.encode("utf-8")
        import json

        return json.dumps(self.body).encode("utf-8")

    async def text(self, encoding: str | None = None, errors: str = "strict") -> str:
        raw = await self.read()
        return raw.decode(encoding or "utf-8", errors=errors)

    async def json(self, **kwargs: Any) -> Any:
        if isinstance(self.body, (dict, list)):
            return self.body
        import json

        return json.loads(await self.text())

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _FakeHttpSession:
    def __init__(self, routes: dict[str, list[_FakeResponse] | _FakeResponse]) -> None:
        self._routes = routes
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        ssl: Any = False,
        timeout: Any = None,
    ) -> _FakeResponse:
        self.calls.append((url, dict(headers or {})))
        entry = self._routes.get(url)
        if entry is None:
            return _FakeResponse(status=404, body=b"Not Found")
        if isinstance(entry, list):
            if len(entry) > 1:
                return entry.pop(0)
            return entry[0]
        return entry


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_crc16_x25_standard_check_vector() -> None:
    """Verify CRC-16/X.25 matches the official ISO/SML 1.04 check value 0x906E."""
    assert crc16_x25(b"123456789") == 0x906E


def test_normalize_pulse_host_variants() -> None:
    """Normalize plain IPs, URLs, hostnames, and custom ports cleanly."""
    assert normalize_pulse_host("192.168.1.50") == "192.168.1.50"
    assert normalize_pulse_host("http://192.168.1.50/") == "192.168.1.50"
    assert normalize_pulse_host("https://tibber-bridge.local:8080/status") == "tibber-bridge.local:8080"
    assert normalize_pulse_host("http://tibber-bridge:80") == "tibber-bridge"
    assert normalize_pulse_host("   ") == ""


def test_parse_sml_frame_full_three_phase_meter() -> None:
    """Decode a full 3-phase SML 1.04 frame including negative export power & scalers."""
    entries = [
        _sml_list_entry(OBIS_METER_MANUFACTURER, _sml_octet(b"EBZ")),
        _sml_list_entry(OBIS_METER_ID_OLD, _sml_octet(b"12345678")),
        _sml_list_entry(OBIS_IMPORT_TOTAL, _sml_uint(123456789, 8), unit=30, scaler=-1),
        _sml_list_entry(OBIS_EXPORT_TOTAL, _sml_uint(45678900, 8), unit=30, scaler=-1),
        _sml_list_entry(OBIS_POWER_TOTAL_SIGNED, _sml_int(-14250, 4), unit=27, scaler=-1),
        _sml_list_entry(OBIS_POWER_L1_SIGNED, _sml_int(3200, 4), unit=27, scaler=-1),
        _sml_list_entry(OBIS_POWER_L2_SIGNED, _sml_int(-21000, 4), unit=27, scaler=-1),
        _sml_list_entry(OBIS_POWER_L3_SIGNED, _sml_int(3550, 4), unit=27, scaler=-1),
        _sml_list_entry(OBIS_VOLTAGE_L1, _sml_uint(2315, 2), unit=35, scaler=-1),
        _sml_list_entry(OBIS_VOLTAGE_L2, _sml_uint(2324, 2), unit=35, scaler=-1),
        _sml_list_entry(OBIS_VOLTAGE_L3, _sml_uint(2308, 2), unit=35, scaler=-1),
        _sml_list_entry(OBIS_CURRENT_L1, _sml_uint(145, 2), unit=33, scaler=-2),
        _sml_list_entry(OBIS_CURRENT_L2, _sml_uint(910, 2), unit=33, scaler=-2),
        _sml_list_entry(OBIS_CURRENT_L3, _sml_uint(160, 2), unit=33, scaler=-2),
        _sml_list_entry(OBIS_FREQUENCY, _sml_uint(5001, 2), unit=44, scaler=-2),
    ]
    frame = _build_sml_frame(entries)

    decoded, protocol, server_id = decode_pulse_payload(frame)
    assert protocol == "sml"
    assert len(decoded) == 15

    status = build_pulse_status_from_obis(decoded, protocol=protocol, server_id=server_id)
    assert status.available is True
    assert status.meter_serial == "EBZ-12345678"
    assert status.total_power_w == pytest.approx(-1425.0)
    assert status.power_l1_w == pytest.approx(320.0)
    assert status.power_l2_w == pytest.approx(-2100.0)
    assert status.power_l3_w == pytest.approx(355.0)
    assert status.voltage_l1_v == pytest.approx(231.5)
    assert status.voltage_l2_v == pytest.approx(232.4)
    assert status.voltage_l3_v == pytest.approx(230.8)
    assert status.current_l1_a == pytest.approx(1.45)
    assert status.current_l2_a == pytest.approx(9.10)
    assert status.current_l3_a == pytest.approx(1.60)
    assert status.frequency_hz == pytest.approx(50.01)
    assert status.total_import_kwh == pytest.approx(12345.6789)
    assert status.total_export_kwh == pytest.approx(4567.89)


def test_parse_sml_frame_big_endian_crc_and_escaped_bytes() -> None:
    """Accept big-endian CRC-16 variants and unescape literal 1B1B1B1B in payload."""
    entries = [
        _sml_list_entry(OBIS_POWER_TOTAL_SIGNED, _sml_int(850, 4), unit=27, scaler=0),
        _sml_list_entry(OBIS_METER_ID_OLD, _sml_octet(b"\x1b\x1b\x1b\x1b\x99")),
    ]
    frame = _build_sml_frame(entries, big_endian_crc=True)
    parsed, _ = parse_sml_frame(frame)
    status = build_pulse_status_from_obis(parsed, protocol="sml")
    assert status.total_power_w == pytest.approx(850.0)
    assert status.meter_serial == "1B1B1B1B99"


def test_parse_sml_frame_rejects_corrupted_crc() -> None:
    """Corrupted bytes from ESP32 buffer glitches must raise PulseLocalParseError."""
    frame = bytearray(
        _build_sml_frame(
            [_sml_list_entry(OBIS_POWER_TOTAL_SIGNED, _sml_int(420, 4), unit=27, scaler=0)]
        )
    )
    frame[-1] ^= 0xFF
    with pytest.raises(PulseLocalParseError, match="CRC-16 mismatch"):
        parse_sml_frame(bytes(frame))


def test_signed_power_combines_separate_import_and_export_obis() -> None:
    """Meters reporting separate import (1.7.0) and export (2.7.0) combine to import - export."""
    entries = [
        ObisEntry(obis=OBIS_POWER_TOTAL_IMPORT[0], value=120, scaler=0, unit=27),
        ObisEntry(obis=OBIS_POWER_TOTAL_EXPORT[0], value=1620, scaler=0, unit=27),
        ObisEntry(obis=OBIS_POWER_L1_IMPORT[0], value=0, scaler=0, unit=27),
        ObisEntry(obis=OBIS_POWER_L1_EXPORT[0], value=800, scaler=0, unit=27),
    ]
    status = build_pulse_status_from_obis(entries, protocol="sml")
    assert status.total_power_w == pytest.approx(-1500.0)
    assert status.power_l1_w == pytest.approx(-800.0)


def test_parse_plaintext_iec_62056_21_and_logarex() -> None:
    """Parse IEC 62056-21 plaintext OBIS frames including unit scaling and Logarex quirks."""
    payload = "\r\n".join(
        [
            "/LOG5LK13BE803039",
            "1-0:1.8.0*255(005432.125*kWh)",
            "1-0:2.8*255(001000.500*kWh)",
            "16.7.0*255(-0.650*kW)",
            "1-0:36.7.0*255(120.5*W)",
            "1-0:56.7.0*255(-890.5*W)",
            "1-0:76.7.0*255(120.0*W)",
            "1-0:32.7.0*255(233.1*V)",
            "1-0:31.7.0*255(520*mA)",
            "1-0:14.7.0*255(49.98*Hz)",
            "1-0:81.7.12255(120*deg)",
            "!",
        ]
    )
    entries = parse_plaintext_obis(payload)
    status = build_pulse_status_from_obis(entries, protocol="plaintext")
    assert status.total_import_kwh == pytest.approx(5432.125)
    assert status.total_export_kwh == pytest.approx(1000.5)
    assert status.total_power_w == pytest.approx(-650.0)
    assert status.power_l1_w == pytest.approx(120.5)
    assert status.power_l2_w == pytest.approx(-890.5)
    assert status.power_l3_w == pytest.approx(120.0)
    assert status.voltage_l1_v == pytest.approx(233.1)
    assert status.current_l1_a == pytest.approx(0.52)
    assert status.frequency_hz == pytest.approx(49.98)


def test_decode_json_impressions_and_parsed_reading() -> None:
    """Decode both imp_data JSON and newer Bridge parsed reading JSON payloads."""
    imp_entries, proto, _ = decode_pulse_payload(
        b'{"$type": "imp_data", "kw": 0.412, "kwh": 12.345}'
    )
    assert proto == "json"
    imp_status = build_pulse_status_from_obis(imp_entries, protocol=proto)
    assert imp_status.total_power_w == pytest.approx(412.0)
    assert imp_status.total_import_kwh == pytest.approx(12.345)

    parsed_json = (
        b'{"p_import_w": 0.0, "p_export_w": 950.0, "p_phase_w": [100.0, -1100.0, 50.0], '
        b'"voltage_v": [231.0, 232.0, 230.5], "current_a": [0.5, 4.8, 0.25], '
        b'"frequency_hz": 50.02, "e_import_wh": 2500500.0, "e_export_wh": 100250.0, '
        b'"meter_brand": "ISK", "meter_id": "998877"}'
    )
    entries, proto2, _ = decode_pulse_payload(parsed_json)
    assert proto2 == "json"
    st = build_pulse_status_from_obis(entries, protocol=proto2)
    assert st.total_power_w == pytest.approx(-950.0)
    assert st.power_l2_w == pytest.approx(-1100.0)
    assert st.voltage_l3_v == pytest.approx(230.5)
    assert st.current_l2_a == pytest.approx(4.8)
    assert st.frequency_hz == pytest.approx(50.02)
    assert st.total_import_kwh == pytest.approx(2500.5)
    assert st.total_export_kwh == pytest.approx(100.25)
    assert st.meter_serial == "ISK-998877"


def test_apply_bridge_metrics_classic_and_2026_09() -> None:
    """Extract battery %, voltage, temperature, RSSI/LQI/PDR for both classic and 2026-09 FW."""
    classic_status = build_pulse_status_from_obis(
        [ObisEntry(obis=OBIS_POWER_TOTAL_SIGNED, value=500, scaler=0, unit=27)],
        protocol="sml",
    )
    apply_bridge_metrics(
        classic_status,
        metrics={
            "node_status": {
                "battery_voltage": 2.8,
                "temperature": 21.5,
                "avg_rssi": -64.2,
                "avg_lqi": 250,
            }
        },
        node_info={"node_id": 1, "eui": "AABBCCDD", "pdr": 99.5},
    )
    assert classic_status.battery_voltage_v == pytest.approx(2.8)
    assert classic_status.battery_pct == 50
    assert classic_status.node_temperature_c == pytest.approx(21.5)
    assert classic_status.rssi_dbm == pytest.approx(-64.2)
    assert classic_status.lqi == pytest.approx(250.0)
    assert classic_status.pdr_pct == pytest.approx(99.5)
    assert classic_status.node_eui == "aabbccdd"

    fw2026_status = build_pulse_status_from_obis(
        [ObisEntry(obis=OBIS_POWER_TOTAL_SIGNED, value=500, scaler=0, unit=27)],
        protocol="sml",
    )
    apply_bridge_metrics(
        fw2026_status,
        metrics={
            "node": {"battery_voltage": 3.12, "temperature": 19.0, "avg_rssi": -58.0},
            "ir": {"avg_lqi": 255},
        },
    )
    assert fw2026_status.battery_voltage_v == pytest.approx(3.12)
    assert fw2026_status.battery_pct == 90
    assert fw2026_status.lqi == pytest.approx(255.0)


def test_client_fw2062_bearer_auth_and_sml_retry() -> None:
    """Verify FW >= 1794 endpoint switching, Bearer token header, and retry on corrupt SML frame."""
    import asyncio

    async def _run() -> None:
        valid_frame = _build_sml_frame(
            [
                _sml_list_entry(OBIS_POWER_TOTAL_SIGNED, _sml_int(1234, 4), unit=27, scaler=0),
                _sml_list_entry(OBIS_POWER_L1_SIGNED, _sml_int(400, 4), unit=27, scaler=0),
                _sml_list_entry(OBIS_POWER_L2_SIGNED, _sml_int(500, 4), unit=27, scaler=0),
                _sml_list_entry(OBIS_POWER_L3_SIGNED, _sml_int(334, 4), unit=27, scaler=0),
            ]
        )
        corrupt_frame = bytearray(valid_frame)
        corrupt_frame[-2] ^= 0x55

        session = _FakeHttpSession(
            {
                # Dirty wrapper around JSON like real Tibber Bridge /test.json
                "http://192.168.1.99/test.json": _FakeResponse(
                    200, 'prefix{"esp32_fw_v": "2062-0e596b9c"}suffix'
                ),
                "http://192.168.1.99/node_data.json?node_id=1": [
                    _FakeResponse(200, bytes(corrupt_frame)),
                    _FakeResponse(200, valid_frame),
                ],
                "http://192.168.1.99/node_metrics.json?node_id=1": _FakeResponse(
                    200, {"node": {"battery_voltage": 3.04, "avg_rssi": -61.0}}
                ),
                "http://192.168.1.99/nodes.json": _FakeResponse(
                    200, [{"node_id": 1, "eui": "0011223344556677", "pdr": 100}]
                ),
            }
        )

        client = TibberPulseLocalClient(
            host="http://192.168.1.99/",
            session=session,
            api_token="my-bridge-token",
            node_id=1,
            max_retries=3,
            retry_delay_s=0.0,
        )
        status = await client.async_test_connection()
        assert status.available is True
        assert status.bridge_fw_version == "2062-0e596b9c"
        assert status.total_power_w == pytest.approx(1234.0)
        assert status.power_l1_w == pytest.approx(400.0)
        assert status.power_l2_w == pytest.approx(500.0)
        assert status.power_l3_w == pytest.approx(334.0)
        assert status.battery_pct == 80
        assert status.node_eui == "0011223344556677"

        # Verify Bearer auth header used on every request
        assert session.calls
        for _, headers in session.calls:
            assert headers.get("Authorization") == "Bearer my-bridge-token"

    asyncio.run(_run())


def test_client_classic_fw_basic_auth_fallback_and_errors() -> None:
    """Verify classic FW Basic Auth, 404 endpoint fallback, and graceful offline/auth handling."""
    import asyncio

    async def _run() -> None:
        valid_frame = _build_sml_frame(
            [_sml_list_entry(OBIS_POWER_TOTAL_SIGNED, _sml_int(650, 4), unit=27, scaler=0)]
        )
        session = _FakeHttpSession(
            {
                "http://tibber-bridge/test.json": _FakeResponse(404, b""),
                "http://tibber-bridge/data.json?node_id=2": _FakeResponse(200, valid_frame),
                "http://tibber-bridge/metrics.json?node_id=2": _FakeResponse(
                    200, {"node_status": {"battery_voltage": 2.96}}
                ),
                "http://tibber-bridge/nodes.json": _FakeResponse(200, []),
            }
        )
        client = TibberPulseLocalClient(
            host="tibber-bridge",
            session=session,
            password="secret-bridge-password",
            node_id=2,
            retry_delay_s=0.0,
        )
        status = await client.async_get_status()
        assert status.available is True
        assert status.total_power_w == pytest.approx(650.0)
        assert status.battery_pct == 70

        expected_auth = "Basic " + base64.b64encode(b"admin:secret-bridge-password").decode("ascii")
        assert session.calls[0][1]["Authorization"] == expected_auth

        # Auto-fallback from data.json (404) to node_data.json (200) if /test.json is absent
        fallback_session = _FakeHttpSession(
            {
                "http://192.168.1.55/test.json": _FakeResponse(404, b""),
                "http://192.168.1.55/node_data.json?node_id=1": _FakeResponse(200, valid_frame),
                "http://192.168.1.55/node_metrics.json?node_id=1": _FakeResponse(200, {}),
                "http://192.168.1.55/nodes.json": _FakeResponse(200, []),
            }
        )
        fallback_client = TibberPulseLocalClient(
            host="192.168.1.55",
            session=fallback_session,
            api_token="tok",
            retry_delay_s=0.0,
        )
        fb_status = await fallback_client.async_get_status()
        assert fb_status.available is True
        assert fb_status.total_power_w == pytest.approx(650.0)
        assert fallback_client.data_url == "http://192.168.1.55/node_data.json?node_id=1"

        # 401 raises PulseLocalAuthError on test_connection, returns available=False on get_status
        unauth_session = _FakeHttpSession(
            {"http://tibber-bridge/test.json": _FakeResponse(401, b"Unauthorized")}
        )
        unauth_client = TibberPulseLocalClient(
            host="tibber-bridge",
            session=unauth_session,
            password="wrong",
            retry_delay_s=0.0,
        )
        with pytest.raises(PulseLocalAuthError):
            await unauth_client.async_test_connection()

        offline_status = await unauth_client.async_get_status()
        assert offline_status.configured is True
        assert offline_status.available is False
        assert offline_status.last_error is not None

        # 404 on both data endpoints raises PulseLocalConnectionError on test_connection
        not_found_session = _FakeHttpSession({})
        not_found_client = TibberPulseLocalClient(
            host="tibber-bridge",
            session=not_found_session,
            api_token="tok",
            retry_delay_s=0.0,
        )
        with pytest.raises(PulseLocalConnectionError):
            await not_found_client.async_test_connection()

    asyncio.run(_run())


def test_client_fast_live_reading_cache_and_stale_fallback() -> None:
    """Verify fast live cache avoids hammering the bridge and falls back cleanly on transient errors."""
    import asyncio

    async def _run() -> None:
        frame1 = _build_sml_frame(
            [_sml_list_entry(OBIS_POWER_TOTAL_SIGNED, _sml_int(900, 4), unit=27, scaler=0)]
        )
        frame2 = _build_sml_frame(
            [_sml_list_entry(OBIS_POWER_TOTAL_SIGNED, _sml_int(-450, 4), unit=27, scaler=0)]
        )
        session = _FakeHttpSession(
            {
                "http://192.168.1.77/test.json": _FakeResponse(404, b""),
                "http://192.168.1.77/data.json?node_id=1": [
                    _FakeResponse(200, frame1),
                    _FakeResponse(500, b"transient glitch"),
                    _FakeResponse(200, frame2),
                ],
            }
        )
        client = TibberPulseLocalClient(
            host="192.168.1.77",
            session=session,
            password="pw",
            retry_delay_s=0.0,
        )

        # First call fetches from bridge
        s1 = await client.async_get_live_reading(max_age_s=10.0, stale_fallback_s=15.0)
        assert s1.available is True
        assert s1.total_power_w == pytest.approx(900.0)
        calls_after_first = len(session.calls)

        # Second call within max_age_s returns cached reading without touching HTTP
        s2 = await client.async_get_live_reading(max_age_s=10.0, stale_fallback_s=15.0)
        assert s2.total_power_w == pytest.approx(900.0)
        assert len(session.calls) == calls_after_first

        # Force refresh -> HTTP 500 glitch -> still returns recent cached value within stale_fallback_s
        s3 = await client.async_get_live_reading(max_age_s=0.0, stale_fallback_s=15.0)
        assert s3.available is True
        assert s3.total_power_w == pytest.approx(900.0)

        # Next refresh succeeds with new export power (-450 W)
        s4 = await client.async_get_live_reading(max_age_s=0.0, stale_fallback_s=15.0)
        assert s4.available is True
        assert s4.total_power_w == pytest.approx(-450.0)

    asyncio.run(_run())
