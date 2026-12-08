"""Tibber GraphQL API price provider with 15-minute support and resilient caching."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from ..const import (
    TIBBER_API_URL,
    TIBBER_PRICE_CACHE_TTL_SECONDS,
    TIBBER_TOMORROW_RETRY_HOUR,
)
from ..core.metrics import ChannelMetricsSnapshot, ChannelMetricsTracker
from ..core.models import PriceSlot
from .base import (
    PriceHome,
    PriceProviderAuthError,
    PriceProviderConnectionError,
    PriceProviderError,
)

_LOGGER = logging.getLogger(__name__)

_HOMES_QUERY = """
query Homes {
  viewer {
    homes {
      id
      appNickname
      address {
        address1
        city
      }
      currentSubscription {
        status
      }
    }
  }
}
"""

_PRICES_QUERY_TEMPLATE = """
query PriceInfo {{
  viewer {{
    homes {{
      id
      currentSubscription {{
        priceInfo(resolution: {resolution}) {{
          today {{
            total
            energy
            tax
            startsAt
            level
          }}
          tomorrow {{
            total
            energy
            tax
            startsAt
            level
          }}
        }}
      }}
    }}
  }}
}}
"""


class AsyncHttpResponse(Protocol):
    """Minimal protocol matching aiohttp.ClientResponse."""

    status: int

    async def json(self, **kwargs: Any) -> Any:
        """Decode response body as JSON."""

    async def text(self) -> str:
        """Decode response body as text."""

    async def __aenter__(self) -> AsyncHttpResponse:
        ...

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        ...


class AsyncHttpSession(Protocol):
    """Minimal protocol matching aiohttp.ClientSession."""

    def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
    ) -> AsyncHttpResponse:
        """Perform an HTTP POST request."""


class TibberGraphQLProvider:
    """Fetches dynamic electricity prices from the Tibber GraphQL API.

    Supports native 15-minute resolution (``QUARTER_HOURLY``) with automatic
    fallback to ``HOURLY`` and a two-tier cache to stay well within Tibber's
    rate limits.
    """

    def __init__(
        self,
        *,
        access_token: str,
        session: AsyncHttpSession,
        api_url: str = TIBBER_API_URL,
        cache_ttl_seconds: int = TIBBER_PRICE_CACHE_TTL_SECONDS,
        tomorrow_retry_seconds: int = 900,
    ) -> None:
        """Initialize the Tibber GraphQL provider."""
        self._token = access_token.strip()
        self._session = session
        self._api_url = api_url
        self._cache_ttl = timedelta(seconds=cache_ttl_seconds)
        self._tomorrow_retry = timedelta(seconds=tomorrow_retry_seconds)

        self._cached_prices: list[PriceSlot] = []
        self._cached_at: datetime | None = None
        self._cached_home_id: str | None = None
        self._cached_has_tomorrow: bool = False
        self._last_resolution: str = "QUARTER_HOURLY"
        self._metrics = ChannelMetricsTracker()

    @property
    def last_resolution(self) -> str:
        """Return the last successfully queried Tibber price resolution."""
        return self._last_resolution

    def get_metrics(self) -> ChannelMetricsSnapshot:
        """Return an immutable snapshot of Tibber Cloud GraphQL API metrics."""
        return self._metrics.snapshot()

    async def _execute_query(self, query: str, *, operation: str = "graphql") -> dict[str, Any]:
        """Execute a GraphQL POST query against Tibber."""
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        req_body = {"query": query}
        started = time.monotonic()
        self._metrics.record_tx(
            method=operation, nbytes=len(json.dumps(req_body).encode("utf-8"))
        )
        try:
            async with self._session.post(
                self._api_url,
                json=req_body,
                headers=headers,
                timeout=15,
            ) as response:
                if response.status in (401, 403):
                    self._metrics.record_error(method=operation)
                    raise PriceProviderAuthError(
                        f"Tibber API rejected access token (HTTP {response.status})"
                    )
                if response.status >= 400:
                    self._metrics.record_error(method=operation)
                    body = await response.text()
                    raise PriceProviderConnectionError(
                        f"Tibber API returned HTTP {response.status}: {body[:200]}"
                    )
                payload = await response.json()
                self._metrics.record_rx(
                    method=operation,
                    nbytes=len(json.dumps(payload).encode("utf-8")),
                    latency_ms=(time.monotonic() - started) * 1000.0,
                )
        except PriceProviderError:
            raise
        except TimeoutError as err:
            self._metrics.record_timeout(method=operation)
            raise PriceProviderConnectionError(
                f"Failed to contact Tibber API: {err}"
            ) from err
        except Exception as err:
            self._metrics.record_error(method=operation)
            raise PriceProviderConnectionError(
                f"Failed to contact Tibber API: {err}"
            ) from err

        if not isinstance(payload, dict):
            self._metrics.record_error(method=operation)
            raise PriceProviderError("Unexpected non-object JSON response from Tibber API")

        errors = payload.get("errors")
        if errors:
            self._metrics.record_error(method=operation)
            messages = [
                str(e.get("message", e)) if isinstance(e, dict) else str(e)
                for e in errors
            ]
            combined = "; ".join(messages)
            lowered = combined.lower()
            if "not authorized" in lowered or "invalid token" in lowered or "unauthenticated" in lowered:
                raise PriceProviderAuthError(f"Tibber authentication failed: {combined}")
            raise PriceProviderError(f"Tibber GraphQL error: {combined}")

        data = payload.get("data")
        if not isinstance(data, dict):
            self._metrics.record_error(method=operation)
            raise PriceProviderError("Tibber GraphQL response missing 'data' field")
        return data

    async def async_get_homes(self) -> list[PriceHome]:
        """Fetch all homes associated with the Tibber access token."""
        data = await self._execute_query(_HOMES_QUERY, operation="Homes")
        viewer = data.get("viewer") or {}
        raw_homes = viewer.get("homes") or []

        homes: list[PriceHome] = []
        for raw in raw_homes:
            if not isinstance(raw, dict) or not raw.get("id"):
                continue
            address = raw.get("address") or {}
            addr_parts = [
                part
                for part in (address.get("address1"), address.get("city"))
                if isinstance(part, str) and part.strip()
            ]
            label = raw.get("appNickname") or ", ".join(addr_parts) or raw["id"]
            sub = raw.get("currentSubscription")
            homes.append(
                PriceHome(
                    home_id=str(raw["id"]),
                    name=str(label),
                    has_active_subscription=sub is not None,
                )
            )
        return homes

    def _is_cache_fresh(self, now: datetime, home_id: str | None) -> bool:
        """Check whether the cached price list is still valid."""
        if not self._cached_prices or self._cached_at is None:
            return False
        if home_id and self._cached_home_id and home_id != self._cached_home_id:
            return False

        age = now - self._cached_at
        # Refresh faster after 13:00 local time if tomorrow's day-ahead prices are not yet loaded
        if not self._cached_has_tomorrow and now.hour >= TIBBER_TOMORROW_RETRY_HOUR:
            return age < self._tomorrow_retry

        # Also invalidate if the cached data has no slot covering 'now' anymore (e.g. midnight)
        if all(slot.ends_at <= now for slot in self._cached_prices):
            return False

        return age < self._cache_ttl

    async def async_get_prices(
        self,
        *,
        home_id: str | None = None,
        now: datetime | None = None,
        force_refresh: bool = False,
    ) -> list[PriceSlot]:
        """Return today's and tomorrow's electricity price slots from Tibber."""
        current_time = now if now is not None else datetime.now(UTC)
        if not force_refresh and self._is_cache_fresh(current_time, home_id):
            self._metrics.record_skipped(method="PriceInfo")
            return list(self._cached_prices)

        try:
            slots, resolved_home_id, has_tomorrow = await self._fetch_prices_with_fallback(
                home_id
            )
        except PriceProviderAuthError:
            raise
        except PriceProviderError as err:
            if self._cached_prices:
                self._metrics.record_skipped(method="stale_fallback")
                _LOGGER.warning(
                    "Tibber price fetch failed (%s); falling back to cached prices", err
                )
                return list(self._cached_prices)
            raise

        self._cached_prices = slots
        self._cached_at = current_time
        self._cached_home_id = resolved_home_id
        self._cached_has_tomorrow = has_tomorrow
        return list(slots)

    async def _fetch_prices_with_fallback(
        self, home_id: str | None
    ) -> tuple[list[PriceSlot], str | None, bool]:
        """Try QUARTER_HOURLY resolution first and fall back to HOURLY if unsupported."""
        for resolution, default_minutes in (("QUARTER_HOURLY", 15), ("HOURLY", 60)):
            query = _PRICES_QUERY_TEMPLATE.format(resolution=resolution)
            try:
                data = await self._execute_query(query, operation=f"PriceInfo:{resolution}")
            except PriceProviderAuthError:
                raise
            except PriceProviderError as err:
                if resolution == "QUARTER_HOURLY":
                    _LOGGER.info(
                        "Tibber QUARTER_HOURLY query failed (%s); falling back to HOURLY",
                        err,
                    )
                    continue
                raise

            slots, resolved_home_id, has_tomorrow = self._parse_price_response(
                data=data,
                target_home_id=home_id,
                default_step=timedelta(minutes=default_minutes),
            )
            if slots:
                self._last_resolution = resolution
                return slots, resolved_home_id, has_tomorrow

            if resolution == "QUARTER_HOURLY":
                _LOGGER.info(
                    "Tibber QUARTER_HOURLY returned empty prices; falling back to HOURLY"
                )

        raise PriceProviderError("Tibber returned no price entries for the selected home")

    @staticmethod
    def _parse_price_response(
        *,
        data: dict[str, Any],
        target_home_id: str | None,
        default_step: timedelta,
    ) -> tuple[list[PriceSlot], str | None, bool]:
        """Parse Tibber GraphQL priceInfo payload into sorted PriceSlot objects."""
        viewer = data.get("viewer") or {}
        homes = viewer.get("homes") or []
        if not homes:
            return [], None, False

        selected_home: dict[str, Any] | None = None
        if target_home_id:
            selected_home = next(
                (h for h in homes if isinstance(h, dict) and h.get("id") == target_home_id),
                None,
            )
        if selected_home is None:
            selected_home = next(
                (
                    h
                    for h in homes
                    if isinstance(h, dict) and h.get("currentSubscription") is not None
                ),
                homes[0] if isinstance(homes[0], dict) else None,
            )

        if not selected_home:
            return [], None, False

        resolved_home_id = str(selected_home.get("id")) if selected_home.get("id") else None
        subscription = selected_home.get("currentSubscription") or {}
        price_info = subscription.get("priceInfo") or {}
        today_raw = price_info.get("today") or []
        tomorrow_raw = price_info.get("tomorrow") or []

        raw_entries = [
            item
            for item in [*today_raw, *tomorrow_raw]
            if isinstance(item, dict) and item.get("startsAt") and item.get("total") is not None
        ]
        if not raw_entries:
            return [], resolved_home_id, False

        parsed_rows: list[tuple[datetime, dict[str, Any]]] = []
        seen_starts: set[datetime] = set()
        for item in raw_entries:
            starts_at = datetime.fromisoformat(str(item["startsAt"]))
            if starts_at in seen_starts:
                continue
            seen_starts.add(starts_at)
            parsed_rows.append((starts_at, item))

        parsed_rows.sort(key=lambda pair: pair[0])

        # Infer actual slot step from consecutive timestamps when available
        step = default_step
        if len(parsed_rows) >= 2:
            diffs = [
                parsed_rows[i + 1][0] - parsed_rows[i][0]
                for i in range(len(parsed_rows) - 1)
                if parsed_rows[i + 1][0] > parsed_rows[i][0]
            ]
            if diffs:
                step = min(diffs)

        slots: list[PriceSlot] = []
        for idx, (starts_at, item) in enumerate(parsed_rows):
            if idx + 1 < len(parsed_rows):
                candidate_end = parsed_rows[idx + 1][0]
                ends_at = (
                    candidate_end
                    if timedelta(0) < (candidate_end - starts_at) <= timedelta(hours=2)
                    else starts_at + step
                )
            else:
                ends_at = starts_at + step

            slots.append(
                PriceSlot(
                    starts_at=starts_at,
                    ends_at=ends_at,
                    total=float(item["total"]),
                    energy=float(item["energy"]) if item.get("energy") is not None else None,
                    tax=float(item["tax"]) if item.get("tax") is not None else None,
                    level=str(item["level"]) if item.get("level") is not None else None,
                )
            )

        has_tomorrow = len(tomorrow_raw) > 0
        return slots, resolved_home_id, has_tomorrow
