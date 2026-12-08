"""Home Assistant diagnostics download support with automatic secret redaction."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .const import (
    CONF_PULSE_API_TOKEN,
    CONF_PULSE_PASSWORD,
    CONF_TIBBER_TOKEN,
    DOMAIN,
    VERSION,
)

if TYPE_CHECKING:  # pragma: no cover
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .coordinator import CoordinatorData, MarstekTibberCoordinator

TO_REDACT: frozenset[str] = frozenset(
    {
        CONF_TIBBER_TOKEN,
        CONF_PULSE_API_TOKEN,
        CONF_PULSE_PASSWORD,
        "access_token",
        "password",
        "token",
        "authorization",
        "Authorization",
    }
)

_REDACTED = "**REDACTED**"


def redact_sensitive(obj: Any) -> Any:
    """Recursively redact sensitive keys and serialize datetimes safely for JSON export."""
    if isinstance(obj, dict):
        return {
            str(k): (_REDACTED if str(k) in TO_REDACT else redact_sensitive(v))
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [redact_sensitive(item) for item in obj]
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj


def build_diagnostics_payload(
    *,
    entry_id: str,
    entry_title: str,
    entry_data: dict[str, Any],
    entry_options: dict[str, Any],
    data: CoordinatorData | None,
) -> dict[str, Any]:
    """Build a complete, privacy-safe diagnostics JSON payload for debugging."""
    payload: dict[str, Any] = {
        "integration_version": VERSION,
        "entry": {
            "entry_id": entry_id,
            "title": entry_title,
            "data": redact_sensitive(dict(entry_data)),
            "options": redact_sensitive(dict(entry_options)),
        },
    }

    if data is None:
        payload["status"] = "coordinator_not_initialized"
        return payload

    plan = data.plan
    b = data.battery_status
    p = data.pulse_status
    s = data.shelly_emulator_status

    payload["runtime_config"] = redact_sensitive(asdict(data.config))
    payload["plan"] = {
        "generated_at": plan.generated_at.isoformat(),
        "current_action": plan.current_action.value,
        "current_reason": plan.current_reason,
        "current_price_eur_kwh": plan.current_price_eur_kwh,
        "break_even_discharge_price_eur_kwh": plan.break_even_discharge_price_eur_kwh,
        "cheapest_price_eur_kwh": plan.cheapest_price_eur_kwh,
        "most_expensive_price_eur_kwh": plan.most_expensive_price_eur_kwh,
        "daily_spread_eur_kwh": plan.daily_spread_eur_kwh,
        "recommended_charge_power_w": plan.recommended_charge_power_w,
        "expected_profit_eur": plan.expected_profit_eur,
        "planned_charge_cycles_today": plan.planned_charge_cycles_today,
        "fallback_active": plan.fallback_active,
        "calibration_active": plan.calibration_active,
        "next_charge_start": (
            plan.next_charge_start.isoformat() if plan.next_charge_start else None
        ),
        "next_discharge_start": (
            plan.next_discharge_start.isoformat() if plan.next_discharge_start else None
        ),
        "price_resolution": data.price_resolution,
        "price_slots_count": len(data.prices),
        "windows": [w.to_dict() for w in plan.windows],
        "slots_preview": [slot.to_chart_dict() for slot in plan.slots[:96]],
    }
    payload["battery"] = {
        "available": b.available,
        "soc": b.soc,
        "capacity_wh": b.capacity_wh,
        "power_w": b.power_w,
        "ongrid_power_w": b.ongrid_power_w,
        "pv_power_w": b.pv_power_w,
        "operating_mode": b.operating_mode,
        "ct_connected": b.ct_connected,
        "consecutive_failures": data.marstek_consecutive_failures,
        "last_error": b.last_error,
        "raw": redact_sensitive(b.raw),
    }
    payload["pulse_local"] = {
        "configured": p.configured,
        "available": p.available,
        "protocol": p.protocol,
        "bridge_fw_version": p.bridge_fw_version,
        "total_power_w": p.total_power_w,
        "power_phases_w": [p.power_l1_w, p.power_l2_w, p.power_l3_w],
        "rssi_dbm": p.rssi_dbm,
        "lqi": p.lqi,
        "pdr_pct": p.pdr_pct,
        "battery_pct": p.battery_pct,
        "obis_count": len(p.obis_values),
        "last_error": p.last_error,
    }
    payload["shelly_emulator"] = {
        "enabled": s.enabled,
        "running": s.running,
        "source": s.source,
        "device_id": s.device_id,
        "bound_ports": list(s.bound_ports),
        "power_offset_w": s.power_offset_w,
        "requests_served": s.requests_served,
        "last_client_ip": s.last_client_ip,
        "last_request_at": s.last_request_at.isoformat() if s.last_request_at else None,
        "last_sent_total_power_w": s.last_sent_total_power_w,
        "mdns_registered": s.mdns_registered,
        "last_error": s.last_error,
    }
    payload["communication_metrics"] = {
        "marstek_udp": data.marstek_udp_metrics.to_dict(),
        "shelly_udp": data.shelly_udp_metrics.to_dict(),
        "pulse_local_http": data.pulse_http_metrics.to_dict(),
        "tibber_cloud_api": data.tibber_api_metrics.to_dict(),
    }
    payload["state"] = {
        "grid_power_w": data.grid_power_w,
        "grid_power_source": data.grid_power_source,
        "manual_override": data.manual_override.to_dict(),
        "lfp_calibration": {
            "due": data.calibration_due,
            "days_since_last": data.calibration_state.days_since_last(plan.generated_at),
            **data.calibration_state.to_dict(),
        },
        "active_roi": data.active_roi,
        "live_savings": data.live_savings.to_dict(),
        "sim_savings": data.sim_savings.to_dict(),
        "load_profile_coverage_pct": data.load_profile.coverage_pct,
        "last_command": (
            {
                "action": data.last_command.action.value,
                "mode": data.last_command.mode,
                "power_w": data.last_command.power_w,
                "cd_time_s": data.last_command.cd_time_s,
                "dry_run": data.last_command.dry_run,
                "sent": data.last_command.sent,
            }
            if data.last_command
            else None
        ),
        "last_error": data.last_error,
        "switch_history": [ev.to_dict() for ev in data.switch_history[:30]],
    }
    return payload


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry (invoked by HA's 'Download diagnostics' button)."""
    coordinator: MarstekTibberCoordinator | None = hass.data.get(DOMAIN, {}).get(
        entry.entry_id
    )
    payload = build_diagnostics_payload(
        entry_id=entry.entry_id,
        entry_title=entry.title,
        entry_data=dict(entry.data),
        entry_options=dict(entry.options),
        data=coordinator.data if coordinator is not None else None,
    )
    try:
        from homeassistant.components.diagnostics import async_redact_data

        return async_redact_data(payload, TO_REDACT)
    except ModuleNotFoundError:  # pragma: no cover
        return redact_sensitive(payload)
