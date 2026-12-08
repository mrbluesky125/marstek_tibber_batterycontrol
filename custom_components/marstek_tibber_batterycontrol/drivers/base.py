"""Abstract battery driver interface (supports UDP Open API today, Modbus TCP later)."""

from __future__ import annotations

from typing import Protocol

from ..core.models import (
    BatteryCommand,
    BatteryStatus,
    ControlAction,
    ControllerConfig,
)


class BatteryDriverError(Exception):
    """Base error raised by a battery driver."""


class BatteryDriver(Protocol):
    """Protocol implemented by local battery communication adapters."""

    @property
    def is_configured(self) -> bool:
        """Return True if a physical battery endpoint is configured."""

    async def async_get_status(self) -> BatteryStatus:
        """Read the current status from the battery (read-only)."""

    def build_command(
        self,
        *,
        action: ControlAction,
        config: ControllerConfig,
        grid_power_w: float | None = None,
        charge_power_w: float | None = None,
    ) -> BatteryCommand | None:
        """Construct the low-level command corresponding to a high-level ControlAction."""

    async def async_apply_action(
        self,
        *,
        action: ControlAction,
        config: ControllerConfig,
        grid_power_w: float | None = None,
        charge_power_w: float | None = None,
        dry_run: bool = True,
    ) -> BatteryCommand | None:
        """Apply (or dry-run log) a high-level battery control action.

        When ``dry_run`` is True, no write command is ever transmitted to the device.
        """
