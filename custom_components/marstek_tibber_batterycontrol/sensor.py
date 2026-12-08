"""Sensor entities for pricing, future schedule, switching log, live savings & simulation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import CoordinatorData, MarstekTibberCoordinator
from .core.models import ControlAction, SavingsState
from .entity import DeviceRole, MarstekTibberEntity

PRICE_UNIT = "EUR/kWh"
CURRENCY_EUR = "EUR"


@dataclass(frozen=True, kw_only=True)
class MarstekTibberSensorDescription(SensorEntityDescription):
    """Describes a sensor backed by MarstekTibberCoordinator."""

    value_fn: Callable[[CoordinatorData], Any]
    attrs_fn: Callable[[CoordinatorData], dict[str, Any]] | None = None
    device_role: DeviceRole = DeviceRole.CONTROLLER


def _active_savings(data: CoordinatorData) -> SavingsState:
    return data.sim_savings if data.config.simulation_mode else data.live_savings


def _planned_action_attrs(data: CoordinatorData) -> dict[str, Any]:
    plan = data.plan
    active_savings = _active_savings(data)
    attrs: dict[str, Any] = {
        "reason": plan.current_reason,
        "operation_mode": "simulation" if data.config.simulation_mode else "live",
        "simulation_mode": data.config.simulation_mode,
        "controller_enabled": data.config.controller_enabled,
        "manual_override": data.manual_override.mode.value,
        "manual_override_expires_at": (
            data.manual_override.expires_at.isoformat()
            if data.manual_override.expires_at
            else None
        ),
        "adaptive_load_profile_enabled": data.config.adaptive_load_profile,
        "adaptive_load_profile_coverage_pct": data.load_profile.coverage_pct,
        "dynamic_charge_pacing": data.config.dynamic_charge_pacing,
        "recommended_charge_power_w": plan.recommended_charge_power_w,
        "lfp_calibration_due": data.calibration_due,
        "lfp_calibration_interval_days": data.config.calibration_interval_days,
        "last_lfp_calibration_at": (
            data.calibration_state.last_calibrated_at.isoformat()
            if data.calibration_state.last_calibrated_at
            else None
        ),
        "days_since_lfp_calibration": data.calibration_state.days_since_last(
            plan.generated_at
        ),
        "tibber_fallback_mode": data.config.tibber_fallback_mode.value,
        "tibber_fallback_active": plan.fallback_active,
        "price_resolution": data.price_resolution,
        "capacity_kwh": data.config.capacity_kwh,
        "daily_consumption_kwh": data.config.daily_consumption_kwh,
        "max_charge_cycles_per_day": data.config.max_charge_cycles_per_day,
        "charge_cycles_used_today": active_savings.daily_charge_cycles,
        "planned_charge_cycles_today": plan.planned_charge_cycles_today,
        "expected_profit_eur": plan.expected_profit_eur,
        "next_charge_start": (
            plan.next_charge_start.isoformat() if plan.next_charge_start else None
        ),
        "next_discharge_start": (
            plan.next_discharge_start.isoformat() if plan.next_discharge_start else None
        ),
        "grid_power_w": round(data.grid_power_w, 1) if data.grid_power_w is not None else None,
        "grid_power_source": data.grid_power_source,
        "planned_windows": [w.to_dict() for w in plan.windows],
        "schedule": [slot.to_chart_dict() for slot in plan.slots],
    }
    if data.last_command is not None:
        attrs["would_send_command"] = data.last_command.payload
        attrs["command_sent"] = data.last_command.sent
        attrs["command_mode"] = data.last_command.mode
        attrs["command_power_w"] = data.last_command.power_w
    if data.last_error:
        attrs["last_error"] = data.last_error
    return attrs


def _current_price_attrs(data: CoordinatorData) -> dict[str, Any]:
    now_date = data.plan.generated_at.date()
    today = [s.to_chart_dict() for s in data.prices if s.starts_at.date() == now_date]
    tomorrow = [s.to_chart_dict() for s in data.prices if s.starts_at.date() > now_date]
    return {
        "resolution": data.price_resolution,
        "cheapest_today": (
            round(data.plan.cheapest_price_eur_kwh, 5)
            if data.plan.cheapest_price_eur_kwh is not None
            else None
        ),
        "most_expensive_today": (
            round(data.plan.most_expensive_price_eur_kwh, 5)
            if data.plan.most_expensive_price_eur_kwh is not None
            else None
        ),
        "today_prices": today,
        "tomorrow_prices": tomorrow,
    }


def _savings_attrs(
    s: SavingsState, grid_power_w: float | None, grid_power_source: str = "none"
) -> dict[str, Any]:
    return {
        "monthly_savings_eur": round(s.monthly_savings_eur, 4),
        "yearly_savings_eur": round(s.yearly_savings_eur, 4),
        "daily_cost_without_battery_eur": round(s.daily_cost_without_battery_eur, 4),
        "daily_cost_with_battery_eur": round(s.daily_cost_with_battery_eur, 4),
        "daily_house_load_kwh": round(s.daily_house_load_kwh, 3),
        "total_house_load_kwh": round(s.total_house_load_kwh, 3),
        "daily_charged_kwh": round(s.daily_charged_kwh, 3),
        "daily_discharged_kwh": round(s.daily_discharged_kwh, 3),
        "avg_stored_price_eur_kwh": round(s.avg_stored_price_eur_kwh, 5),
        "grid_power_w": round(grid_power_w, 1) if grid_power_w is not None else None,
        "grid_power_source": grid_power_source,
        "shelly_grid_power_w": (
            round(grid_power_w, 1) if grid_power_w is not None else None
        ),
        "last_reset_date": s.last_reset_date,
        "last_reset_month": s.last_reset_month,
        "last_reset_year": s.last_reset_year,
    }


def _effective_price_attrs(data: CoordinatorData) -> dict[str, Any]:
    s = _active_savings(data)
    p_without = s.effective_price_without_battery_eur_kwh
    p_with = s.effective_price_with_battery_eur_kwh
    saving_per_kwh = (
        round(p_without - p_with, 5)
        if p_without is not None and p_with is not None
        else None
    )
    return {
        "mode": "simulation" if data.config.simulation_mode else "live",
        "saving_per_kwh_eur": saving_per_kwh,
        "daily_price_with_battery_eur_kwh": (
            round(s.daily_price_with_battery_eur_kwh, 5)
            if s.daily_price_with_battery_eur_kwh is not None
            else None
        ),
        "daily_price_without_battery_eur_kwh": (
            round(s.daily_price_without_battery_eur_kwh, 5)
            if s.daily_price_without_battery_eur_kwh is not None
            else None
        ),
        "total_house_load_kwh": round(s.total_house_load_kwh, 3),
        "total_cost_without_battery_eur": round(s.total_cost_without_battery_eur, 2),
        "total_cost_with_battery_eur": round(
            s.total_cost_without_battery_eur - s.total_savings_eur, 2
        ),
    }


def _roi_attrs(data: CoordinatorData) -> dict[str, Any]:
    roi = data.active_roi
    return {
        "mode": "simulation" if data.config.simulation_mode else "live",
        "purchase_price_eur": roi.get("purchase_price_eur", 0.0),
        "elapsed_days": roi.get("elapsed_days", 0.0),
        "annualized_savings_eur": roi.get("annualized_savings_eur"),
        "remaining_payback_years": roi.get("remaining_payback_years"),
        "roi_progress_pct": roi.get("roi_progress_pct"),
        "remaining_eur": roi.get("remaining_eur"),
    }


def _learned_load_attrs(data: CoordinatorData) -> dict[str, Any]:
    lp = data.load_profile
    base_kwh = data.config.daily_consumption_kwh
    return {
        "enabled": data.config.adaptive_load_profile,
        "has_learned_data": lp.has_learned_data,
        "coverage_pct": lp.coverage_pct,
        "configured_daily_consumption_kwh": base_kwh,
        "weekday_estimated_kwh": lp.estimated_daily_kwh(
            is_weekend=False, daily_consumption_kwh=base_kwh
        ),
        "weekend_estimated_kwh": lp.estimated_daily_kwh(
            is_weekend=True, daily_consumption_kwh=base_kwh
        ),
        "weekday_profile_w": [
            round(
                lp.predict_hour_w(hour=h, is_weekend=False, daily_consumption_kwh=base_kwh),
                1,
            )
            for h in range(24)
        ],
        "weekend_profile_w": [
            round(
                lp.predict_hour_w(hour=h, is_weekend=True, daily_consumption_kwh=base_kwh),
                1,
            )
            for h in range(24)
        ],
    }


def _switch_history_attrs(data: CoordinatorData) -> dict[str, Any]:
    latest = data.switch_history[0].to_dict() if data.switch_history else None
    return {
        "last_event": latest,
        "event_count": len(data.switch_history),
        "history": [ev.to_dict() for ev in data.switch_history[:30]],
    }


def _marstek_status_attrs(data: CoordinatorData) -> dict[str, Any]:
    b = data.battery_status
    return {
        "available": b.available,
        "operating_mode": b.operating_mode,
        "ct_connected": b.ct_connected,
        "ongrid_power_w": b.ongrid_power_w,
        "pv_power_w": b.pv_power_w,
        "capacity_wh": b.capacity_wh,
        "last_error": b.last_error,
    }


def _pulse_status_attrs(data: CoordinatorData) -> dict[str, Any]:
    p = data.pulse_status
    attrs: dict[str, Any] = {
        "available": p.available,
        "protocol": p.protocol,
        "meter_serial": p.meter_serial,
        "bridge_fw_version": p.bridge_fw_version,
        "node_eui": p.node_eui,
        "power_l1_w": p.power_l1_w,
        "power_l2_w": p.power_l2_w,
        "power_l3_w": p.power_l3_w,
        "voltage_l1_v": p.voltage_l1_v,
        "voltage_l2_v": p.voltage_l2_v,
        "voltage_l3_v": p.voltage_l3_v,
        "current_l1_a": p.current_l1_a,
        "current_l2_a": p.current_l2_a,
        "current_l3_a": p.current_l3_a,
        "frequency_hz": p.frequency_hz,
        "total_import_kwh": p.total_import_kwh,
        "total_export_kwh": p.total_export_kwh,
        "obis_count": len(p.obis_values),
        "last_error": p.last_error,
    }
    return attrs


def _marstek_udp_metrics_attrs(data: CoordinatorData) -> dict[str, Any]:
    m = data.marstek_udp_metrics
    writes_sent = m.methods.get("ES.SetMode", {}).get("tx", 0)
    return {
        "rate_per_min": round(m.total_per_min, 1),
        "tx_per_min": m.tx_per_min,
        "rx_per_min": m.rx_per_min,
        "success_rate_pct": m.success_rate_pct,
        "avg_latency_ms": m.avg_latency_ms,
        "last_latency_ms": m.last_latency_ms,
        "timeouts": m.timeouts,
        "retries": m.retries,
        "errors": m.errors,
        "writes_sent": writes_sent,
        "writes_skipped": m.skipped,
        "consecutive_failures": data.marstek_consecutive_failures,
        "tx_packets": m.tx_count,
        "rx_packets": m.rx_count,
        "tx_bytes": m.tx_bytes,
        "rx_bytes": m.rx_bytes,
        "last_activity_at": (
            m.last_activity_at.isoformat() if m.last_activity_at else None
        ),
        "methods": {k: dict(v) for k, v in m.methods.items()},
    }


def _shelly_udp_metrics_attrs(data: CoordinatorData) -> dict[str, Any]:
    m = data.shelly_udp_metrics
    s = data.shelly_emulator_status
    return {
        "enabled": s.enabled,
        "running": s.running,
        "rate_per_min": round(m.total_per_min, 1),
        "rx_per_min": m.rx_per_min,
        "tx_per_min": m.tx_per_min,
        "coalesced_packets": m.skipped,
        "ignored_packets": m.ignored,
        "errors": m.errors,
        "rx_packets": m.rx_count,
        "tx_packets": m.tx_count,
        "rx_bytes": m.rx_bytes,
        "tx_bytes": m.tx_bytes,
        "bound_ports": list(s.bound_ports),
        "last_client_ip": s.last_client_ip,
        "last_activity_at": (
            m.last_activity_at.isoformat() if m.last_activity_at else None
        ),
        "methods": {k: dict(v) for k, v in m.methods.items()},
    }


def _pulse_http_metrics_attrs(data: CoordinatorData) -> dict[str, Any]:
    m = data.pulse_http_metrics
    return {
        "configured": data.pulse_status.configured,
        "req_per_min": round(m.tx_per_min, 1),
        "success_rate_pct": m.success_rate_pct,
        "avg_latency_ms": m.avg_latency_ms,
        "last_latency_ms": m.last_latency_ms,
        "cache_hits": m.skipped,
        "decode_retries": m.retries,
        "timeouts": m.timeouts,
        "errors": m.errors,
        "tx_requests": m.tx_count,
        "ok_responses": m.rx_count,
        "rx_bytes": m.rx_bytes,
        "last_activity_at": (
            m.last_activity_at.isoformat() if m.last_activity_at else None
        ),
        "endpoints": {k: dict(v) for k, v in m.methods.items()},
    }


def _tibber_api_metrics_attrs(data: CoordinatorData) -> dict[str, Any]:
    m = data.tibber_api_metrics
    return {
        "req_per_min": round(m.tx_per_min, 1),
        "success_rate_pct": m.success_rate_pct,
        "avg_latency_ms": m.avg_latency_ms,
        "last_latency_ms": m.last_latency_ms,
        "cache_hits": m.skipped,
        "timeouts": m.timeouts,
        "errors": m.errors,
        "tx_requests": m.tx_count,
        "ok_responses": m.rx_count,
        "tx_bytes": m.tx_bytes,
        "rx_bytes": m.rx_bytes,
        "last_activity_at": (
            m.last_activity_at.isoformat() if m.last_activity_at else None
        ),
        "methods": {k: dict(v) for k, v in m.methods.items()},
    }


def _communication_traffic_attrs(data: CoordinatorData) -> dict[str, Any]:
    marstek = data.marstek_udp_metrics
    shelly = data.shelly_udp_metrics
    pulse = data.pulse_http_metrics
    tibber = data.tibber_api_metrics
    return {
        "udp_pkt_per_min": round(marstek.total_per_min + shelly.total_per_min, 1),
        "http_req_per_min": round(pulse.tx_per_min + tibber.tx_per_min, 1),
        "marstek_udp": _marstek_udp_metrics_attrs(data),
        "shelly_udp": _shelly_udp_metrics_attrs(data),
        "pulse_local_http": _pulse_http_metrics_attrs(data),
        "tibber_cloud_api": _tibber_api_metrics_attrs(data),
    }


SENSOR_DESCRIPTIONS: tuple[MarstekTibberSensorDescription, ...] = (
    # --- Planning, Future Windows & Switching Log ---
    MarstekTibberSensorDescription(
        key="planned_action",
        translation_key="planned_action",
        device_class=SensorDeviceClass.ENUM,
        options=[a.value for a in ControlAction],
        icon="mdi:battery-sync",
        value_fn=lambda d: d.plan.current_action.value,
        attrs_fn=_planned_action_attrs,
    ),
    MarstekTibberSensorDescription(
        key="next_charge_start",
        translation_key="next_charge_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:battery-clock-outline",
        value_fn=lambda d: d.plan.next_charge_start,
    ),
    MarstekTibberSensorDescription(
        key="next_discharge_start",
        translation_key="next_discharge_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:clock-start",
        value_fn=lambda d: d.plan.next_discharge_start,
    ),
    MarstekTibberSensorDescription(
        key="last_switch_time",
        translation_key="last_switch_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:history",
        value_fn=lambda d: d.switch_history[0].timestamp if d.switch_history else None,
        attrs_fn=_switch_history_attrs,
    ),
    MarstekTibberSensorDescription(
        key="learned_daily_consumption",
        translation_key="learned_daily_consumption",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        icon="mdi:home-analytics",
        value_fn=lambda d: d.load_profile.estimated_daily_kwh(
            is_weekend=d.plan.generated_at.weekday() >= 5,
            daily_consumption_kwh=d.config.daily_consumption_kwh,
        ),
        attrs_fn=_learned_load_attrs,
    ),
    # --- Pricing & Tariff Analytics ---
    MarstekTibberSensorDescription(
        key="current_price",
        translation_key="current_price",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PRICE_UNIT,
        suggested_display_precision=4,
        icon="mdi:currency-eur",
        value_fn=lambda d: (
            round(d.plan.current_price_eur_kwh, 5)
            if d.plan.current_price_eur_kwh is not None
            else None
        ),
        attrs_fn=_current_price_attrs,
    ),
    MarstekTibberSensorDescription(
        key="break_even_discharge_price",
        translation_key="break_even_discharge_price",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PRICE_UNIT,
        suggested_display_precision=4,
        icon="mdi:scale-balance",
        value_fn=lambda d: (
            round(d.plan.break_even_discharge_price_eur_kwh, 5)
            if d.plan.break_even_discharge_price_eur_kwh is not None
            else None
        ),
    ),
    MarstekTibberSensorDescription(
        key="daily_price_spread",
        translation_key="daily_price_spread",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PRICE_UNIT,
        suggested_display_precision=4,
        icon="mdi:arrow-expand-vertical",
        value_fn=lambda d: (
            round(d.plan.daily_spread_eur_kwh, 5)
            if d.plan.daily_spread_eur_kwh is not None
            else None
        ),
    ),
    MarstekTibberSensorDescription(
        key="effective_price_with_battery",
        translation_key="effective_price_with_battery",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PRICE_UNIT,
        suggested_display_precision=4,
        icon="mdi:currency-eur",
        value_fn=lambda d: (
            round(p, 5)
            if (p := _active_savings(d).effective_price_with_battery_eur_kwh) is not None
            else None
        ),
        attrs_fn=_effective_price_attrs,
    ),
    MarstekTibberSensorDescription(
        key="effective_price_without_battery",
        translation_key="effective_price_without_battery",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PRICE_UNIT,
        suggested_display_precision=4,
        icon="mdi:currency-eur-off",
        value_fn=lambda d: (
            round(p, 5)
            if (p := _active_savings(d).effective_price_without_battery_eur_kwh) is not None
            else None
        ),
    ),
    MarstekTibberSensorDescription(
        key="estimated_payback_years",
        translation_key="estimated_payback_years",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="yr",
        suggested_display_precision=1,
        icon="mdi:chart-timeline-variant",
        value_fn=lambda d: d.active_roi.get("payback_years"),
        attrs_fn=_roi_attrs,
    ),
    # --- Live Operation Telemetry & Real EUR Savings ---
    MarstekTibberSensorDescription(
        key="marstek_soc",
        translation_key="marstek_soc",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda d: (
            round(d.battery_status.soc, 1) if d.battery_status.soc is not None else None
        ),
        attrs_fn=_marstek_status_attrs,
    ),
    MarstekTibberSensorDescription(
        key="marstek_power",
        translation_key="marstek_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        icon="mdi:home-battery",
        value_fn=lambda d: (
            round(d.battery_status.power_w, 1)
            if d.battery_status.power_w is not None
            else None
        ),
    ),
    MarstekTibberSensorDescription(
        key="marstek_operating_mode",
        translation_key="marstek_operating_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:cog-outline",
        value_fn=lambda d: d.battery_status.operating_mode,
    ),
    MarstekTibberSensorDescription(
        key="live_stored_price",
        translation_key="live_stored_price",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PRICE_UNIT,
        suggested_display_precision=4,
        icon="mdi:tag-check-outline",
        value_fn=lambda d: round(d.live_savings.avg_stored_price_eur_kwh, 5),
    ),
    MarstekTibberSensorDescription(
        key="live_daily_savings",
        translation_key="live_daily_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY_EUR,
        suggested_display_precision=2,
        icon="mdi:piggy-bank",
        value_fn=lambda d: round(d.live_savings.daily_savings_eur, 4),
        attrs_fn=lambda d: _savings_attrs(
            d.live_savings, d.grid_power_w, d.grid_power_source
        ),
    ),
    MarstekTibberSensorDescription(
        key="live_monthly_savings",
        translation_key="live_monthly_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY_EUR,
        suggested_display_precision=2,
        icon="mdi:calendar-month",
        value_fn=lambda d: round(d.live_savings.monthly_savings_eur, 4),
    ),
    MarstekTibberSensorDescription(
        key="live_yearly_savings",
        translation_key="live_yearly_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY_EUR,
        suggested_display_precision=2,
        icon="mdi:calendar-range",
        value_fn=lambda d: round(d.live_savings.yearly_savings_eur, 4),
    ),
    MarstekTibberSensorDescription(
        key="live_total_savings",
        translation_key="live_total_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY_EUR,
        suggested_display_precision=2,
        icon="mdi:cash-check",
        value_fn=lambda d: round(d.live_savings.total_savings_eur, 4),
    ),
    MarstekTibberSensorDescription(
        key="live_charged_energy",
        translation_key="live_charged_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:battery-charging-100",
        value_fn=lambda d: round(d.live_savings.total_charged_kwh, 4),
    ),
    MarstekTibberSensorDescription(
        key="live_discharged_energy",
        translation_key="live_discharged_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:battery-arrow-down-outline",
        value_fn=lambda d: round(d.live_savings.total_discharged_kwh, 4),
    ),
    MarstekTibberSensorDescription(
        key="live_daily_charge_cycles",
        translation_key="live_daily_charge_cycles",
        state_class=SensorStateClass.TOTAL,
        icon="mdi:repeat",
        value_fn=lambda d: d.live_savings.daily_charge_cycles,
        attrs_fn=lambda d: {
            "max_charge_cycles_per_day": d.config.max_charge_cycles_per_day,
            "in_charge_cycle": d.live_savings.in_charge_cycle,
            "planned_charge_cycles_today": d.plan.planned_charge_cycles_today,
        },
    ),
    # --- Digital Twin Simulation (Dry-Run Sub-Device) ---
    MarstekTibberSensorDescription(
        key="simulated_soc",
        translation_key="simulated_soc",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        device_role=DeviceRole.SIMULATION,
        value_fn=lambda d: round(d.sim_savings.soc_pct, 2),
    ),
    MarstekTibberSensorDescription(
        key="simulated_power",
        translation_key="simulated_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        icon="mdi:flash",
        device_role=DeviceRole.SIMULATION,
        value_fn=lambda d: round(d.sim_savings.last_power_w, 1),
    ),
    MarstekTibberSensorDescription(
        key="simulated_stored_price",
        translation_key="simulated_stored_price",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PRICE_UNIT,
        suggested_display_precision=4,
        icon="mdi:tag-outline",
        device_role=DeviceRole.SIMULATION,
        value_fn=lambda d: round(d.sim_savings.avg_stored_price_eur_kwh, 5),
    ),
    MarstekTibberSensorDescription(
        key="simulated_daily_savings",
        translation_key="simulated_daily_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY_EUR,
        suggested_display_precision=2,
        icon="mdi:piggy-bank-outline",
        device_role=DeviceRole.SIMULATION,
        value_fn=lambda d: round(d.sim_savings.daily_savings_eur, 4),
        attrs_fn=lambda d: _savings_attrs(
            d.sim_savings, d.grid_power_w, d.grid_power_source
        ),
    ),
    MarstekTibberSensorDescription(
        key="simulated_total_savings",
        translation_key="simulated_total_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY_EUR,
        suggested_display_precision=2,
        icon="mdi:cash-multiple",
        device_role=DeviceRole.SIMULATION,
        value_fn=lambda d: round(d.sim_savings.total_savings_eur, 4),
    ),
    MarstekTibberSensorDescription(
        key="simulated_charged_energy",
        translation_key="simulated_charged_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:battery-charging",
        device_role=DeviceRole.SIMULATION,
        value_fn=lambda d: round(d.sim_savings.total_charged_kwh, 4),
    ),
    MarstekTibberSensorDescription(
        key="simulated_discharged_energy",
        translation_key="simulated_discharged_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:battery-arrow-down",
        device_role=DeviceRole.SIMULATION,
        value_fn=lambda d: round(d.sim_savings.total_discharged_kwh, 4),
    ),
    MarstekTibberSensorDescription(
        key="simulated_daily_charge_cycles",
        translation_key="simulated_daily_charge_cycles",
        state_class=SensorStateClass.TOTAL,
        icon="mdi:repeat-variant",
        device_role=DeviceRole.SIMULATION,
        value_fn=lambda d: d.sim_savings.daily_charge_cycles,
        attrs_fn=lambda d: {
            "max_charge_cycles_per_day": d.config.max_charge_cycles_per_day,
            "in_charge_cycle": d.sim_savings.in_charge_cycle,
            "planned_charge_cycles_today": d.plan.planned_charge_cycles_today,
        },
    ),
    # --- Communication Channel Diagnostics (grouped by default to keep entity list clean) ---
    MarstekTibberSensorDescription(
        key="communication_traffic",
        translation_key="communication_traffic",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="msg/min",
        suggested_display_precision=1,
        icon="mdi:swap-horizontal",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: round(
            d.marstek_udp_metrics.total_per_min
            + d.shelly_udp_metrics.total_per_min
            + d.pulse_http_metrics.tx_per_min
            + d.tibber_api_metrics.tx_per_min,
            1,
        ),
        attrs_fn=_communication_traffic_attrs,
    ),
    MarstekTibberSensorDescription(
        key="marstek_udp_rate",
        translation_key="marstek_udp_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="pkt/min",
        suggested_display_precision=1,
        icon="mdi:swap-horizontal",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: round(d.marstek_udp_metrics.total_per_min, 1),
        attrs_fn=_marstek_udp_metrics_attrs,
    ),
    MarstekTibberSensorDescription(
        key="marstek_udp_success_rate",
        translation_key="marstek_udp_success_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        icon="mdi:check-network-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.marstek_udp_metrics.success_rate_pct,
        attrs_fn=lambda d: {
            "tx_packets": d.marstek_udp_metrics.tx_count,
            "rx_packets": d.marstek_udp_metrics.rx_count,
            "timeouts": d.marstek_udp_metrics.timeouts,
            "retries": d.marstek_udp_metrics.retries,
            "errors": d.marstek_udp_metrics.errors,
            "avg_latency_ms": d.marstek_udp_metrics.avg_latency_ms,
            "last_latency_ms": d.marstek_udp_metrics.last_latency_ms,
            "consecutive_failures": d.marstek_consecutive_failures,
        },
    ),
)

# --- Optional Tibber Pulse Local Smart Meter Sensors (registered when Pulse Bridge is configured) ---
PULSE_SENSOR_DESCRIPTIONS: tuple[MarstekTibberSensorDescription, ...] = (
    MarstekTibberSensorDescription(
        key="pulse_grid_power",
        translation_key="pulse_grid_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        icon="mdi:meter-electric",
        value_fn=lambda d: d.pulse_status.total_power_w,
        attrs_fn=_pulse_status_attrs,
    ),
    MarstekTibberSensorDescription(
        key="pulse_power_l1",
        translation_key="pulse_power_l1",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        icon="mdi:meter-electric",
        value_fn=lambda d: d.pulse_status.power_l1_w,
    ),
    MarstekTibberSensorDescription(
        key="pulse_power_l2",
        translation_key="pulse_power_l2",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        icon="mdi:meter-electric",
        value_fn=lambda d: d.pulse_status.power_l2_w,
    ),
    MarstekTibberSensorDescription(
        key="pulse_power_l3",
        translation_key="pulse_power_l3",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        icon="mdi:meter-electric",
        value_fn=lambda d: d.pulse_status.power_l3_w,
    ),
    MarstekTibberSensorDescription(
        key="pulse_voltage_l1",
        translation_key="pulse_voltage_l1",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=1,
        icon="mdi:lightning-bolt",
        value_fn=lambda d: d.pulse_status.voltage_l1_v,
    ),
    MarstekTibberSensorDescription(
        key="pulse_voltage_l2",
        translation_key="pulse_voltage_l2",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=1,
        icon="mdi:lightning-bolt",
        value_fn=lambda d: d.pulse_status.voltage_l2_v,
    ),
    MarstekTibberSensorDescription(
        key="pulse_voltage_l3",
        translation_key="pulse_voltage_l3",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=1,
        icon="mdi:lightning-bolt",
        value_fn=lambda d: d.pulse_status.voltage_l3_v,
    ),
    MarstekTibberSensorDescription(
        key="pulse_current_l1",
        translation_key="pulse_current_l1",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        suggested_display_precision=2,
        icon="mdi:current-ac",
        value_fn=lambda d: d.pulse_status.current_l1_a,
    ),
    MarstekTibberSensorDescription(
        key="pulse_current_l2",
        translation_key="pulse_current_l2",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        suggested_display_precision=2,
        icon="mdi:current-ac",
        value_fn=lambda d: d.pulse_status.current_l2_a,
    ),
    MarstekTibberSensorDescription(
        key="pulse_current_l3",
        translation_key="pulse_current_l3",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        suggested_display_precision=2,
        icon="mdi:current-ac",
        value_fn=lambda d: d.pulse_status.current_l3_a,
    ),
    MarstekTibberSensorDescription(
        key="pulse_frequency",
        translation_key="pulse_frequency",
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        suggested_display_precision=2,
        icon="mdi:sine-wave",
        value_fn=lambda d: d.pulse_status.frequency_hz,
    ),
    MarstekTibberSensorDescription(
        key="pulse_import_total",
        translation_key="pulse_import_total",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:home-import-outline",
        value_fn=lambda d: d.pulse_status.total_import_kwh,
    ),
    MarstekTibberSensorDescription(
        key="pulse_export_total",
        translation_key="pulse_export_total",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:home-export-outline",
        value_fn=lambda d: d.pulse_status.total_export_kwh,
    ),
    MarstekTibberSensorDescription(
        key="pulse_battery",
        translation_key="pulse_battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.pulse_status.battery_pct,
        attrs_fn=lambda d: {
            "battery_voltage_v": d.pulse_status.battery_voltage_v,
        },
    ),
    MarstekTibberSensorDescription(
        key="pulse_signal_strength",
        translation_key="pulse_signal_strength",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        suggested_display_precision=0,
        icon="mdi:wifi",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.pulse_status.rssi_dbm,
        attrs_fn=lambda d: {
            "lqi": d.pulse_status.lqi,
            "pdr_pct": d.pulse_status.pdr_pct,
            "node_temperature_c": d.pulse_status.node_temperature_c,
            "bridge_fw_version": d.pulse_status.bridge_fw_version,
        },
    ),
    MarstekTibberSensorDescription(
        key="pulse_http_rate",
        translation_key="pulse_http_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="req/min",
        suggested_display_precision=1,
        icon="mdi:web-sync",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: round(d.pulse_http_metrics.tx_per_min, 1),
        attrs_fn=_pulse_http_metrics_attrs,
    ),
)

# --- Optional Shelly Pro 3EM UDP Emulator Traffic Sensor (disabled by default; grouped in communication_traffic) ---
EMULATOR_SENSOR_DESCRIPTIONS: tuple[MarstekTibberSensorDescription, ...] = (
    MarstekTibberSensorDescription(
        key="shelly_udp_rate",
        translation_key="shelly_udp_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="pkt/min",
        suggested_display_precision=1,
        icon="mdi:lan-pending",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        device_role=DeviceRole.SHELLY_EMULATOR,
        value_fn=lambda d: round(d.shelly_udp_metrics.total_per_min, 1),
        attrs_fn=_shelly_udp_metrics_attrs,
    ),
)

PULSE_SENSOR_DESCRIPTIONS = tuple(
    replace(desc, device_role=DeviceRole.PULSE) for desc in PULSE_SENSOR_DESCRIPTIONS
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register all sensor entities for the config entry."""
    coordinator: MarstekTibberCoordinator = hass.data[DOMAIN][entry.entry_id]
    descriptions: list[MarstekTibberSensorDescription] = list(SENSOR_DESCRIPTIONS)
    if coordinator.pulse_enabled:
        descriptions.extend(PULSE_SENSOR_DESCRIPTIONS)
    if coordinator.shelly_emulator_available:
        descriptions.extend(EMULATOR_SENSOR_DESCRIPTIONS)
    async_add_entities(
        MarstekTibberSensor(coordinator, description)
        for description in descriptions
    )


class MarstekTibberSensor(MarstekTibberEntity, SensorEntity):
    """Generic sensor entity backed by MarstekTibberCoordinator."""

    entity_description: MarstekTibberSensorDescription

    def __init__(
        self,
        coordinator: MarstekTibberCoordinator,
        description: MarstekTibberSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key, device_role=description.device_role)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        """Return the sensor value from latest coordinator data."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra attributes (e.g. schedule, planned windows and switch history)."""
        if self.coordinator.data is None or self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data)
