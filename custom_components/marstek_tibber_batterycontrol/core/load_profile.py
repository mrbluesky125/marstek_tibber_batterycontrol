"""Self-learning 24h household load profile (weekday vs. weekend).

Learns actual household consumption patterns from real measured grid & battery
power readings and blends them smoothly with the configured daily-consumption
prior so the DP optimizer gets increasingly accurate hourly load forecasts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .models import PriceSlot
from .optimizer import estimate_hourly_load_w

# Rolling history window (in hours of observations per specific hour-of-day bucket)
# 10 weekday samples ≈ 2 weeks of Mon–Fri; 4 weekend samples ≈ 2 weeks of Sat–Sun.
_WEEKDAY_WINDOW_HOURS = 10.0
_WEEKEND_WINDOW_HOURS = 4.0
# Hours of observation required in a bucket before fully trusting the learned average
_FULL_CONFIDENCE_HOURS = 1.0
# Ignore extreme outlier spikes (e.g. sensor glitches) above 20 kW
_MAX_PLAUSIBLE_HOUSE_LOAD_W = 20000.0
# Cap single observation step to prevent HA restart gaps skewing a bucket
_MAX_SAMPLE_DT_HOURS = 0.25


@dataclass(slots=True)
class AdaptiveLoadProfile:
    """Persistent 2x24h household load profile separated by weekday vs. weekend."""

    weekday_avg_w: list[float] = field(default_factory=lambda: [0.0] * 24)
    weekday_hours: list[float] = field(default_factory=lambda: [0.0] * 24)
    weekend_avg_w: list[float] = field(default_factory=lambda: [0.0] * 24)
    weekend_hours: list[float] = field(default_factory=lambda: [0.0] * 24)
    last_observed: datetime | None = None

    def observe(
        self,
        *,
        now: datetime,
        house_load_w: float | None,
    ) -> bool:
        """Record a measured household load reading (Watts) for the elapsed interval.

        Returns True when a bucket was updated.
        """
        if house_load_w is None:
            self.last_observed = now
            return False

        clamped_w = max(0.0, min(_MAX_PLAUSIBLE_HOUSE_LOAD_W, float(house_load_w)))
        prev_ts = self.last_observed
        self.last_observed = now

        if prev_ts is None:
            return False

        dt_seconds = (now - prev_ts).total_seconds()
        if dt_seconds <= 0.0:
            return False

        dt_hours = min(dt_seconds / 3600.0, _MAX_SAMPLE_DT_HOURS)
        sample_ts = now - timedelta(seconds=(dt_hours * 3600.0) / 2.0)
        is_weekend = sample_ts.weekday() >= 5
        hour = sample_ts.hour % 24

        avg_arr = self.weekend_avg_w if is_weekend else self.weekday_avg_w
        hrs_arr = self.weekend_hours if is_weekend else self.weekday_hours
        window_h = _WEEKEND_WINDOW_HOURS if is_weekend else _WEEKDAY_WINDOW_HOURS

        prev_h = max(0.0, float(hrs_arr[hour]))
        new_h = min(window_h, prev_h + dt_hours)
        keep_h = max(0.0, new_h - dt_hours)

        avg_arr[hour] = (avg_arr[hour] * keep_h + clamped_w * dt_hours) / new_h
        hrs_arr[hour] = new_h
        return True

    def pause(self) -> None:
        """Clear observation timestamp anchor so reconnect gaps do not skew averages."""
        self.last_observed = None

    def predict_hour_w(
        self,
        *,
        hour: int,
        is_weekend: bool,
        daily_consumption_kwh: float,
    ) -> float:
        """Predict household load (W) for a given hour, blending learned data with prior."""
        h = hour % 24
        prior_w = estimate_hourly_load_w(h, daily_consumption_kwh)

        avg_arr = self.weekend_avg_w if is_weekend else self.weekday_avg_w
        hrs_arr = self.weekend_hours if is_weekend else self.weekday_hours
        obs_h = max(0.0, float(hrs_arr[h]))
        if obs_h <= 1e-6:
            return prior_w

        confidence = min(1.0, obs_h / _FULL_CONFIDENCE_HOURS)
        return (1.0 - confidence) * prior_w + confidence * float(avg_arr[h])

    def build_forecast_for_slots(
        self,
        slots: list[PriceSlot],
        *,
        daily_consumption_kwh: float,
    ) -> dict[datetime, float]:
        """Build ``load_forecast_w_by_slot`` for ``SpreadSlotStrategy``."""
        return {
            slot.starts_at: round(
                self.predict_hour_w(
                    hour=slot.starts_at.hour,
                    is_weekend=slot.starts_at.weekday() >= 5,
                    daily_consumption_kwh=daily_consumption_kwh,
                ),
                1,
            )
            for slot in slots
        }

    def estimated_daily_kwh(
        self,
        *,
        is_weekend: bool,
        daily_consumption_kwh: float,
    ) -> float:
        """Return total predicted 24h consumption (kWh) for weekday or weekend."""
        total_wh = sum(
            self.predict_hour_w(
                hour=h,
                is_weekend=is_weekend,
                daily_consumption_kwh=daily_consumption_kwh,
            )
            for h in range(24)
        )
        return round(total_wh / 1000.0, 2)

    @property
    def coverage_pct(self) -> float:
        """Return learning coverage percentage (0..100%) across all 48 weekday/weekend buckets."""
        total_conf = sum(min(1.0, max(0.0, h) / _FULL_CONFIDENCE_HOURS) for h in self.weekday_hours)
        total_conf += sum(min(1.0, max(0.0, h) / _FULL_CONFIDENCE_HOURS) for h in self.weekend_hours)
        return round((total_conf / 48.0) * 100.0, 1)

    @property
    def has_learned_data(self) -> bool:
        """Return True once at least one bucket has collected real measurements."""
        return any(h > 1e-6 for h in self.weekday_hours) or any(
            h > 1e-6 for h in self.weekend_hours
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize profile cleanly for persistent HA storage."""
        return {
            "weekday_avg_w": [round(v, 2) for v in self.weekday_avg_w],
            "weekday_hours": [round(v, 4) for v in self.weekday_hours],
            "weekend_avg_w": [round(v, 2) for v in self.weekend_avg_w],
            "weekend_hours": [round(v, 4) for v in self.weekend_hours],
            "last_observed": self.last_observed.isoformat() if self.last_observed else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AdaptiveLoadProfile:
        """Restore a profile from persisted HA storage safely."""

        def _restore_24(raw: Any) -> list[float]:
            if isinstance(raw, list) and len(raw) == 24:
                return [max(0.0, float(x)) for x in raw]
            return [0.0] * 24

        last_obs_raw = data.get("last_observed")
        last_obs = (
            datetime.fromisoformat(last_obs_raw)
            if isinstance(last_obs_raw, str)
            else None
        )
        return cls(
            weekday_avg_w=_restore_24(data.get("weekday_avg_w")),
            weekday_hours=_restore_24(data.get("weekday_hours")),
            weekend_avg_w=_restore_24(data.get("weekend_avg_w")),
            weekend_hours=_restore_24(data.get("weekend_hours")),
            last_observed=last_obs,
        )
