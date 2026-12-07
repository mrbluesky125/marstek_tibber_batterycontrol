"""Sensor entities for pricing, schedule, live Marstek telemetry, simulation & EUR savings."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import CoordinatorData, MarstekTibberCoordinator
from .core.models import ControlAction
from .entity import MarstekTibberEntity

PRICE_UNIT = "EUR/kWh"
CURRENCY_EUR = "EUR"


@dataclass(frozen=True, kw_only=True)
class MarstekTibberSensorDescription(SensorEntityDescription):
    """Describes a sensor backed by MarstekTibberCoordinator."""

    value_fn: Callable[[CoordinatorData], Any]
    attrs_fn: Callable[[CoordinatorData], dict[str, Any]] | None = None


def _planned_action_attrs(data: CoordinatorData) -> dict[str, Any]:
    plan = data.plan
    attrs: dict[str, Any] = {
        "reason": plan.current_reason,
        "simulation_mode": data.config.simulation_mode,
        "controller_enabled": data.config.controller_enabled,
        "price_resolution": data.price_resolution,
        "expected_profit_eur": plan.expected_profit_eur,
        "next_charge_start": (
            plan.next_charge_start.isoformat() if plan.next_charge_start else None
        ),
        "next_discharge_start": (
            plan.next_discharge_start.isoformat() if plan.next_discharge_start else None
        ),
        "grid_power_w": round(data.grid_power_w, 1) if data.grid_power_w is not None else None,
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


def _daily_savings_attrs(data: CoordinatorData) -> dict[str, Any]:
    s = data.savings
    return {
        "daily_cost_without_battery_eur": round(s.daily_cost_without_battery_eur, 4),
        "daily_cost_with_battery_eur": round(s.daily_cost_with_battery_eur, 4),
        "daily_charged_kwh": round(s.daily_charged_kwh, 3),
        "daily_discharged_kwh": round(s.daily_discharged_kwh, 3),
        "avg_stored_price_eur_kwh": round(s.avg_stored_price_eur_kwh, 5),
        "shelly_grid_power_w": (
            round(data.grid_power_w, 1) if data.grid_power_w is not None else None
        ),
        "last_reset_date": s.last_reset_date,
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


SENSOR_DESCRIPTIONS: tuple[MarstekTibberSensorDescription, ...] = (
    # --- Planning & Pricing ---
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
    # --- Digital Twin Simulation & Savings ---
    MarstekTibberSensorDescription(
        key="simulated_soc",
        translation_key="simulated_soc",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda d: round(d.savings.soc_pct, 2),
    ),
    MarstekTibberSensorDescription(
        key="simulated_power",
        translation_key="simulated_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        icon="mdi:flash",
        value_fn=lambda d: round(d.savings.last_power_w, 1),
    ),
    MarstekTibberSensorDescription(
        key="simulated_stored_price",
        translation_key="simulated_stored_price",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PRICE_UNIT,
        suggested_display_precision=4,
        icon="mdi:tag-outline",
        value_fn=lambda d: round(d.savings.avg_stored_price_eur_kwh, 5),
    ),
    MarstekTibberSensorDescription(
        key="simulated_daily_savings",
        translation_key="simulated_daily_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY_EUR,
        suggested_display_precision=2,
        icon="mdi:piggy-bank-outline",
        value_fn=lambda d: round(d.savings.daily_savings_eur, 4),
        attrs_fn=_daily_savings_attrs,
    ),
    MarstekTibberSensorDescription(
        key="simulated_total_savings",
        translation_key="simulated_total_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=CURRENCY_EUR,
        suggested_display_precision=2,
        icon="mdi:cash-multiple",
        value_fn=lambda d: round(d.savings.total_savings_eur, 4),
    ),
    MarstekTibberSensorDescription(
        key="simulated_charged_energy",
        translation_key="simulated_charged_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:battery-charging",
        value_fn=lambda d: round(d.savings.total_charged_kwh, 4),
    ),
    MarstekTibberSensorDescription(
        key="simulated_discharged_energy",
        translation_key="simulated_discharged_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        icon="mdi:battery-arrow-down",
        value_fn=lambda d: round(d.savings.total_discharged_kwh, 4),
    ),
    # --- Live Marstek Venus E 3.0 Read-Only Telemetry ---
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
        icon="mdi:cog-outline",
        value_fn=lambda d: d.battery_status.operating_mode,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register all sensor entities for the config entry."""
    coordinator: MarstekTibberCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        MarstekTibberSensor(coordinator, description)
        for description in SENSOR_DESCRIPTIONS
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
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        """Return the sensor value from latest coordinator data."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra attributes (e.g. schedule and price lists for graphs)."""
        if self.coordinator.data is None or self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data)
