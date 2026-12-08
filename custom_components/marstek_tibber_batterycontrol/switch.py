"""Switch entities for enabling/disabling simulation mode and the controller."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_CONTROLLER_ENABLED,
    CONF_SHELLY_EMULATOR_ENABLED,
    CONF_SIMULATION_MODE,
    DOMAIN,
)
from .coordinator import MarstekTibberCoordinator
from .entity import DeviceRole, MarstekTibberEntity


@dataclass(frozen=True, kw_only=True)
class MarstekTibberSwitchDescription(SwitchEntityDescription):
    """Describes a switch bound to a boolean runtime option."""

    option_key: str
    device_role: DeviceRole = DeviceRole.CONTROLLER


SWITCH_DESCRIPTIONS: tuple[MarstekTibberSwitchDescription, ...] = (
    MarstekTibberSwitchDescription(
        key="simulation_mode",
        translation_key="simulation_mode",
        option_key=CONF_SIMULATION_MODE,
        icon="mdi:flask-outline",
        device_role=DeviceRole.SIMULATION,
    ),
    MarstekTibberSwitchDescription(
        key="controller_enabled",
        translation_key="controller_enabled",
        option_key=CONF_CONTROLLER_ENABLED,
        icon="mdi:power",
        device_role=DeviceRole.CONTROLLER,
    ),
)

EMULATOR_SWITCH_DESCRIPTIONS: tuple[MarstekTibberSwitchDescription, ...] = (
    MarstekTibberSwitchDescription(
        key="shelly_udp_emulator",
        translation_key="shelly_udp_emulator",
        option_key=CONF_SHELLY_EMULATOR_ENABLED,
        icon="mdi:broadcast",
        device_role=DeviceRole.SHELLY_EMULATOR,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register switch entities for the config entry."""
    coordinator: MarstekTibberCoordinator = hass.data[DOMAIN][entry.entry_id]
    descriptions: list[MarstekTibberSwitchDescription] = list(SWITCH_DESCRIPTIONS)
    if coordinator.shelly_emulator_available:
        descriptions.extend(EMULATOR_SWITCH_DESCRIPTIONS)
    async_add_entities(
        MarstekTibberSwitch(coordinator, description)
        for description in descriptions
    )


class MarstekTibberSwitch(MarstekTibberEntity, SwitchEntity):
    """Switch entity controlling a boolean coordinator option."""

    entity_description: MarstekTibberSwitchDescription

    def __init__(
        self,
        coordinator: MarstekTibberCoordinator,
        description: MarstekTibberSwitchDescription,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator, description.key, device_role=description.device_role)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        """Return True if the option is currently enabled."""
        if self.entity_description.option_key == CONF_SHELLY_EMULATOR_ENABLED:
            return self.coordinator.shelly_emulator_enabled
        cfg = self.coordinator.runtime_config
        if self.entity_description.option_key == CONF_SIMULATION_MODE:
            return cfg.simulation_mode
        return cfg.controller_enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable this option."""
        await self.coordinator.async_set_option(self.entity_description.option_key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable this option."""
        await self.coordinator.async_set_option(self.entity_description.option_key, False)
