"""Lightweight per-channel communication telemetry (packets, rates, latency & errors)."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class ChannelMetricsSnapshot:
    """Immutable point-in-time communication statistics for a single I/O channel."""

    tx_count: int = 0
    rx_count: int = 0
    tx_bytes: int = 0
    rx_bytes: int = 0
    timeouts: int = 0
    retries: int = 0
    errors: int = 0
    skipped: int = 0
    ignored: int = 0
    tx_per_min: float = 0.0
    rx_per_min: float = 0.0
    total_per_min: float = 0.0
    success_rate_pct: float | None = None
    avg_latency_ms: float | None = None
    last_latency_ms: float | None = None
    last_activity_at: datetime | None = None
    methods: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def total_packets(self) -> int:
        """Return total bidirectional packet/message count (TX + RX)."""
        return self.tx_count + self.rx_count

    def to_dict(self) -> dict[str, Any]:
        """Serialize metrics cleanly for Home Assistant diagnostic sensor attributes."""
        return {
            "tx_packets": self.tx_count,
            "rx_packets": self.rx_count,
            "total_packets": self.total_packets,
            "tx_bytes": self.tx_bytes,
            "rx_bytes": self.rx_bytes,
            "tx_per_min": self.tx_per_min,
            "rx_per_min": self.rx_per_min,
            "total_per_min": self.total_per_min,
            "timeouts": self.timeouts,
            "retries": self.retries,
            "errors": self.errors,
            "skipped": self.skipped,
            "ignored": self.ignored,
            "success_rate_pct": self.success_rate_pct,
            "avg_latency_ms": self.avg_latency_ms,
            "last_latency_ms": self.last_latency_ms,
            "last_activity_at": (
                self.last_activity_at.isoformat() if self.last_activity_at else None
            ),
            "methods": {k: dict(v) for k, v in self.methods.items()},
        }


class ChannelMetricsTracker:
    """Tracks packet/request counts, rolling 5-min rates, latencies and error totals.

    Designed to have near-zero overhead on hot UDP/HTTP paths and bounded memory
    (rolling timestamp deques pruned to ``window_s`` and max 50 latency samples).
    """

    def __init__(
        self,
        *,
        window_s: float = 300.0,
        min_rate_window_s: float = 60.0,
        latency_samples: int = 50,
        monotonic_fn: Callable[[], float] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        """Initialize the channel metrics tracker."""
        self._window_s = max(10.0, float(window_s))
        self._min_rate_window_s = max(1.0, min(self._window_s, float(min_rate_window_s)))
        self._monotonic = monotonic_fn or time.monotonic
        self._now = now_fn or (lambda: datetime.now(UTC))
        self._started_monotonic = self._monotonic()

        self._tx_count = 0
        self._rx_count = 0
        self._tx_bytes = 0
        self._rx_bytes = 0
        self._timeouts = 0
        self._retries = 0
        self._errors = 0
        self._skipped = 0
        self._ignored = 0

        self._tx_times: deque[float] = deque()
        self._rx_times: deque[float] = deque()
        self._latencies_ms: deque[float] = deque(maxlen=max(1, int(latency_samples)))
        self._last_latency_ms: float | None = None
        self._last_activity_at: datetime | None = None
        self._methods: dict[str, dict[str, int]] = {}

    def _method_bucket(self, method: str) -> dict[str, int]:
        bucket = self._methods.get(method)
        if bucket is None:
            bucket = {
                "tx": 0,
                "rx": 0,
                "timeouts": 0,
                "retries": 0,
                "errors": 0,
                "skipped": 0,
            }
            self._methods[method] = bucket
        return bucket

    def _prune(self, now_mono: float) -> None:
        cutoff = now_mono - self._window_s
        while self._tx_times and self._tx_times[0] < cutoff:
            self._tx_times.popleft()
        while self._rx_times and self._rx_times[0] < cutoff:
            self._rx_times.popleft()

    def record_tx(self, *, method: str | None = None, nbytes: int = 0) -> None:
        """Record an outgoing packet or request."""
        now_mono = self._monotonic()
        self._tx_count += 1
        self._tx_bytes += max(0, int(nbytes))
        self._tx_times.append(now_mono)
        self._last_activity_at = self._now()
        if method:
            self._method_bucket(method)["tx"] += 1
        self._prune(now_mono)

    def record_rx(
        self,
        *,
        method: str | None = None,
        nbytes: int = 0,
        latency_ms: float | None = None,
    ) -> None:
        """Record an incoming packet or successful response."""
        now_mono = self._monotonic()
        self._rx_count += 1
        self._rx_bytes += max(0, int(nbytes))
        self._rx_times.append(now_mono)
        self._last_activity_at = self._now()
        if latency_ms is not None and latency_ms >= 0.0:
            rounded = round(float(latency_ms), 2)
            self._latencies_ms.append(rounded)
            self._last_latency_ms = rounded
        if method:
            self._method_bucket(method)["rx"] += 1
        self._prune(now_mono)

    def record_timeout(self, *, method: str | None = None) -> None:
        """Record a request/packet timeout."""
        self._timeouts += 1
        if method:
            self._method_bucket(method)["timeouts"] += 1

    def record_retry(self, *, method: str | None = None) -> None:
        """Record an automatic retry attempt."""
        self._retries += 1
        if method:
            self._method_bucket(method)["retries"] += 1

    def record_error(self, *, method: str | None = None) -> None:
        """Record a transport, HTTP, RPC, or parse error."""
        self._errors += 1
        if method:
            self._method_bucket(method)["errors"] += 1

    def record_skipped(self, *, method: str | None = None) -> None:
        """Record a deduplicated write, coalesced poll, or cache hit."""
        self._skipped += 1
        if method:
            self._method_bucket(method)["skipped"] += 1

    def record_ignored(self, *, nbytes: int = 0) -> None:
        """Record an ignored or malformed incoming packet."""
        self._ignored += 1
        self._rx_bytes += max(0, int(nbytes))

    def snapshot(self) -> ChannelMetricsSnapshot:
        """Return an immutable metrics snapshot with up-to-date rolling per-minute rates."""
        now_mono = self._monotonic()
        self._prune(now_mono)

        elapsed = max(self._min_rate_window_s, now_mono - self._started_monotonic)
        effective_window_s = min(self._window_s, elapsed)
        scale = 60.0 / effective_window_s

        tx_per_min = round(len(self._tx_times) * scale, 2)
        rx_per_min = round(len(self._rx_times) * scale, 2)
        total_per_min = round((len(self._tx_times) + len(self._rx_times)) * scale, 2)

        success_rate_pct: float | None = None
        if self._tx_count > 0:
            # Cap at 100.0% in case a server channel receives unsolicited packets
            pct = (self._rx_count / self._tx_count) * 100.0
            success_rate_pct = round(min(100.0, max(0.0, pct)), 1)

        avg_latency_ms = (
            round(sum(self._latencies_ms) / len(self._latencies_ms), 1)
            if self._latencies_ms
            else None
        )

        return ChannelMetricsSnapshot(
            tx_count=self._tx_count,
            rx_count=self._rx_count,
            tx_bytes=self._tx_bytes,
            rx_bytes=self._rx_bytes,
            timeouts=self._timeouts,
            retries=self._retries,
            errors=self._errors,
            skipped=self._skipped,
            ignored=self._ignored,
            tx_per_min=tx_per_min,
            rx_per_min=rx_per_min,
            total_per_min=total_per_min,
            success_rate_pct=success_rate_pct,
            avg_latency_ms=avg_latency_ms,
            last_latency_ms=self._last_latency_ms,
            last_activity_at=self._last_activity_at,
            methods={k: dict(v) for k, v in self._methods.items()},
        )
