"""Abstract interface for dynamic electricity price providers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from ..core.models import PriceSlot


@dataclass(frozen=True, slots=True)
class PriceHome:
    """Represents a metered home/contract returned by a price provider."""

    home_id: str
    name: str
    has_active_subscription: bool = True


class PriceProviderError(Exception):
    """Base error raised by a price provider."""


class PriceProviderAuthError(PriceProviderError):
    """Raised when credentials/tokens are invalid or rejected."""


class PriceProviderConnectionError(PriceProviderError):
    """Raised when the remote price API cannot be reached."""


class PriceProvider(Protocol):
    """Protocol for pluggable electricity price providers (Tibber, aWATTar, EPEX, ...)."""

    async def async_get_homes(self) -> list[PriceHome]:
        """Return available homes/contracts for the configured account."""

    async def async_get_prices(
        self,
        *,
        home_id: str | None = None,
        now: datetime | None = None,
        force_refresh: bool = False,
    ) -> list[PriceSlot]:
        """Return sorted electricity price slots for today (and tomorrow if available)."""
