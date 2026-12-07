"""The Marstek Tibber Battery Control integration for Home Assistant."""

from __future__ import annotations

import logging
from typing import Any

from .const import DOMAIN, PLATFORMS

_LOGGER = logging.getLogger(__name__)

try:  # Allow importing core/providers/drivers in standalone pytest without HA installed
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP
    from homeassistant.core import Event, HomeAssistant
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    _HAS_HOMEASSISTANT = True
except ModuleNotFoundError:  # pragma: no cover - only triggered outside Home Assistant
    ConfigEntry = Any  # type: ignore[misc, assignment]
    Event = Any  # type: ignore[misc, assignment]
    EVENT_HOMEASSISTANT_STOP = "homeassistant_stop"
    HomeAssistant = Any  # type: ignore[misc, assignment]
    async_get_clientsession = None  # type: ignore[assignment]
    _HAS_HOMEASSISTANT = False


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Marstek Tibber Battery Control from a config entry."""
    from .coordinator import MarstekTibberCoordinator

    session = async_get_clientsession(hass)
    coordinator = MarstekTibberCoordinator(hass=hass, entry=entry, session=session)
    await coordinator.async_initialize()
    await coordinator.async_sync_shelly_emulator()
    await coordinator.async_config_entry_first_refresh()

    async def _on_hass_stop(_event: Event) -> None:
        await coordinator.async_stop_shelly_emulator()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_hass_stop)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle config entry option updates."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None:
        return
    # Reload only if connection/driver/port parameters changed; otherwise apply in-place
    if coordinator.needs_reload_for_options(entry):
        await hass.config_entries.async_reload(entry.entry_id)
    else:
        coordinator.reload_runtime_config()
        await coordinator.async_sync_shelly_emulator()
        await coordinator.async_request_refresh()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry, stop UDP emulator, and persist simulator state."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if coordinator is not None:
            await coordinator.async_stop_shelly_emulator()
            await coordinator.async_persist_state(force=True)
    return unload_ok
