"""Select entity for manual battery control override with automatic timeout reset."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import MarstekTibberCoordinator
from .core.models import ManualOverrideMode
from .entity import MarstekTibberEntity

MANUAL_OVERRIDE_DESCRIPTION = SelectEntityDescription(
    key="manual_override",
    translation_key="manual_override",
    icon="mdi:hand-back-right-outline",
    options=[mode.value for mode in ManualOverrideMode],
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Register select entities for the config entry."""
    coordinator: MarstekTibberCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([MarstekManualOverrideSelect(coordinator, MANUAL_OVERRIDE_DESCRIPTION)])


class MarstekManualOverrideSelect(MarstekTibberEntity, SelectEntity):
    """Select entity to temporarily override the automatic optimizer."""

    entity_description: SelectEntityDescription

    def __init__(
        self,
        coordinator: MarstekTibberCoordinator,
        description: SelectEntityDescription,
    ) -> None:
        """Initialize the manual override select entity."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def current_option(self) -> str:
        """Return the currently active manual override mode."""
        return self.coordinator.manual_override.mode.value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose remaining auto-reset time and expiry timestamp."""
        now = dt_util.now()
        ov = self.coordinator.manual_override
        return {
            "active": ov.is_active(now),
            "expires_at": ov.expires_at.isoformat() if ov.expires_at else None,
            "remaining_minutes": ov.remaining_minutes(now),
            "timeout_hours": self.coordinator.runtime_config.manual_override_timeout_hours,
        }

    async def async_select_option(self, option: str) -> None:
        """Activate a manual override or return to automatic optimizer mode."""
        mode = ManualOverrideMode(option)
        await self.coordinator.async_set_manual_override(mode)
