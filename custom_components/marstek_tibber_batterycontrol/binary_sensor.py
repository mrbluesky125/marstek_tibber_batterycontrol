"""Binary sensor entities for ON/OFF charging/discharging timeline bars & connectivity."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import CoordinatorData, MarstekTibberCoordinator
from .core.models import ControlAction
from .entity import MarstekTibberEntity


@dataclass(frozen=True, kw_only=True)
class MarstekTibberBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a binary sensor backed by MarstekTibberCoordinator."""

    is_on_fn: Callable[[CoordinatorData], bool]


BINARY_SENSOR_DESCRIPTIONS: tuple[MarstekTibberBinarySensorDescription, ...] = (
    MarstekTibberBinarySensorDescription(
        key="charging_active",
        translation_key="charging_active",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        icon="mdi:battery-charging",
        is_on_fn=lambda d: d.plan.current_action == ControlAction.CHARGE,
    ),
    MarstekTibberBinarySensorDescription(
        key="discharging_active",
        translation_key="discharging_active",
        device_class=BinarySensorDeviceClass.POWER,
        icon="mdi:battery-arrow-down",
        is_on_fn=lambda d: d.plan.current_action == ControlAction.DISCHARGE,
    ),
    MarstekTibberBinarySensorDescription(
        key="marstek_connected",
        translation_key="marstek_connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        icon="mdi:lan-connect",
        is_on_fn=lambda d: d.battery_status.available,
    ),
)

PULSE_BINARY_SENSOR_DESCRIPTIONS: tuple[MarstekTibberBinarySensorDescription, ...] = (
    MarstekTibberBinarySensorDescription(
        key="pulse_connected",
        translation_key="pulse_connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        icon="mdi:lan-connect",
        is_on_fn=lambda d: d.pulse_status.available,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register binary sensor entities for the config entry."""
    coordinator: MarstekTibberCoordinator = hass.data[DOMAIN][entry.entry_id]
    descriptions: list[MarstekTibberBinarySensorDescription] = list(
        BINARY_SENSOR_DESCRIPTIONS
    )
    if coordinator.pulse_enabled:
        descriptions.extend(PULSE_BINARY_SENSOR_DESCRIPTIONS)
    async_add_entities(
        MarstekTibberBinarySensor(coordinator, description)
        for description in descriptions
    )


class MarstekTibberBinarySensor(MarstekTibberEntity, BinarySensorEntity):
    """Binary sensor entity for clean HA history bars and logbook entries."""

    entity_description: MarstekTibberBinarySensorDescription

    def __init__(
        self,
        coordinator: MarstekTibberCoordinator,
        description: MarstekTibberBinarySensorDescription,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return True when the state is active."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.is_on_fn(self.coordinator.data)
