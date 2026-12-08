"""Local HTTP client and zero-dependency SML/OBIS decoder for the Tibber Pulse Bridge.

Communicates directly with a Tibber Pulse Bridge on the local network (no Tibber
Cloud real-time API required) to retrieve live total grid power, per-phase active
power (L1/L2/L3), voltages, currents, grid frequency, total import/export energy,
and Pulse/Bridge diagnostic telemetry.

Protocol endpoints and OBIS mappings support both classic Bridge firmware
(``/data.json``, ``/metrics.json``, Basic Auth) and newer Bridge firmware ≥ 1794/2062
(``/node_data.json``, ``/node_metrics.json``, Bearer API Token).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

from ..const import (
    DEFAULT_PULSE_NODE_ID,
    PULSE_HTTP_TIMEOUT_SECONDS,
    PULSE_MAX_READ_RETRIES,
    PULSE_METRICS_INTERVAL_SECONDS,
    PULSE_NODES_INTERVAL_SECONDS,
)
from ..core.metrics import ChannelMetricsSnapshot, ChannelMetricsTracker
from ..core.models import PulseLocalStatus

try:  # Use aiohttp.ClientTimeout in Home Assistant when available
    import aiohttp
except ModuleNotFoundError:  # pragma: no cover - standalone pytest without aiohttp
    aiohttp = None  # type: ignore[assignment]

_LOGGER = logging.getLogger(__name__)

# SML 1.04 transport v1 framing markers
_SML_START_SEQ = b"\x1b\x1b\x1b\x1b\x01\x01\x01\x01"
_SML_ESC_SEQ = b"\x1b\x1b\x1b\x1b"
_SML_END_PREFIX = b"\x1b\x1b\x1b\x1b\x1a"
_SML_GET_LIST_RES_TAG = 0x0701

# Sentinel for SML EndOfSmlMsg (0x00)
_END_OF_MSG = object()

# Pulse battery voltage estimation bounds (2x AA lithium/alkaline)
_PULSE_BATTERY_MIN_V = 2.4
_PULSE_BATTERY_MAX_V = 3.2

# Firmware threshold where /node_data.json & /node_metrics.json replaced /data.json & /metrics.json
_FW_NEW_ENDPOINTS_MIN = 1794

# Plaintext OBIS / IEC 62056-21 regex helpers
_RE_TWO_DIGIT_OBIS = re.compile(r"^([^.]*\.[^.]*?)(\*[^.(]*)?(\(.*$)")
_RE_PLAINTEXT_OBIS = re.compile(
    r"^\s*(\d+)-(\d+):(\d+)\.(\d+)\.(\d+)(?:\*(\d+))?\(([^)]*)\)"
)

# Standard OBIS 12-char hex codes (6-byte format A-B:C.D.E*F)
OBIS_IMPORT_TOTAL = "0100010800ff"  # 1-0:1.8.0*255 (Wh)
OBIS_EXPORT_TOTAL = "0100020800ff"  # 1-0:2.8.0*255 (Wh)

OBIS_POWER_TOTAL_SIGNED = "0100100700ff"  # 1-0:16.7.0*255 (W, signed)
OBIS_POWER_TOTAL_ABS = "01000f0700ff"  # 1-0:15.7.0*255 (W)
OBIS_POWER_TOTAL_IMPORT = ("0100010700ff", "01000107ffff")  # 1-0:1.7.0 / 1.7.255 (+W)
OBIS_POWER_TOTAL_EXPORT = ("0100020700ff",)  # 1-0:2.7.0 (-W)

OBIS_POWER_L1_SIGNED = "0100240700ff"  # 1-0:36.7.0*255
OBIS_POWER_L1_ABS = "0100230700ff"  # 1-0:35.7.0*255
OBIS_POWER_L1_IMPORT = ("0100150700ff", "01001507ffff")  # 1-0:21.7.0 / 21.7.255
OBIS_POWER_L1_EXPORT = ("0100160700ff",)  # 1-0:22.7.0

OBIS_POWER_L2_SIGNED = "0100380700ff"  # 1-0:56.7.0*255
OBIS_POWER_L2_ABS = "0100370700ff"  # 1-0:55.7.0*255
OBIS_POWER_L2_IMPORT = ("0100290700ff", "01002907ffff")  # 1-0:41.7.0 / 41.7.255
OBIS_POWER_L2_EXPORT = ("01002a0700ff",)  # 1-0:42.7.0

OBIS_POWER_L3_SIGNED = "01004c0700ff"  # 1-0:76.7.0*255
OBIS_POWER_L3_ABS = "01004b0700ff"  # 1-0:75.7.0*255
OBIS_POWER_L3_IMPORT = ("01003d0700ff", "01003d07ffff")  # 1-0:61.7.0 / 61.7.255
OBIS_POWER_L3_EXPORT = ("01003e0700ff",)  # 1-0:62.7.0

OBIS_VOLTAGE_L1 = "0100200700ff"  # 1-0:32.7.0*255 (V)
OBIS_VOLTAGE_L2 = "0100340700ff"  # 1-0:52.7.0*255 (V)
OBIS_VOLTAGE_L3 = "0100480700ff"  # 1-0:72.7.0*255 (V)

OBIS_CURRENT_L1 = "01001f0700ff"  # 1-0:31.7.0*255 (A)
OBIS_CURRENT_L2 = "0100330700ff"  # 1-0:51.7.0*255 (A)
OBIS_CURRENT_L3 = "0100470700ff"  # 1-0:71.7.0*255 (A)

OBIS_FREQUENCY = "01000e0700ff"  # 1-0:14.7.0*255 (Hz)

OBIS_METER_MANUFACTURER = "010060320101"  # 1-0:96.50.1*1
OBIS_METER_ID_NEW = "0100605a0201"  # 1-0:96.90.2*1
OBIS_METER_ID_OLD = "0100600100ff"  # 1-0:96.1.0*255


class PulseLocalError(Exception):
    """Base error for local Tibber Pulse Bridge communication or decoding."""


class PulseLocalAuthError(PulseLocalError):
    """Raised when the Tibber Pulse Bridge rejects the API token or admin password."""


class PulseLocalConnectionError(PulseLocalError):
    """Raised when the Tibber Pulse Bridge cannot be reached over HTTP."""


class PulseLocalParseError(PulseLocalError):
    """Raised when a meter payload from the Bridge cannot be decoded or fails CRC."""


class PulseHttpResponse(Protocol):
    """Minimal protocol matching aiohttp.ClientResponse for GET requests."""

    status: int

    async def read(self) -> bytes:
        """Read raw response bytes."""

    async def text(self, encoding: str | None = None, errors: str = "strict") -> str:
        """Decode response body as text."""

    async def json(self, **kwargs: Any) -> Any:
        """Decode response body as JSON."""

    async def __aenter__(self) -> PulseHttpResponse:
        ...

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        ...


class PulseHttpSession(Protocol):
    """Minimal protocol matching aiohttp.ClientSession for GET requests."""

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        ssl: Any = False,
        timeout: Any = None,
    ) -> PulseHttpResponse:
        """Perform an HTTP GET request."""


@dataclass(frozen=True, slots=True)
class ObisEntry:
    """Single decoded OBIS measurement entry."""

    obis: str  # 12-char lowercase hex (e.g. "0100100700ff")
    value: Any
    scaler: int | None = None
    unit: int | None = None
    status: int | None = None

    def numeric_value(self) -> float | None:
        """Return the scaled float value if numeric, otherwise None."""
        if isinstance(self.value, bool) or not isinstance(self.value, (int, float)):
            return None
        scale = 10 ** int(self.scaler) if self.scaler is not None else 1
        return float(self.value) * scale

    def string_value(self) -> str | None:
        """Return a clean string representation for identifier/serial entries."""
        if isinstance(self.value, str):
            cleaned = self.value.strip()
            return cleaned or None
        if isinstance(self.value, (bytes, bytearray)):
            raw = bytes(self.value)
            if not raw:
                return None
            # Prefer readable ASCII if all bytes are printable ASCII
            if all(0x20 <= b <= 0x7E for b in raw):
                cleaned = raw.decode("ascii").strip()
                return cleaned or None
            return raw.hex().upper()
        if isinstance(self.value, int) and not isinstance(self.value, bool):
            return str(self.value)
        return None


def _make_timeout(seconds: float) -> Any:
    if aiohttp is not None:
        return aiohttp.ClientTimeout(total=seconds)
    return seconds


def normalize_pulse_host(host: str) -> str:
    """Normalize a user-provided bridge host/IP/URL into ``host`` or ``host:port``."""
    cleaned = host.strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    parsed = urlparse(cleaned)
    hostname = parsed.hostname or ""
    if not hostname:
        return host.strip().rstrip("/")
    if parsed.port is not None and parsed.port != 80:
        return f"{hostname}:{parsed.port}"
    return hostname


def crc16_x25(data: bytes | bytearray | memoryview) -> int:
    """Compute CRC-16/X.25 (DIN EN 62056-5-3 / SML 1.04 standard).

    Reflected polynomial 0x8408, initial value 0xFFFF, final XOR 0xFFFF.
    Standard check vector: ``crc16_x25(b"123456789") == 0x906E``.
    """
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
    return crc ^ 0xFFFF


def _find_sml_frame_bounds(payload: bytes) -> tuple[int, int, int]:
    """Locate the first complete SML 1.04 frame in ``payload``.

    Returns ``(body_start, body_end, fill_bytes)`` after verifying the trailing CRC-16.
    Raises ``PulseLocalParseError`` if incomplete or if CRC verification fails.
    """
    start = payload.find(_SML_START_SEQ)
    if start < 0:
        raise PulseLocalParseError("SML start escape sequence not found")

    scan_pos = start + len(_SML_START_SEQ)
    end_marker_pos = -1
    payload_len = len(payload)

    while scan_pos <= payload_len - 8:
        idx = payload.find(_SML_ESC_SEQ, scan_pos)
        if idx < 0 or idx + 8 > payload_len:
            break
        # Escaped literal 1B 1B 1B 1B inside body -> skip all 8 bytes
        if payload[idx + 4 : idx + 8] == _SML_ESC_SEQ:
            scan_pos = idx + 8
            continue
        if payload[idx + 4] == 0x1A:
            end_marker_pos = idx
            break
        scan_pos = idx + 4

    if end_marker_pos < 0 or end_marker_pos + 8 > payload_len:
        raise PulseLocalParseError("SML end escape sequence not found or truncated")

    fill_bytes = payload[end_marker_pos + 5]
    if fill_bytes > 3:
        raise PulseLocalParseError(f"Invalid SML padding length: {fill_bytes}")

    crc_lo = payload[end_marker_pos + 6]
    crc_hi = payload[end_marker_pos + 7]
    expected_le = (crc_hi << 8) | crc_lo
    expected_be = (crc_lo << 8) | crc_hi

    computed_crc = crc16_x25(memoryview(payload)[start : end_marker_pos + 6])
    if computed_crc not in (expected_le, expected_be):
        raise PulseLocalParseError(
            f"SML CRC-16 mismatch (computed=0x{computed_crc:04x}, "
            f"frame_le=0x{expected_le:04x}, frame_be=0x{expected_be:04x})"
        )

    body_start = start + len(_SML_START_SEQ)
    body_end = end_marker_pos - fill_bytes
    if body_end < body_start:
        raise PulseLocalParseError("Invalid SML body bounds")
    return body_start, body_end, fill_bytes


def _decode_sml_tlv(data: bytes, pos: int, end: int, depth: int = 0) -> tuple[Any, int]:
    """Decode one SML TLV element starting at ``pos``."""
    if depth > 16:
        raise PulseLocalParseError("SML TLV nesting depth exceeded")
    if pos >= end:
        raise PulseLocalParseError("Unexpected end of SML data")

    first = data[pos]
    pos += 1

    if first == 0x00:
        return _END_OF_MSG, pos

    tag_type = (first >> 4) & 0x07
    length = first & 0x0F
    tl_bytes = 1
    curr = first
    while curr & 0x80:
        if pos >= end:
            raise PulseLocalParseError("Truncated extended SML TL field")
        curr = data[pos]
        pos += 1
        tl_bytes += 1
        length = (length << 4) | (curr & 0x0F)

    if tag_type == 0x07:
        # List: length is the number of child elements
        items: list[Any] = []
        for _ in range(length):
            item, pos = _decode_sml_tlv(data, pos, end, depth + 1)
            items.append(item)
        return items, pos

    byte_len = length - tl_bytes
    if byte_len < 0 or pos + byte_len > end:
        raise PulseLocalParseError(
            f"Invalid SML TLV byte length ({byte_len}) at offset {pos}"
        )

    raw = data[pos : pos + byte_len]
    pos += byte_len

    if byte_len == 0:
        return None, pos
    if tag_type == 0x00:
        return bytes(raw), pos
    if tag_type == 0x04:
        return raw != b"\x00", pos
    if tag_type == 0x05:
        return int.from_bytes(raw, "big", signed=True), pos
    if tag_type == 0x06:
        return int.from_bytes(raw, "big", signed=False), pos

    # Unknown SML type -> return raw bytes conservatively
    return bytes(raw), pos


def _extract_entries_from_sml_messages(messages: list[Any]) -> tuple[list[ObisEntry], bytes | None]:
    """Extract ObisEntry list and optional server_id from decoded SML message lists."""
    entries: list[ObisEntry] = []
    server_id: bytes | None = None

    for msg in messages:
        if not isinstance(msg, list) or len(msg) < 4:
            continue
        msg_body = msg[3]
        if not isinstance(msg_body, list) or len(msg_body) < 2:
            continue
        body_tag, body_payload = msg_body[0], msg_body[1]
        if body_tag != _SML_GET_LIST_RES_TAG or not isinstance(body_payload, list):
            continue

        if len(body_payload) >= 2 and isinstance(body_payload[1], bytes) and server_id is None:
            server_id = body_payload[1]

        # Standard SML_GetList.Res puts valList at index 4; search list children safely
        val_list = body_payload[4] if len(body_payload) >= 5 else None
        if not isinstance(val_list, list):
            continue

        for raw_entry in val_list:
            if not isinstance(raw_entry, list) or len(raw_entry) < 6:
                continue
            obj_name = raw_entry[0]
            if not isinstance(obj_name, bytes) or len(obj_name) != 6:
                continue
            obis_hex = obj_name.hex()
            status = raw_entry[1] if isinstance(raw_entry[1], int) else None
            unit = raw_entry[3] if isinstance(raw_entry[3], int) else None
            scaler = raw_entry[4] if isinstance(raw_entry[4], int) else None
            value = raw_entry[5]
            entries.append(
                ObisEntry(
                    obis=obis_hex,
                    value=value,
                    scaler=scaler,
                    unit=unit,
                    status=status,
                )
            )

    return entries, server_id


def parse_sml_frame(payload: bytes) -> tuple[list[ObisEntry], bytes | None]:
    """Parse a binary SML 1.04 frame into ``(entries, server_id)``."""
    body_start, body_end, _ = _find_sml_frame_bounds(payload)
    body = payload[body_start:body_end].replace(_SML_ESC_SEQ + _SML_ESC_SEQ, _SML_ESC_SEQ)

    messages: list[Any] = []
    pos = 0
    end = len(body)
    while pos < end:
        item, pos = _decode_sml_tlv(body, pos, end)
        if item is _END_OF_MSG:
            continue
        if isinstance(item, list):
            messages.append(item)

    entries, server_id = _extract_entries_from_sml_messages(messages)
    if not entries:
        raise PulseLocalParseError("SML frame decoded cleanly but contained no OBIS entries")
    return entries, server_id


def _normalize_plaintext_unit_and_value(raw_val: str) -> tuple[Any, int | None]:
    """Parse a plaintext OBIS value such as ``00123.45*kWh`` or ``-450.2*W``."""
    text = raw_val.strip()
    if "*" not in text:
        try:
            return (float(text) if "." in text else int(text)), None
        except ValueError:
            return text, None

    num_str, unit_str = text.split("*", 1)
    num_str = num_str.strip()
    unit_clean = unit_str.strip()
    try:
        value: float | int = float(num_str) if "." in num_str else int(num_str)
    except ValueError:
        return text, None

    unit_lower = unit_clean.lower()
    if unit_lower == "kwh":
        return float(value) * 1000.0, 30
    if unit_lower == "wh":
        return float(value), 30
    if unit_lower == "kw":
        return float(value) * 1000.0, 27
    if unit_lower == "w":
        return float(value), 27
    if unit_lower == "kv":
        return float(value) * 1000.0, 35
    if unit_lower == "v":
        return float(value), 35
    if unit_lower == "ma":
        return float(value) / 1000.0, 33
    if unit_lower == "a":
        return float(value), 33
    if unit_lower == "hz":
        return float(value), 44
    return float(value), None


def parse_plaintext_obis(plaintext: str) -> list[ObisEntry]:
    """Parse IEC 62056-21 / Logarex plaintext OBIS frames into ObisEntry items."""
    text = plaintext.replace(" ", "\r") if "\r" not in plaintext and "\n" not in plaintext else plaintext
    entries: list[ObisEntry] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("/"):
            continue
        if line == "!":
            break

        # Insert missing '.0' for two-digit OBIS codes like '1-0:1.8*255(...)'
        line = _RE_TWO_DIGIT_OBIS.sub(r"\1.0\2\3", line, count=1)

        # Prepend default medium/channel '1-0:' if omitted in IEC 62056-21 frames
        if len(line) >= 4 and line[1] != "-" and ":" not in line[:4] and "(" in line and ")" in line:
            line = f"1-0:{line}"

        match = _RE_PLAINTEXT_OBIS.match(line)
        if not match:
            continue

        parts = [int(match.group(i)) for i in range(1, 6)]
        f_val = int(match.group(6)) if match.group(6) is not None else 255

        # Logarex quirk: 81.7.12255 instead of 81.7.12*255
        if parts[4] > 255 and f_val == 255 and str(parts[4]).endswith("255"):
            trimmed = str(parts[4])[:-3]
            if trimmed.isdigit():
                parts[4] = int(trimmed)

        parts.append(f_val)
        if any(v < 0 or v > 255 for v in parts):
            continue

        obis_hex = bytes(parts).hex()
        value, unit = _normalize_plaintext_unit_and_value(match.group(7))
        entries.append(ObisEntry(obis=obis_hex, value=value, scaler=0, unit=unit))

    if not entries:
        raise PulseLocalParseError("Plaintext payload contained no valid OBIS entries")
    return entries


def parse_json_reading(data: dict[str, Any]) -> list[ObisEntry]:
    """Parse Tibber Pulse JSON meter payloads (Impressions Ambient or parsed reading JSON)."""
    entries: list[ObisEntry] = []

    if data.get("$type") == "imp_data":
        kw = data.get("kw")
        if isinstance(kw, (int, float)) and not isinstance(kw, bool):
            entries.append(ObisEntry(obis=OBIS_POWER_TOTAL_SIGNED, value=float(kw) * 1000.0, scaler=0, unit=27))
        kwh = data.get("kwh")
        if isinstance(kwh, (int, float)) and not isinstance(kwh, bool):
            entries.append(ObisEntry(obis=OBIS_IMPORT_TOTAL, value=float(kwh) * 1000.0, scaler=0, unit=30))
        if not entries:
            raise PulseLocalParseError("Impressions JSON payload missing 'kw' and 'kwh'")
        return entries

    # Newer Tibber Bridge parsed JSON reading format
    scalar_map = (
        ("p_import_w", OBIS_POWER_TOTAL_IMPORT[0], 27),
        ("p_export_w", OBIS_POWER_TOTAL_EXPORT[0], 27),
        ("e_import_wh", OBIS_IMPORT_TOTAL, 30),
        ("e_export_wh", OBIS_EXPORT_TOTAL, 30),
        ("frequency_hz", OBIS_FREQUENCY, 44),
    )
    for key, obis_hex, unit in scalar_map:
        val = data.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            entries.append(ObisEntry(obis=obis_hex, value=float(val), scaler=0, unit=unit))

    phase_lists = (
        ("p_phase_w", (OBIS_POWER_L1_SIGNED, OBIS_POWER_L2_SIGNED, OBIS_POWER_L3_SIGNED), 27),
        ("voltage_v", (OBIS_VOLTAGE_L1, OBIS_VOLTAGE_L2, OBIS_VOLTAGE_L3), 35),
        ("current_a", (OBIS_CURRENT_L1, OBIS_CURRENT_L2, OBIS_CURRENT_L3), 33),
    )
    for key, obis_tuple, unit in phase_lists:
        raw_list = data.get(key)
        if isinstance(raw_list, list):
            for idx, val in enumerate(raw_list[:3]):
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    entries.append(ObisEntry(obis=obis_tuple[idx], value=float(val), scaler=0, unit=unit))

    if isinstance(data.get("meter_brand"), str) and data["meter_brand"].strip():
        entries.append(ObisEntry(obis=OBIS_METER_MANUFACTURER, value=data["meter_brand"].strip()))
    if isinstance(data.get("meter_id"), str) and data["meter_id"].strip():
        entries.append(ObisEntry(obis=OBIS_METER_ID_OLD, value=data["meter_id"].strip()))

    if not entries:
        raise PulseLocalParseError("JSON meter payload contained no recognized measurements")
    return entries


def decode_pulse_payload(raw_bytes: bytes) -> tuple[list[ObisEntry], str, bytes | None]:
    """Auto-detect and decode SML 1.04, JSON, or plaintext OBIS payload from the Bridge."""
    if not raw_bytes:
        raise PulseLocalParseError("Empty response body from Tibber Pulse Bridge")

    # 1) Binary SML 1.04 frame
    if _SML_START_SEQ in raw_bytes:
        entries, server_id = parse_sml_frame(raw_bytes)
        return entries, "sml", server_id

    stripped = raw_bytes.lstrip()
    # 2) JSON payload (imp_data or parsed reading JSON)
    if stripped.startswith(b"{"):
        try:
            decoded_json = json.loads(stripped.decode("utf-8", errors="ignore"))
        except json.JSONDecodeError as err:
            raise PulseLocalParseError(f"Invalid JSON payload from Pulse Bridge: {err}") from err
        if isinstance(decoded_json, dict):
            return parse_json_reading(decoded_json), "json", None

    # 3) Plaintext IEC 62056-21 / Logarex OBIS
    text = raw_bytes.decode("latin-1", errors="ignore")
    return parse_plaintext_obis(text), "plaintext", None


def _lookup_numeric(obis_map: dict[str, ObisEntry], *codes: str) -> float | None:
    for code in codes:
        entry = obis_map.get(code)
        if entry is not None:
            val = entry.numeric_value()
            if val is not None:
                return val
    return None


def _resolve_signed_power(
    obis_map: dict[str, ObisEntry],
    *,
    signed_code: str,
    import_codes: tuple[str, ...],
    export_codes: tuple[str, ...],
    abs_code: str,
) -> float | None:
    """Resolve signed active power (+import / -export) across German smart meter dialects."""
    signed_val = _lookup_numeric(obis_map, signed_code)
    if signed_val is not None:
        return signed_val

    imp_val = _lookup_numeric(obis_map, *import_codes)
    exp_val = _lookup_numeric(obis_map, *export_codes)
    if imp_val is not None and exp_val is not None:
        return imp_val - exp_val
    if imp_val is not None:
        return imp_val
    if exp_val is not None:
        return -abs(exp_val)

    return _lookup_numeric(obis_map, abs_code)


def _format_meter_serial(obis_map: dict[str, ObisEntry], server_id: bytes | None = None) -> str | None:
    manufacturer = (
        obis_map[OBIS_METER_MANUFACTURER].string_value()
        if OBIS_METER_MANUFACTURER in obis_map
        else None
    )
    meter_id = (
        (obis_map[OBIS_METER_ID_NEW].string_value() if OBIS_METER_ID_NEW in obis_map else None)
        or (obis_map[OBIS_METER_ID_OLD].string_value() if OBIS_METER_ID_OLD in obis_map else None)
        or (server_id.hex().upper() if server_id else None)
    )
    if manufacturer and meter_id:
        return f"{manufacturer}-{meter_id}"
    return meter_id or manufacturer


def build_pulse_status_from_obis(
    entries: list[ObisEntry],
    *,
    protocol: str,
    server_id: bytes | None = None,
    bridge_fw_version: str | None = None,
) -> PulseLocalStatus:
    """Map decoded OBIS entries into a normalized ``PulseLocalStatus``."""
    obis_map: dict[str, ObisEntry] = {entry.obis: entry for entry in entries}

    power_l1 = _resolve_signed_power(
        obis_map,
        signed_code=OBIS_POWER_L1_SIGNED,
        import_codes=OBIS_POWER_L1_IMPORT,
        export_codes=OBIS_POWER_L1_EXPORT,
        abs_code=OBIS_POWER_L1_ABS,
    )
    power_l2 = _resolve_signed_power(
        obis_map,
        signed_code=OBIS_POWER_L2_SIGNED,
        import_codes=OBIS_POWER_L2_IMPORT,
        export_codes=OBIS_POWER_L2_EXPORT,
        abs_code=OBIS_POWER_L2_ABS,
    )
    power_l3 = _resolve_signed_power(
        obis_map,
        signed_code=OBIS_POWER_L3_SIGNED,
        import_codes=OBIS_POWER_L3_IMPORT,
        export_codes=OBIS_POWER_L3_EXPORT,
        abs_code=OBIS_POWER_L3_ABS,
    )

    total_power = _resolve_signed_power(
        obis_map,
        signed_code=OBIS_POWER_TOTAL_SIGNED,
        import_codes=OBIS_POWER_TOTAL_IMPORT,
        export_codes=OBIS_POWER_TOTAL_EXPORT,
        abs_code=OBIS_POWER_TOTAL_ABS,
    )
    if total_power is None and power_l1 is not None and power_l2 is not None and power_l3 is not None:
        total_power = power_l1 + power_l2 + power_l3

    import_wh = _lookup_numeric(obis_map, OBIS_IMPORT_TOTAL)
    export_wh = _lookup_numeric(obis_map, OBIS_EXPORT_TOTAL)

    compact_obis: dict[str, Any] = {}
    for code, entry in obis_map.items():
        num = entry.numeric_value()
        compact_obis[code] = round(num, 4) if num is not None else entry.string_value()

    return PulseLocalStatus(
        configured=True,
        available=True,
        total_power_w=round(total_power, 2) if total_power is not None else None,
        power_l1_w=round(power_l1, 2) if power_l1 is not None else None,
        power_l2_w=round(power_l2, 2) if power_l2 is not None else None,
        power_l3_w=round(power_l3, 2) if power_l3 is not None else None,
        voltage_l1_v=_round_opt(_lookup_numeric(obis_map, OBIS_VOLTAGE_L1), 2),
        voltage_l2_v=_round_opt(_lookup_numeric(obis_map, OBIS_VOLTAGE_L2), 2),
        voltage_l3_v=_round_opt(_lookup_numeric(obis_map, OBIS_VOLTAGE_L3), 2),
        current_l1_a=_round_opt(_lookup_numeric(obis_map, OBIS_CURRENT_L1), 3),
        current_l2_a=_round_opt(_lookup_numeric(obis_map, OBIS_CURRENT_L2), 3),
        current_l3_a=_round_opt(_lookup_numeric(obis_map, OBIS_CURRENT_L3), 3),
        frequency_hz=_round_opt(_lookup_numeric(obis_map, OBIS_FREQUENCY), 3),
        total_import_kwh=round(import_wh / 1000.0, 5) if import_wh is not None else None,
        total_export_kwh=round(export_wh / 1000.0, 5) if export_wh is not None else None,
        meter_serial=_format_meter_serial(obis_map, server_id),
        bridge_fw_version=bridge_fw_version,
        protocol=protocol,
        obis_values=compact_obis,
        last_error=None,
    )


def _round_opt(value: float | None, digits: int) -> float | None:
    return round(value, digits) if value is not None else None


def _first_numeric(mapping: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def apply_bridge_metrics(
    status: PulseLocalStatus,
    *,
    metrics: dict[str, Any] | None = None,
    node_info: dict[str, Any] | None = None,
) -> None:
    """Enrich ``PulseLocalStatus`` with Pulse/Bridge diagnostic metrics (classic & 2026-09+ FW)."""
    if isinstance(metrics, dict) and metrics:
        if "node_status" in metrics or "hub_attachments" in metrics:
            node_section = metrics.get("node_status") or {}
        else:
            ir_sec = metrics.get("ir") if isinstance(metrics.get("ir"), dict) else {}
            node_sec = metrics.get("node") if isinstance(metrics.get("node"), dict) else {}
            node_section = {**ir_sec, **node_sec}

        if isinstance(node_section, dict):
            bat_v = _first_numeric(node_section, "battery_voltage", "node_battery_voltage")
            if bat_v is not None:
                status.battery_voltage_v = round(bat_v, 3)
                ratio = (bat_v - _PULSE_BATTERY_MIN_V) / (
                    _PULSE_BATTERY_MAX_V - _PULSE_BATTERY_MIN_V
                )
                status.battery_pct = int(round(max(0.0, min(1.0, ratio)) * 100))

            temp_c = _first_numeric(node_section, "temperature", "node_temperature")
            if temp_c is not None:
                status.node_temperature_c = round(temp_c, 2)

            rssi = _first_numeric(node_section, "avg_rssi", "node_avg_rssi")
            if rssi is not None:
                status.rssi_dbm = round(rssi, 1)

            lqi = _first_numeric(node_section, "avg_lqi", "node_avg_lqi")
            if lqi is not None:
                status.lqi = round(lqi, 1)

    if isinstance(node_info, dict) and node_info:
        eui = node_info.get("eui")
        if isinstance(eui, str) and eui.strip():
            status.node_eui = eui.strip().lower()
        if status.rssi_dbm is None:
            rssi = _first_numeric(node_info, "average_rssi", "rssi")
            if rssi is not None:
                status.rssi_dbm = round(rssi, 1)
        if status.lqi is None:
            lqi = _first_numeric(node_info, "lqi")
            if lqi is not None:
                status.lqi = round(lqi, 1)
        pdr = _first_numeric(node_info, "pdr")
        if pdr is not None:
            status.pdr_pct = round(pdr, 1)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """Parse JSON object even if the bridge wrapped it with leading/trailing noise."""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


class TibberPulseLocalClient:
    """HTTP polling client for a local Tibber Pulse Bridge."""

    def __init__(
        self,
        *,
        host: str,
        session: PulseHttpSession,
        api_token: str = "",
        password: str = "",
        node_id: int = DEFAULT_PULSE_NODE_ID,
        timeout_s: float = PULSE_HTTP_TIMEOUT_SECONDS,
        max_retries: int = PULSE_MAX_READ_RETRIES,
        retry_delay_s: float = 0.4,
    ) -> None:
        """Initialize the local Tibber Pulse Bridge client."""
        self._host = normalize_pulse_host(host)
        self._session = session
        self._api_token = api_token.strip()
        self._password = password.strip()
        self._node_id = max(1, int(node_id))
        self._timeout_s = float(timeout_s)
        self._max_retries = max(1, int(max_retries))
        self._retry_delay_s = max(0.0, float(retry_delay_s))

        self._headers = self._build_auth_headers()
        self._fw_detected = False
        self._use_new_endpoints = False
        self._bridge_fw_version: str | None = None

        self._cached_metrics: dict[str, Any] = {}
        self._last_metrics_fetch: float = 0.0
        self._cached_node_info: dict[str, Any] = {}
        self._last_nodes_fetch: float = 0.0

        self._live_lock = asyncio.Lock()
        self._last_live_status: PulseLocalStatus | None = None
        self._last_live_monotonic: float = 0.0
        self._metrics = ChannelMetricsTracker()

    def get_metrics(self) -> ChannelMetricsSnapshot:
        """Return an immutable snapshot of Tibber Pulse Local HTTP request metrics."""
        return self._metrics.snapshot()

    @property
    def host(self) -> str:
        """Return normalized bridge host."""
        return self._host

    @property
    def node_id(self) -> int:
        """Return configured Pulse node ID."""
        return self._node_id

    @property
    def configured(self) -> bool:
        """Return True when host and either API token or admin password are set."""
        return bool(self._host and (self._api_token or self._password))

    def _build_auth_headers(self) -> dict[str, str]:
        if self._api_token:
            return {"Authorization": f"Bearer {self._api_token}"}
        if self._password:
            encoded = base64.b64encode(f"admin:{self._password}".encode()).decode("ascii")
            return {"Authorization": f"Basic {encoded}"}
        return {}

    @property
    def data_url(self) -> str:
        """Return the active meter data endpoint URL for the detected firmware."""
        endpoint = "node_data.json" if self._use_new_endpoints else "data.json"
        return f"http://{self._host}/{endpoint}?node_id={self._node_id}"

    @property
    def metrics_url(self) -> str:
        """Return the active node metrics endpoint URL for the detected firmware."""
        endpoint = "node_metrics.json" if self._use_new_endpoints else "metrics.json"
        return f"http://{self._host}/{endpoint}?node_id={self._node_id}"

    @property
    def nodes_url(self) -> str:
        """Return the bridge nodes metadata endpoint URL."""
        return f"http://{self._host}/nodes.json"

    @property
    def test_url(self) -> str:
        """Return the firmware version probe endpoint URL."""
        return f"http://{self._host}/test.json"

    async def _detect_firmware_if_needed(self) -> None:
        """Probe ``/test.json`` once to select classic vs FW ≥ 1794 endpoint URLs."""
        if self._fw_detected:
            return
        endpoint = "/test.json"
        started = time.monotonic()
        self._metrics.record_tx(method=endpoint)
        try:
            async with self._session.get(
                self.test_url,
                headers=self._headers,
                ssl=False,
                timeout=_make_timeout(self._timeout_s),
            ) as response:
                if response.status in (401, 403):
                    self._metrics.record_error(method=endpoint)
                    raise PulseLocalAuthError(
                        f"Tibber Pulse Bridge rejected credentials (HTTP {response.status})"
                    )
                if response.status < 400:
                    text = await response.text(errors="ignore")
                    self._metrics.record_rx(
                        method=endpoint,
                        nbytes=len(text.encode("utf-8", errors="ignore")),
                        latency_ms=(time.monotonic() - started) * 1000.0,
                    )
                    test_obj = _extract_json_object(text)
                    if test_obj and isinstance(test_obj.get("esp32_fw_v"), str):
                        fw_str = test_obj["esp32_fw_v"].strip()
                        self._bridge_fw_version = fw_str
                        try:
                            fw_num = int(fw_str.split("-", 1)[0])
                            self._use_new_endpoints = fw_num >= _FW_NEW_ENDPOINTS_MIN
                        except ValueError:
                            self._use_new_endpoints = False
                else:
                    self._metrics.record_error(method=endpoint)
                self._fw_detected = True
        except PulseLocalAuthError:
            raise
        except Exception as err:
            self._metrics.record_error(method=endpoint)
            # Transient probe failure -> use classic URLs for now and retry probe next poll
            _LOGGER.debug("Tibber Pulse firmware probe skipped (%s); trying classic endpoints", err)

    async def _fetch_meter_payload(
        self,
        *,
        max_retries: int | None = None,
        timeout_s: float | None = None,
        retry_delay_s: float | None = None,
    ) -> tuple[list[ObisEntry], str, bytes | None]:
        """Fetch and decode the live meter frame with retries on transient SML buffer errors."""
        last_parse_error: Exception | None = None
        tried_endpoint_fallback = False
        retries = self._max_retries if max_retries is None else max(1, int(max_retries))
        req_timeout = self._timeout_s if timeout_s is None else float(timeout_s)
        delay_s = self._retry_delay_s if retry_delay_s is None else max(0.0, float(retry_delay_s))

        for attempt in range(retries):
            endpoint = "/node_data.json" if self._use_new_endpoints else "/data.json"
            if attempt > 0:
                self._metrics.record_retry(method=endpoint)
            started = time.monotonic()
            self._metrics.record_tx(method=endpoint)
            try:
                async with self._session.get(
                    self.data_url,
                    headers=self._headers,
                    ssl=False,
                    timeout=_make_timeout(req_timeout),
                ) as response:
                    if response.status in (401, 403):
                        self._metrics.record_error(method=endpoint)
                        raise PulseLocalAuthError(
                            f"Tibber Pulse Bridge rejected credentials (HTTP {response.status})"
                        )
                    if response.status == 404 and not tried_endpoint_fallback:
                        self._metrics.record_error(method=endpoint)
                        tried_endpoint_fallback = True
                        self._use_new_endpoints = not self._use_new_endpoints
                        fb_endpoint = (
                            "/node_data.json" if self._use_new_endpoints else "/data.json"
                        )
                        fb_started = time.monotonic()
                        self._metrics.record_tx(method=fb_endpoint)
                        async with self._session.get(
                            self.data_url,
                            headers=self._headers,
                            ssl=False,
                            timeout=_make_timeout(req_timeout),
                        ) as fallback_resp:
                            if fallback_resp.status in (401, 403):
                                self._metrics.record_error(method=fb_endpoint)
                                raise PulseLocalAuthError(
                                    f"Tibber Pulse Bridge rejected credentials (HTTP {fallback_resp.status})"
                                )
                            if fallback_resp.status == 404:
                                self._metrics.record_error(method=fb_endpoint)
                                self._use_new_endpoints = not self._use_new_endpoints
                                raise PulseLocalConnectionError(
                                    f"Tibber Pulse Bridge returned HTTP 404 for {self.data_url} "
                                    f"(check node_id={self._node_id})"
                                )
                            if fallback_resp.status >= 400:
                                self._metrics.record_error(method=fb_endpoint)
                                raise PulseLocalConnectionError(
                                    f"Tibber Pulse Bridge returned HTTP {fallback_resp.status}"
                                )
                            raw_bytes = await fallback_resp.read()
                            self._metrics.record_rx(
                                method=fb_endpoint,
                                nbytes=len(raw_bytes),
                                latency_ms=(time.monotonic() - fb_started) * 1000.0,
                            )
                            endpoint = fb_endpoint
                    elif response.status == 404:
                        self._metrics.record_error(method=endpoint)
                        raise PulseLocalConnectionError(
                            f"Tibber Pulse Bridge returned HTTP 404 for {self.data_url} "
                            f"(check node_id={self._node_id})"
                        )
                    elif response.status >= 400:
                        self._metrics.record_error(method=endpoint)
                        raise PulseLocalConnectionError(
                            f"Tibber Pulse Bridge returned HTTP {response.status}"
                        )
                    else:
                        raw_bytes = await response.read()
                        self._metrics.record_rx(
                            method=endpoint,
                            nbytes=len(raw_bytes),
                            latency_ms=(time.monotonic() - started) * 1000.0,
                        )
            except (PulseLocalAuthError, PulseLocalConnectionError):
                raise
            except TimeoutError as err:
                self._metrics.record_timeout(method=endpoint)
                raise PulseLocalConnectionError(
                    f"Could not reach Tibber Pulse Bridge at {self._host}: {err}"
                ) from err
            except Exception as err:
                self._metrics.record_error(method=endpoint)
                raise PulseLocalConnectionError(
                    f"Could not reach Tibber Pulse Bridge at {self._host}: {err}"
                ) from err

            try:
                return decode_pulse_payload(raw_bytes)
            except PulseLocalParseError as err:
                last_parse_error = err
                if attempt + 1 < retries:
                    _LOGGER.debug(
                        "Tibber Pulse decode retry %d/%d after %s",
                        attempt + 1,
                        retries,
                        err,
                    )
                    if delay_s > 0:
                        await asyncio.sleep(delay_s)

        self._metrics.record_error(method=endpoint)
        raise PulseLocalParseError(
            f"Failed to decode Tibber Pulse data after {retries} attempts: "
            f"{last_parse_error}"
        )

    async def _refresh_optional_metadata(self, *, force: bool = False) -> None:
        """Gently refresh bridge metrics (every 15 min) and nodes metadata (every 2 min)."""
        now_mono = time.monotonic()

        if force or self._last_nodes_fetch == 0.0 or (
            now_mono - self._last_nodes_fetch >= PULSE_NODES_INTERVAL_SECONDS
        ):
            self._last_nodes_fetch = now_mono
            started = time.monotonic()
            self._metrics.record_tx(method="/nodes.json")
            try:
                async with self._session.get(
                    self.nodes_url,
                    headers=self._headers,
                    ssl=False,
                    timeout=_make_timeout(self._timeout_s),
                ) as response:
                    if response.status == 200:
                        nodes = await response.json(content_type=None)
                        self._metrics.record_rx(
                            method="/nodes.json",
                            nbytes=len(json.dumps(nodes).encode("utf-8")),
                            latency_ms=(time.monotonic() - started) * 1000.0,
                        )
                        if isinstance(nodes, list):
                            matched = self._select_node_entry(nodes)
                            if matched is not None:
                                self._cached_node_info = matched
                    else:
                        self._metrics.record_error(method="/nodes.json")
            except Exception as err:
                self._metrics.record_error(method="/nodes.json")
                _LOGGER.debug("Optional Tibber Pulse /nodes.json fetch failed: %s", err)

        if force or self._last_metrics_fetch == 0.0 or (
            now_mono - self._last_metrics_fetch >= PULSE_METRICS_INTERVAL_SECONDS
        ):
            self._last_metrics_fetch = now_mono
            metrics_ep = "/node_metrics.json" if self._use_new_endpoints else "/metrics.json"
            started = time.monotonic()
            self._metrics.record_tx(method=metrics_ep)
            try:
                async with self._session.get(
                    self.metrics_url,
                    headers=self._headers,
                    ssl=False,
                    timeout=_make_timeout(self._timeout_s),
                ) as response:
                    if response.status == 200:
                        metrics = await response.json(content_type=None)
                        self._metrics.record_rx(
                            method=metrics_ep,
                            nbytes=len(json.dumps(metrics).encode("utf-8")),
                            latency_ms=(time.monotonic() - started) * 1000.0,
                        )
                        if isinstance(metrics, dict):
                            self._cached_metrics = metrics
                    else:
                        self._metrics.record_error(method=metrics_ep)
            except Exception as err:
                self._metrics.record_error(method=metrics_ep)
                _LOGGER.debug("Optional Tibber Pulse metrics fetch failed: %s", err)

    def _select_node_entry(self, nodes: list[Any]) -> dict[str, Any] | None:
        for item in nodes:
            if isinstance(item, dict) and item.get("node_id") == self._node_id:
                return item
        idx = self._node_id - 1
        if 0 <= idx < len(nodes) and isinstance(nodes[idx], dict):
            return nodes[idx]
        return None

    async def async_test_connection(self) -> PulseLocalStatus:
        """Validate host, credentials, and live meter decoding (raises on failure)."""
        if not self._host:
            raise PulseLocalConnectionError("No Tibber Pulse Bridge host configured")
        if not (self._api_token or self._password):
            raise PulseLocalAuthError("Provide either a Bridge API token or admin password")

        self._fw_detected = False
        await self._detect_firmware_if_needed()
        entries, protocol, server_id = await self._fetch_meter_payload()
        await self._refresh_optional_metadata(force=True)

        status = build_pulse_status_from_obis(
            entries,
            protocol=protocol,
            server_id=server_id,
            bridge_fw_version=self._bridge_fw_version,
        )
        apply_bridge_metrics(
            status,
            metrics=self._cached_metrics,
            node_info=self._cached_node_info,
        )
        self._last_live_status = status
        self._last_live_monotonic = time.monotonic()
        return status

    async def async_get_live_reading(
        self,
        *,
        max_age_s: float = 1.5,
        stale_fallback_s: float = 15.0,
    ) -> PulseLocalStatus:
        """Return a fresh low-latency meter reading for closed-loop UDP emulation.

        Uses single-flight locking and a short cache window (default 1.5s) to
        deliver ~1-2s real-time power readings to batteries such as the Marstek
        Venus E 3.0 without overwhelming the ESP32 Tibber Pulse Bridge.
        """
        if not self.configured:
            return PulseLocalStatus(configured=False, available=False)

        async with self._live_lock:
            now_mono = time.monotonic()
            if (
                self._last_live_status is not None
                and self._last_live_status.available
                and (now_mono - self._last_live_monotonic) < max_age_s
            ):
                self._metrics.record_skipped(method="live_cache")
                return self._last_live_status

            try:
                await self._detect_firmware_if_needed()
                entries, protocol, server_id = await self._fetch_meter_payload(
                    max_retries=2,
                    timeout_s=min(self._timeout_s, 3.0),
                    retry_delay_s=min(self._retry_delay_s, 0.2),
                )
                status = build_pulse_status_from_obis(
                    entries,
                    protocol=protocol,
                    server_id=server_id,
                    bridge_fw_version=self._bridge_fw_version,
                )
                apply_bridge_metrics(
                    status,
                    metrics=self._cached_metrics,
                    node_info=self._cached_node_info,
                )
                self._last_live_status = status
                self._last_live_monotonic = time.monotonic()
                return status
            except (PulseLocalError, Exception) as err:
                if (
                    self._last_live_status is not None
                    and self._last_live_status.available
                    and (time.monotonic() - self._last_live_monotonic) < stale_fallback_s
                ):
                    self._metrics.record_skipped(method="stale_fallback")
                    _LOGGER.debug(
                        "Tibber Pulse fast poll glitch (%s); serving recent cached reading",
                        err,
                    )
                    return self._last_live_status
                return PulseLocalStatus(
                    configured=True,
                    available=False,
                    bridge_fw_version=self._bridge_fw_version,
                    last_error=str(err),
                )

    async def async_get_status(self) -> PulseLocalStatus:
        """Poll the local Tibber Pulse Bridge; never raises on transient offline errors."""
        if not self.configured:
            return PulseLocalStatus(configured=False, available=False)

        try:
            async with self._live_lock:
                await self._detect_firmware_if_needed()
                entries, protocol, server_id = await self._fetch_meter_payload()
                await self._refresh_optional_metadata(force=False)
                status = build_pulse_status_from_obis(
                    entries,
                    protocol=protocol,
                    server_id=server_id,
                    bridge_fw_version=self._bridge_fw_version,
                )
                apply_bridge_metrics(
                    status,
                    metrics=self._cached_metrics,
                    node_info=self._cached_node_info,
                )
                self._last_live_status = status
                self._last_live_monotonic = time.monotonic()
                return status
        except PulseLocalError as err:
            _LOGGER.warning("Tibber Pulse Local poll failed (%s): %s", self._host, err)
            return PulseLocalStatus(
                configured=True,
                available=False,
                bridge_fw_version=self._bridge_fw_version,
                last_error=str(err),
            )
        except Exception as err:
            _LOGGER.warning("Unexpected Tibber Pulse Local error (%s): %s", self._host, err)
            return PulseLocalStatus(
                configured=True,
                available=False,
                bridge_fw_version=self._bridge_fw_version,
                last_error=str(err),
            )
