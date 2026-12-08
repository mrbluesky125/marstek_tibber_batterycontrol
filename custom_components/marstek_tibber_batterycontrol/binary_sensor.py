"""Binary sensor entities for ON/OFF charging/discharging timeline bars & connectivity."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import CoordinatorData, MarstekTibberCoordinator
from .core.models import ControlAction
from .entity import DeviceRole, MarstekTibberEntity


@dataclass(frozen=True, kw_only=True)
class MarstekTibberBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a binary sensor backed by MarstekTibberCoordinator."""

    is_on_fn: Callable[[CoordinatorData], bool]
    attrs_fn: Callable[[CoordinatorData], dict[str, Any]] | None = None
    device_role: DeviceRole = DeviceRole.CONTROLLER


def _shelly_emulator_attrs(data: CoordinatorData) -> dict[str, Any]:
    s = data.shelly_emulator_status
    return {
        "enabled": s.enabled,
        "source": s.source,
        "device_id": s.device_id,
        "mac_address": s.mac_address,
        "bound_ports": list(s.bound_ports),
        "power_offset_w": s.power_offset_w,
        "requests_served": s.requests_served,
        "last_client_ip": s.last_client_ip,
        "last_client_port": s.last_client_port,
        "last_request_at": s.last_request_at.isoformat() if s.last_request_at else None,
        "last_sent_total_power_w": s.last_sent_total_power_w,
        "last_sent_phases_w": (
            {
                "l1": s.last_sent_phases_w[0],
                "l2": s.last_sent_phases_w[1],
                "l3": s.last_sent_phases_w[2],
            }
            if s.last_sent_phases_w is not None
            else None
        ),
        "mdns_registered": s.mdns_registered,
        "last_error": s.last_error,
    }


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
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:lan-connect",
        is_on_fn=lambda d: d.battery_status.available,
    ),
)

PULSE_BINARY_SENSOR_DESCRIPTIONS: tuple[MarstekTibberBinarySensorDescription, ...] = (
    MarstekTibberBinarySensorDescription(
        key="pulse_connected",
        translation_key="pulse_connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:lan-connect",
        device_role=DeviceRole.PULSE,
        is_on_fn=lambda d: d.pulse_status.available,
    ),
)

EMULATOR_BINARY_SENSOR_DESCRIPTIONS: tuple[MarstekTibberBinarySensorDescription, ...] = (
    MarstekTibberBinarySensorDescription(
        key="shelly_emulator_active",
        translation_key="shelly_emulator_active",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:broadcast",
        device_role=DeviceRole.SHELLY_EMULATOR,
        is_on_fn=lambda d: d.shelly_emulator_status.running,
        attrs_fn=_shelly_emulator_attrs,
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
    if coordinator.shelly_emulator_available:
        descriptions.extend(EMULATOR_BINARY_SENSOR_DESCRIPTIONS)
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
        super().__init__(coordinator, description.key, device_role=description.device_role)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return True when the state is active."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.is_on_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return optional diagnostic attributes."""
        if self.coordinator.data is None or self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data)
