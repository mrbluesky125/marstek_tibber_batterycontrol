"""Number entities for live tuning of battery size, consumption, cycles, SoC, power & economics."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_CAPACITY_KWH,
    CONF_CYCLE_COST_EUR_KWH,
    CONF_DAILY_CONSUMPTION_KWH,
    CONF_MAX_CHARGE_CYCLES_PER_DAY,
    CONF_MAX_CHARGE_POWER_W,
    CONF_MAX_DISCHARGE_POWER_W,
    CONF_MAX_SOC_PCT,
    CONF_MIN_SOC_PCT,
    CONF_ROUND_TRIP_EFFICIENCY,
    DOMAIN,
)
from .coordinator import MarstekTibberCoordinator
from .core.models import ControllerConfig
from .entity import MarstekTibberEntity


@dataclass(frozen=True, kw_only=True)
class MarstekTibberNumberDescription(NumberEntityDescription):
    """Describes a number entity bound to a ControllerConfig option."""

    option_key: str
    value_fn: Callable[[ControllerConfig], float]
    to_option_fn: Callable[[float], Any] = lambda v: v
    entity_category: EntityCategory | None = EntityCategory.CONFIG


NUMBER_DESCRIPTIONS: tuple[MarstekTibberNumberDescription, ...] = (
    MarstekTibberNumberDescription(
        key="capacity_kwh",
        translation_key="capacity_kwh",
        option_key=CONF_CAPACITY_KWH,
        device_class=NumberDeviceClass.ENERGY_STORAGE,
        native_min_value=1.0,
        native_max_value=30.0,
        native_step=0.01,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        mode=NumberMode.BOX,
        icon="mdi:battery-check-outline",
        value_fn=lambda cfg: cfg.capacity_kwh,
    ),
    MarstekTibberNumberDescription(
        key="daily_consumption_kwh",
        translation_key="daily_consumption_kwh",
        option_key=CONF_DAILY_CONSUMPTION_KWH,
        native_min_value=1.0,
        native_max_value=60.0,
        native_step=0.5,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        mode=NumberMode.BOX,
        icon="mdi:home-lightning-bolt-outline",
        value_fn=lambda cfg: cfg.daily_consumption_kwh,
    ),
    MarstekTibberNumberDescription(
        key="max_charge_cycles_per_day",
        translation_key="max_charge_cycles_per_day",
        option_key=CONF_MAX_CHARGE_CYCLES_PER_DAY,
        native_min_value=1.0,
        native_max_value=5.0,
        native_step=1.0,
        mode=NumberMode.SLIDER,
        icon="mdi:repeat",
        value_fn=lambda cfg: float(cfg.max_charge_cycles_per_day),
        to_option_fn=lambda v: int(round(v)),
    ),
    MarstekTibberNumberDescription(
        key="min_soc",
        translation_key="min_soc",
        option_key=CONF_MIN_SOC_PCT,
        native_min_value=5.0,
        native_max_value=50.0,
        native_step=1.0,
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        icon="mdi:battery-low",
        value_fn=lambda cfg: cfg.min_soc_pct,
    ),
    MarstekTibberNumberDescription(
        key="max_soc",
        translation_key="max_soc",
        option_key=CONF_MAX_SOC_PCT,
        native_min_value=50.0,
        native_max_value=100.0,
        native_step=1.0,
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        icon="mdi:battery-high",
        value_fn=lambda cfg: cfg.max_soc_pct,
    ),
    MarstekTibberNumberDescription(
        key="max_charge_power",
        translation_key="max_charge_power",
        option_key=CONF_MAX_CHARGE_POWER_W,
        device_class=NumberDeviceClass.POWER,
        native_min_value=200.0,
        native_max_value=2500.0,
        native_step=50.0,
        native_unit_of_measurement=UnitOfPower.WATT,
        mode=NumberMode.SLIDER,
        icon="mdi:battery-charging-high",
        value_fn=lambda cfg: cfg.max_charge_power_w,
    ),
    MarstekTibberNumberDescription(
        key="max_discharge_power",
        translation_key="max_discharge_power",
        option_key=CONF_MAX_DISCHARGE_POWER_W,
        device_class=NumberDeviceClass.POWER,
        native_min_value=200.0,
        native_max_value=2500.0,
        native_step=50.0,
        native_unit_of_measurement=UnitOfPower.WATT,
        mode=NumberMode.SLIDER,
        icon="mdi:battery-arrow-down-outline",
        value_fn=lambda cfg: cfg.max_discharge_power_w,
    ),
    MarstekTibberNumberDescription(
        key="cycle_cost",
        translation_key="cycle_cost",
        option_key=CONF_CYCLE_COST_EUR_KWH,
        native_min_value=0.0,
        native_max_value=0.25,
        native_step=0.005,
        native_unit_of_measurement="EUR/kWh",
        mode=NumberMode.BOX,
        icon="mdi:currency-eur",
        value_fn=lambda cfg: cfg.cycle_cost_eur_kwh,
    ),
    MarstekTibberNumberDescription(
        key="round_trip_efficiency",
        translation_key="round_trip_efficiency",
        option_key=CONF_ROUND_TRIP_EFFICIENCY,
        native_min_value=55.0,
        native_max_value=98.0,
        native_step=1.0,
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        icon="mdi:percent",
        value_fn=lambda cfg: round(cfg.round_trip_efficiency * 100.0, 1),
        to_option_fn=lambda pct: round(pct / 100.0, 4),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register number entities for the config entry."""
    coordinator: MarstekTibberCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        MarstekTibberNumber(coordinator, description)
        for description in NUMBER_DESCRIPTIONS
    )


class MarstekTibberNumber(MarstekTibberEntity, NumberEntity):
    """Number entity exposing a tunable optimizer/simulator parameter."""

    entity_description: MarstekTibberNumberDescription

    def __init__(
        self,
        coordinator: MarstekTibberCoordinator,
        description: MarstekTibberNumberDescription,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float:
        """Return the current configured parameter value."""
        return self.entity_description.value_fn(self.coordinator.runtime_config)

    async def async_set_native_value(self, value: float) -> None:
        """Persist updated parameter and trigger immediate plan recalculation."""
        option_val = self.entity_description.to_option_fn(value)
        await self.coordinator.async_set_option(
            self.entity_description.option_key, option_val
        )
