"""Home Assistant Repair Issue helpers for proactive operational health alerts."""

from __future__ import annotations

import logging
from typing import Any

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

ISSUE_MARSTEK_OFFLINE = "marstek_offline"
ISSUE_TIBBER_AUTH_FAILED = "tibber_auth_failed"
ISSUE_TIBBER_PRICES_EXPIRED = "tibber_prices_expired"
ISSUE_SHELLY_EMULATOR_BIND_FAILED = "shelly_emulator_bind_failed"


def _scoped_issue_id(issue_key: str, entry_id: str) -> str:
    return f"{issue_key}_{entry_id}"


def report_repair_issue(
    hass: Any,
    *,
    entry_id: str,
    issue_key: str,
    severity: str = "warning",
    placeholders: dict[str, str] | None = None,
) -> None:
    """Create or update a Home Assistant Repair Issue (safe no-op outside HA)."""
    try:
        from homeassistant.helpers import issue_registry as ir
    except ModuleNotFoundError:  # pragma: no cover - standalone pytest without HA
        return

    sev = (
        ir.IssueSeverity.ERROR
        if severity.lower() == "error"
        else ir.IssueSeverity.WARNING
    )
    try:
        ir.async_create_issue(
            hass,
            DOMAIN,
            _scoped_issue_id(issue_key, entry_id),
            is_fixable=False,
            is_persistent=False,
            severity=sev,
            translation_key=issue_key,
            translation_placeholders=placeholders or {},
        )
    except Exception as err:  # pragma: no cover - defensive guard
        _LOGGER.debug("Could not register HA repair issue %s: %s", issue_key, err)


def clear_repair_issue(hass: Any, *, entry_id: str, issue_key: str) -> None:
    """Delete a previously raised Home Assistant Repair Issue (safe no-op outside HA)."""
    try:
        from homeassistant.helpers import issue_registry as ir
    except ModuleNotFoundError:  # pragma: no cover - standalone pytest without HA
        return

    try:
        ir.async_delete_issue(hass, DOMAIN, _scoped_issue_id(issue_key, entry_id))
    except Exception as err:  # pragma: no cover - defensive guard
        _LOGGER.debug("Could not clear HA repair issue %s: %s", issue_key, err)
