"""Base entity class and logical Home Assistant DeviceInfo grouping across all platforms."""

from __future__ import annotations

from enum import StrEnum

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_TIBBER_HOME_NAME, DOMAIN, NAME, VERSION
from .coordinator import MarstekTibberCoordinator


class DeviceRole(StrEnum):
    """Logical Home Assistant device grouping under a single config entry."""

    CONTROLLER = "controller"
    SIMULATION = "simulation"
    PULSE = "pulse"
    SHELLY_EMULATOR = "shelly_emulator"


def build_device_info(
    *,
    entry_id: str,
    home_name: str,
    role: DeviceRole = DeviceRole.CONTROLLER,
) -> DeviceInfo:
    """Build Home Assistant DeviceInfo for the primary controller or a linked sub-device."""
    primary_id = (DOMAIN, entry_id)

    if role == DeviceRole.SIMULATION:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_simulation")},
            via_device=primary_id,
            name=f"Digital Twin Simulation ({home_name})",
            manufacturer="Marstek / Tibber",
            model="Digital Twin (Dry-Run Simulator)",
            sw_version=VERSION,
        )

    if role == DeviceRole.PULSE:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_pulse")},
            via_device=primary_id,
            name=f"Tibber Pulse Local ({home_name})",
            manufacturer="Tibber",
            model="Pulse Bridge (Local SML/OBIS)",
            sw_version=VERSION,
        )

    if role == DeviceRole.SHELLY_EMULATOR:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_shelly_emulator")},
            via_device=primary_id,
            name=f"Shelly Pro 3EM Emulator ({home_name})",
            manufacturer="Shelly (Virtual UDP)",
            model="Shelly Pro 3EM UDP Emulator",
            sw_version=VERSION,
        )

    return DeviceInfo(
        identifiers={primary_id},
        name=f"Marstek Venus E 3.0 ({home_name})",
        manufacturer="Marstek / Tibber",
        model="Venus E 3.0 Battery Controller",
        sw_version=VERSION,
    )


class MarstekTibberEntity(CoordinatorEntity[MarstekTibberCoordinator]):
    """Common base entity for Marstek Tibber Battery Control.

    Preserves exact ``unique_id = f"{entry_id}_{key}"`` across device groupings so
    existing Home Assistant entity IDs, dashboards, and long-term history remain intact.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: MarstekTibberCoordinator,
        key: str,
        *,
        device_role: DeviceRole = DeviceRole.CONTROLLER,
    ) -> None:
        """Bind entity to the coordinator and assign stable unique ID & DeviceInfo."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        home_name = str(coordinator.entry.data.get(CONF_TIBBER_HOME_NAME) or NAME)
        self._attr_device_info = build_device_info(
            entry_id=coordinator.entry.entry_id,
            home_name=home_name,
            role=device_role,
        )
