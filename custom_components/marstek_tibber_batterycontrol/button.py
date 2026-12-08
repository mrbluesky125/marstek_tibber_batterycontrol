"""Button entities for manual price refresh and simulation reset."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import MarstekTibberCoordinator
from .entity import DeviceRole, MarstekTibberEntity


@dataclass(frozen=True, kw_only=True)
class MarstekTibberButtonDescription(ButtonEntityDescription):
    """Describes an action button backed by MarstekTibberCoordinator."""

    press_fn: Callable[[MarstekTibberCoordinator], Awaitable[None]]
    device_role: DeviceRole = DeviceRole.CONTROLLER
    entity_category: EntityCategory | None = EntityCategory.CONFIG


BUTTON_DESCRIPTIONS: tuple[MarstekTibberButtonDescription, ...] = (
    MarstekTibberButtonDescription(
        key="refresh_prices",
        translation_key="refresh_prices",
        icon="mdi:refresh",
        press_fn=lambda c: c.async_force_refresh_prices(),
        device_role=DeviceRole.CONTROLLER,
    ),
    MarstekTibberButtonDescription(
        key="reset_live_stats",
        translation_key="reset_live_stats",
        icon="mdi:counter",
        press_fn=lambda c: c.async_reset_live_stats(),
        device_role=DeviceRole.CONTROLLER,
    ),
    MarstekTibberButtonDescription(
        key="reset_simulation",
        translation_key="reset_simulation",
        icon="mdi:restart",
        press_fn=lambda c: c.async_reset_simulation(),
        device_role=DeviceRole.SIMULATION,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register button entities for the config entry."""
    coordinator: MarstekTibberCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        MarstekTibberButton(coordinator, description)
        for description in BUTTON_DESCRIPTIONS
    )


class MarstekTibberButton(MarstekTibberEntity, ButtonEntity):
    """Button entity triggering a coordinator action."""

    entity_description: MarstekTibberButtonDescription

    def __init__(
        self,
        coordinator: MarstekTibberCoordinator,
        description: MarstekTibberButtonDescription,
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator, description.key, device_role=description.device_role)
        self.entity_description = description

    async def async_press(self) -> None:
        """Invoke the coordinator action."""
        await self.entity_description.press_fn(self.coordinator)
