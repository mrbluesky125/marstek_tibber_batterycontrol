"""Base entity class sharing DeviceInfo across all platforms."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_TIBBER_HOME_NAME, DOMAIN, NAME, VERSION
from .coordinator import MarstekTibberCoordinator


class MarstekTibberEntity(CoordinatorEntity[MarstekTibberCoordinator]):
    """Common base entity for Marstek Tibber Battery Control."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: MarstekTibberCoordinator, key: str) -> None:
        """Bind entity to the coordinator and assign stable unique ID & DeviceInfo."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        home_name = coordinator.entry.data.get(CONF_TIBBER_HOME_NAME) or NAME
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name=f"Marstek Venus E 3.0 ({home_name})",
            manufacturer="Marstek / Tibber",
            model="Venus E 3.0 Battery Controller",
            sw_version=VERSION,
        )
