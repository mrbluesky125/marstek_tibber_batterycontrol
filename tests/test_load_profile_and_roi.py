"""Unit tests for AdaptiveLoadProfile, ManualOverrideState, and extended ROI/tariff analytics."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.marstek_tibber_batterycontrol.core import (
    AdaptiveLoadProfile,
    ControlAction,
    ControllerConfig,
    ManualOverrideMode,
    ManualOverrideState,
    OptimizationContext,
    PriceSlot,
    SavingsState,
    SavingsTracker,
    SpreadSlotStrategy,
    estimate_hourly_load_w,
)


def test_adaptive_load_profile_learns_weekday_and_weekend_separately() -> None:
    """Weekday and weekend observations are tracked independently and roundtrip via dict."""
    profile = AdaptiveLoadProfile()
    # Monday 2026-06-01 19:00 UTC (weekday = 0): 6 * 10 min = exactly 1.0h in hour 19
    mon = datetime(2026, 6, 1, 19, 0, tzinfo=UTC)
    profile.observe(now=mon, house_load_w=1200.0)
    for step in range(1, 7):
        updated = profile.observe(
            now=mon + timedelta(minutes=step * 10),
            house_load_w=1200.0,
        )
        assert updated is True

    # Pause before jumping to Saturday 2026-06-06 19:00 UTC (weekday = 5)
    profile.pause()
    sat = datetime(2026, 6, 6, 19, 0, tzinfo=UTC)
    profile.observe(now=sat, house_load_w=2400.0)
    for step in range(1, 7):
        profile.observe(now=sat + timedelta(minutes=step * 10), house_load_w=2400.0)

    assert profile.has_learned_data is True
    assert profile.coverage_pct == pytest.approx(round((2.0 / 48.0) * 100.0, 1))
    assert profile.predict_hour_w(hour=19, is_weekend=False, daily_consumption_kwh=10.0) == pytest.approx(1200.0, rel=1e-3)
    assert profile.predict_hour_w(hour=19, is_weekend=True, daily_consumption_kwh=10.0) == pytest.approx(2400.0, rel=1e-3)

    # Unobserved hour falls back exactly to the configured static profile
    expected_h3 = estimate_hourly_load_w(3, 10.0)
    assert profile.predict_hour_w(hour=3, is_weekend=False, daily_consumption_kwh=10.0) == pytest.approx(expected_h3)

    # Roundtrip persistence preserves buckets cleanly
    restored = AdaptiveLoadProfile.from_dict(profile.to_dict())
    assert restored.predict_hour_w(hour=19, is_weekend=False, daily_consumption_kwh=10.0) == pytest.approx(1200.0, rel=1e-3)
    assert restored.predict_hour_w(hour=19, is_weekend=True, daily_consumption_kwh=10.0) == pytest.approx(2400.0, rel=1e-3)
    assert restored.estimated_daily_kwh(is_weekend=True, daily_consumption_kwh=10.0) > restored.estimated_daily_kwh(
        is_weekend=False, daily_consumption_kwh=10.0
    )


def test_adaptive_load_profile_blends_smoothly_and_feeds_optimizer() -> None:
    """Partial observations blend with the prior, and learned forecasts drive DP scheduling."""
    profile = AdaptiveLoadProfile()
    t0 = datetime(2026, 6, 2, 18, 0, tzinfo=UTC)  # Tuesday
    # 30 minutes of observations => 50% confidence blend with prior
    profile.observe(now=t0, house_load_w=2000.0)
    for i in range(1, 4):  # 3 * 10 min = 0.5h
        profile.observe(now=t0 + timedelta(minutes=i * 10), house_load_w=2000.0)

    prior_18 = estimate_hourly_load_w(18, 10.0)
    blended = profile.predict_hour_w(hour=18, is_weekend=False, daily_consumption_kwh=10.0)
    assert blended == pytest.approx(0.5 * prior_18 + 0.5 * 2000.0, rel=1e-2)

    # Build a 24h day where hours 18-20 are expensive and hours 02-04 are cheap
    day_start = datetime(2026, 6, 3, 0, 0, tzinfo=UTC)  # Wednesday
    slots: list[PriceSlot] = []
    for h in range(24):
        s = day_start + timedelta(hours=h)
        price = 0.10 if 2 <= h <= 4 else (0.50 if 18 <= h <= 20 else 0.25)
        slots.append(PriceSlot(starts_at=s, ends_at=s + timedelta(hours=1), total=price))

    # Teach profile a very high evening load (2000 W for 18-20) vs low configured daily_consumption (3 kWh)
    heavy_profile = AdaptiveLoadProfile()
    for h in (18, 19, 20):
        heavy_profile.weekday_avg_w[h] = 2000.0
        heavy_profile.weekday_hours[h] = 2.0

    cfg = ControllerConfig(
        capacity_kwh=5.12,
        daily_consumption_kwh=3.0,  # deliberately small static prior
        min_soc_pct=10.0,
        max_soc_pct=95.0,
        max_charge_power_w=2500.0,
        max_discharge_power_w=1500.0,
        round_trip_efficiency=0.85,
        cycle_cost_eur_kwh=0.02,
        min_profit_margin_eur_kwh=0.01,
    )
    strategy = SpreadSlotStrategy()

    plan_static = strategy.plan(
        now=day_start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.25,
        config=cfg,
        context=OptimizationContext(),
    )
    forecast = heavy_profile.build_forecast_for_slots(slots, daily_consumption_kwh=cfg.daily_consumption_kwh)
    plan_learned = strategy.plan(
        now=day_start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.25,
        config=cfg,
        context=OptimizationContext(load_forecast_w_by_slot=forecast),
    )

    # With learned heavy evening demand, the optimizer charges significantly more energy
    max_soc_static = max(slot.projected_soc_pct for slot in plan_static.slots)
    max_soc_learned = max(slot.projected_soc_pct for slot in plan_learned.slots)
    assert max_soc_learned > max_soc_static + 15.0
    assert plan_learned.expected_profit_eur > plan_static.expected_profit_eur


def test_manual_override_force_modes_soc_bounds_and_auto_reset() -> None:
    """Manual override enforces force modes, SoC safety bounds, controller_enabled, and expiry."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    cfg = ControllerConfig(min_soc_pct=10.0, max_soc_pct=95.0, controller_enabled=True)

    # 1) Force Charge respects max_soc_pct
    ov = ManualOverrideState(
        mode=ManualOverrideMode.FORCE_CHARGE,
        expires_at=now + timedelta(hours=2),
    )
    assert ov.is_active(now) is True
    assert ov.remaining_minutes(now) == pytest.approx(120.0)

    act, reason = ov.resolve_action(
        planned_action=ControlAction.HOLD,
        planned_reason="normal",
        now=now,
        current_soc_pct=50.0,
        config=cfg,
    )
    assert act == ControlAction.CHARGE
    assert "Force Charge" in reason

    act_full, reason_full = ov.resolve_action(
        planned_action=ControlAction.HOLD,
        planned_reason="normal",
        now=now,
        current_soc_pct=95.0,
        config=cfg,
    )
    assert act_full == ControlAction.HOLD
    assert "Max SoC" in reason_full

    # 2) Force Discharge respects min_soc_pct
    ov_dis = ManualOverrideState(mode=ManualOverrideMode.FORCE_DISCHARGE, expires_at=None)
    act_dis, _ = ov_dis.resolve_action(
        planned_action=ControlAction.HOLD,
        planned_reason="normal",
        now=now,
        current_soc_pct=40.0,
        config=cfg,
    )
    assert act_dis == ControlAction.DISCHARGE

    act_empty, reason_empty = ov_dis.resolve_action(
        planned_action=ControlAction.HOLD,
        planned_reason="normal",
        now=now,
        current_soc_pct=10.0,
        config=cfg,
    )
    assert act_empty == ControlAction.HOLD
    assert "Min SoC" in reason_empty

    # 3) Force Hold overrides CHARGE/DISCHARGE
    ov_hold = ManualOverrideState(mode=ManualOverrideMode.FORCE_HOLD, expires_at=None)
    act_hold, _ = ov_hold.resolve_action(
        planned_action=ControlAction.CHARGE,
        planned_reason="cheap",
        now=now,
        current_soc_pct=30.0,
        config=cfg,
    )
    assert act_hold == ControlAction.HOLD

    # 4) Disabled controller always yields IDLE even during manual override
    cfg_off = ControllerConfig(controller_enabled=False)
    act_off, _ = ov.resolve_action(
        planned_action=ControlAction.IDLE,
        planned_reason="disabled",
        now=now,
        current_soc_pct=50.0,
        config=cfg_off,
    )
    assert act_off == ControlAction.IDLE

    # 5) Auto-reset after expiry + serialization roundtrip
    restored = ManualOverrideState.from_dict(ov.to_dict())
    assert restored.mode == ManualOverrideMode.FORCE_CHARGE
    assert restored.expires_at == ov.expires_at
    assert restored.clear_if_expired(now + timedelta(hours=1)) is False
    assert restored.clear_if_expired(now + timedelta(hours=2, seconds=1)) is True
    assert restored.mode == ManualOverrideMode.AUTO
    assert restored.expires_at is None


def test_savings_monthly_yearly_rollovers_effective_price_and_roi() -> None:
    """Verify calendar month/year resets, effective price with/without battery, ROI, and v1.0 migration."""
    tracker = SavingsTracker(
        SavingsState(soc_pct=10.0, avg_stored_price_eur_kwh=0.20, initialized_from_price=True)
    )

    t1 = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)
    tracker.ensure_daily_reset(t1)
    assert tracker.state.first_recorded_at == t1

    # House consumes 10 kWh at 0.40 EUR/kWh; battery discharges 4 kWh stored at 0.20 EUR/kWh -> +0.80 EUR saved
    tracker.record_discharge(ac_discharged_kwh=4.0, price_eur_kwh=0.40)
    tracker.record_grid_comparison(
        house_load_kwh=10.0,
        ac_charged_kwh=0.0,
        ac_discharged_kwh=4.0,
        price_eur_kwh=0.40,
    )
    assert tracker.state.daily_savings_eur == pytest.approx(0.80)
    assert tracker.state.monthly_savings_eur == pytest.approx(0.80)
    assert tracker.state.yearly_savings_eur == pytest.approx(0.80)
    assert tracker.state.total_savings_eur == pytest.approx(0.80)

    # Effective price without battery = 4.00 / 10 = 0.40; with battery = (4.00 - 0.80) / 10 = 0.32 EUR/kWh
    assert tracker.state.effective_price_without_battery_eur_kwh == pytest.approx(0.40)
    assert tracker.state.effective_price_with_battery_eur_kwh == pytest.approx(0.32)
    assert tracker.state.daily_price_without_battery_eur_kwh == pytest.approx(0.40)
    assert tracker.state.daily_price_with_battery_eur_kwh == pytest.approx(0.32)

    # New month (Dec 1): daily & monthly reset, yearly & total stay
    t2 = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
    tracker.ensure_daily_reset(t2)
    assert tracker.state.daily_savings_eur == pytest.approx(0.0)
    assert tracker.state.monthly_savings_eur == pytest.approx(0.0)
    assert tracker.state.yearly_savings_eur == pytest.approx(0.80)
    assert tracker.state.total_savings_eur == pytest.approx(0.80)

    tracker.record_discharge(ac_discharged_kwh=5.0, price_eur_kwh=0.40)  # +1.00 EUR
    assert tracker.state.monthly_savings_eur == pytest.approx(1.00)
    assert tracker.state.yearly_savings_eur == pytest.approx(1.80)
    assert tracker.state.total_savings_eur == pytest.approx(1.80)

    # New year (Jan 1): daily, monthly & yearly reset; total stays
    t3 = datetime(2027, 1, 1, 18, 0, tzinfo=UTC)
    tracker.ensure_daily_reset(t3)
    assert tracker.state.daily_savings_eur == pytest.approx(0.0)
    assert tracker.state.monthly_savings_eur == pytest.approx(0.0)
    assert tracker.state.yearly_savings_eur == pytest.approx(0.0)
    assert tracker.state.total_savings_eur == pytest.approx(1.80)

    # ROI projection after 32 days with 1.80 EUR saved on a 1000 EUR battery
    roi = tracker.state.compute_roi(now=t3, purchase_price_eur=1000.0)
    assert roi["elapsed_days"] == pytest.approx(32.0, abs=0.05)
    expected_annual = round((1.80 / 32.0) * 365.25, 2)
    assert roi["annualized_savings_eur"] == pytest.approx(expected_annual, rel=1e-2)
    assert roi["payback_years"] == pytest.approx(round(1000.0 / expected_annual, 2), rel=1e-2)
    assert roi["roi_progress_pct"] == pytest.approx(0.18)
    assert roi["remaining_eur"] == pytest.approx(998.20)

    # Purchase price 0 disables payback years gracefully
    roi_disabled = tracker.state.compute_roi(now=t3, purchase_price_eur=0.0)
    assert roi_disabled["payback_years"] is None
    assert roi_disabled["roi_progress_pct"] is None

    # Backward-compatible v1.0.0 storage migration (without new fields)
    legacy_payload = {
        "soc_pct": 55.0,
        "avg_stored_price_eur_kwh": 0.22,
        "daily_savings_eur": 0.45,
        "total_savings_eur": 12.30,
        "last_reset_date": "2026-11-30",
    }
    migrated = SavingsState.from_dict(legacy_payload)
    assert migrated.total_savings_eur == pytest.approx(12.30)
    assert migrated.monthly_savings_eur == pytest.approx(0.45)
    assert migrated.yearly_savings_eur == pytest.approx(0.45)
    assert migrated.first_recorded_at is None
