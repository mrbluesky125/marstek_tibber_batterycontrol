"""Unit tests for TibberGraphQLProvider (15-min parsing, hourly fallback, caching, auth)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.marstek_tibber_batterycontrol.providers.base import (
    PriceProviderAuthError,
)
from custom_components.marstek_tibber_batterycontrol.providers.tibber import (
    TibberGraphQLProvider,
)


class _FakeResponse:
    def __init__(self, status: int, payload: Any, text: str = "") -> None:
        self.status = status
        self._payload = payload
        self._text = text

    async def json(self, **kwargs: Any) -> Any:
        return self._payload

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _FakeSession:
    def __init__(self, responder: Any) -> None:
        self._responder = responder
        self.calls: list[dict[str, Any]] = []

    def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
    ) -> _FakeResponse:
        self.calls.append({"url": url, "json": json, "headers": headers})
        return self._responder(url, json, headers)


def test_quarter_hourly_parsing_and_caching() -> None:
    """Provider parses QUARTER_HOURLY slots accurately and serves subsequent calls from cache."""
    base = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    today_rows = [
        {
            "total": 0.20 + i * 0.01,
            "energy": 0.12,
            "tax": 0.08,
            "startsAt": (base + timedelta(minutes=15 * i)).isoformat(),
            "level": "NORMAL",
        }
        for i in range(4)
    ]
    tomorrow_rows = [
        {
            "total": 0.15,
            "energy": 0.07,
            "tax": 0.08,
            "startsAt": (base + timedelta(days=1)).isoformat(),
            "level": "CHEAP",
        }
    ]

    def responder(_url: str, _body: Any, _headers: Any) -> _FakeResponse:
        return _FakeResponse(
            200,
            {
                "data": {
                    "viewer": {
                        "homes": [
                            {
                                "id": "home-1",
                                "currentSubscription": {
                                    "priceInfo": {
                                        "today": today_rows,
                                        "tomorrow": tomorrow_rows,
                                    }
                                },
                            }
                        ]
                    }
                }
            },
        )

    session = _FakeSession(responder)
    provider = TibberGraphQLProvider(access_token="secret-token", session=session)

    async def _run() -> None:
        slots1 = await provider.async_get_prices(home_id="home-1", now=base)
        assert len(slots1) == 5
        assert slots1[0].duration_hours == pytest.approx(0.25)
        assert slots1[0].total == pytest.approx(0.20)
        assert provider.last_resolution == "QUARTER_HOURLY"
        assert len(session.calls) == 1

        # Second call within cache TTL must NOT hit network
        slots2 = await provider.async_get_prices(
            home_id="home-1", now=base + timedelta(minutes=10)
        )
        assert len(slots2) == 5
        assert len(session.calls) == 1

        # Force refresh hits network again
        await provider.async_get_prices(
            home_id="home-1", now=base + timedelta(minutes=10), force_refresh=True
        )
        assert len(session.calls) == 2

    asyncio.run(_run())


def test_fallback_from_quarter_hourly_to_hourly() -> None:
    """If QUARTER_HOURLY returns a GraphQL error, provider transparently falls back to HOURLY."""
    base = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)

    def responder(_url: str, body: dict[str, Any], _headers: Any) -> _FakeResponse:
        query = body["query"]
        if "QUARTER_HOURLY" in query:
            return _FakeResponse(
                200,
                {"errors": [{"message": "Unknown enum value QUARTER_HOURLY"}]},
            )
        return _FakeResponse(
            200,
            {
                "data": {
                    "viewer": {
                        "homes": [
                            {
                                "id": "home-1",
                                "currentSubscription": {
                                    "priceInfo": {
                                        "today": [
                                            {
                                                "total": 0.28,
                                                "energy": 0.18,
                                                "tax": 0.10,
                                                "startsAt": base.isoformat(),
                                                "level": "NORMAL",
                                            },
                                            {
                                                "total": 0.31,
                                                "energy": 0.21,
                                                "tax": 0.10,
                                                "startsAt": (base + timedelta(hours=1)).isoformat(),
                                                "level": "EXPENSIVE",
                                            },
                                        ],
                                        "tomorrow": [],
                                    }
                                },
                            }
                        ]
                    }
                }
            },
        )

    session = _FakeSession(responder)
    provider = TibberGraphQLProvider(access_token="token", session=session)

    slots = asyncio.run(provider.async_get_prices(home_id="home-1", now=base))
    assert len(slots) == 2
    assert slots[0].duration_hours == pytest.approx(1.0)
    assert provider.last_resolution == "HOURLY"
    assert len(session.calls) == 2


def test_invalid_token_raises_auth_error_and_homes_list() -> None:
    """HTTP 401 raises PriceProviderAuthError; valid homes query returns PriceHome list."""
    bad_session = _FakeSession(lambda *_args: _FakeResponse(401, {}, "Unauthorized"))
    bad_provider = TibberGraphQLProvider(access_token="bad", session=bad_session)
    with pytest.raises(PriceProviderAuthError):
        asyncio.run(bad_provider.async_get_homes())

    good_session = _FakeSession(
        lambda *_args: _FakeResponse(
            200,
            {
                "data": {
                    "viewer": {
                        "homes": [
                            {
                                "id": "abc-123",
                                "appNickname": "Zuhause",
                                "address": {"address1": "Musterstr. 1", "city": "Berlin"},
                                "currentSubscription": {"status": "running"},
                            }
                        ]
                    }
                }
            },
        )
    )
    good_provider = TibberGraphQLProvider(access_token="good", session=good_session)
    homes = asyncio.run(good_provider.async_get_homes())
    assert len(homes) == 1
    assert homes[0].home_id == "abc-123"
    assert homes[0].name == "Zuhause"
    assert homes[0].has_active_subscription is True


def test_stale_cache_fallback_on_temporary_network_error() -> None:
    """If refresh fails transiently after cache expiry, stale cached prices are returned."""
    base = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    fail_now = {"flag": False}

    def responder(_url: str, _body: Any, _headers: Any) -> _FakeResponse:
        if fail_now["flag"]:
            return _FakeResponse(503, {}, "Service Unavailable")
        return _FakeResponse(
            200,
            {
                "data": {
                    "viewer": {
                        "homes": [
                            {
                                "id": "h1",
                                "currentSubscription": {
                                    "priceInfo": {
                                        "today": [
                                            {
                                                "total": 0.25,
                                                "startsAt": base.isoformat(),
                                            }
                                        ],
                                        "tomorrow": [],
                                    }
                                },
                            }
                        ]
                    }
                }
            },
        )

    provider = TibberGraphQLProvider(
        access_token="tok", session=_FakeSession(responder), cache_ttl_seconds=60
    )

    async def _run() -> None:
        first = await provider.async_get_prices(home_id="h1", now=base)
        assert len(first) == 1
        fail_now["flag"] = True
        # Cache expired (force_refresh), API returns 503 -> must return stale cache
        fallback = await provider.async_get_prices(
            home_id="h1", now=base + timedelta(minutes=5), force_refresh=True
        )
        assert len(fallback) == 1
        assert fallback[0].total == pytest.approx(0.25)

    asyncio.run(_run())
