"""Unit tests for the causal 1D-DP SpreadSlotStrategy optimizer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.marstek_tibber_batterycontrol.core.models import (
    ControlAction,
    ControllerConfig,
    OptimizationContext,
    PriceSlot,
)
from custom_components.marstek_tibber_batterycontrol.core.optimizer import (
    SpreadSlotStrategy,
    estimate_hourly_load_w,
)


def _make_slots(
    start: datetime,
    hourly_prices: list[float],
    *,
    minutes_per_slot: int = 15,
) -> list[PriceSlot]:
    """Expand hourly prices into quarter-hourly (or custom) PriceSlot objects."""
    slots: list[PriceSlot] = []
    per_hour = 60 // minutes_per_slot
    current = start
    delta = timedelta(minutes=minutes_per_slot)
    for price in hourly_prices:
        for _ in range(per_hour):
            slots.append(
                PriceSlot(
                    starts_at=current,
                    ends_at=current + delta,
                    total=price,
                )
            )
            current += delta
    return slots


def test_high_spread_charges_cheap_and_discharges_expensive() -> None:
    """With a profitable spread, optimizer must charge in cheap slots and discharge later."""
    start = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    # Break-even for 0.14 EUR/kWh at 80% eff + 0.04 cycle + 0.01 margin = 0.225 EUR/kWh.
    # Medium slots at 0.22 are below break-even; peak slots at 0.42 are strongly profitable.
    hourly = [0.14] * 4 + [0.22] * 12 + [0.42] * 6 + [0.21] * 2
    slots = _make_slots(start, hourly)

    strategy = SpreadSlotStrategy()
    cfg = ControllerConfig(
        capacity_kwh=5.12,
        min_soc_pct=10.0,
        max_soc_pct=95.0,
        max_charge_power_w=2500.0,
        max_discharge_power_w=800.0,
        assumed_discharge_load_w=500.0,
        round_trip_efficiency=0.80,
        cycle_cost_eur_kwh=0.04,
        min_profit_margin_eur_kwh=0.01,
    )

    plan = strategy.plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=cfg,
    )

    charge_slots = [s for s in plan.slots if s.action == ControlAction.CHARGE]
    discharge_slots = [s for s in plan.slots if s.action == ControlAction.DISCHARGE]

    assert len(charge_slots) > 0
    assert len(discharge_slots) > 0
    assert plan.expected_profit_eur > 0.0
    # All charges happen in the 0.14 window, all discharges in the 0.42 window
    assert all(s.price_eur_kwh == pytest.approx(0.14) for s in charge_slots)
    assert all(s.price_eur_kwh == pytest.approx(0.42) for s in discharge_slots)
    # Strictly causal: first charge occurs strictly before first discharge
    assert charge_slots[0].starts_at < discharge_slots[0].starts_at

    # Contiguous future windows for Markdown / ApexCharts overview
    assert len(plan.windows) == 2
    assert plan.windows[0].action == ControlAction.CHARGE
    assert plan.windows[1].action == ControlAction.DISCHARGE
    assert plan.windows[0].ends_at <= plan.windows[1].starts_at

    # Chart serialization provides separate positive charge/discharge bars & action codes
    chg_chart = charge_slots[0].to_chart_dict()
    dis_chart = discharge_slots[0].to_chart_dict()
    assert chg_chart["charge_power_w"] > 0 and chg_chart["discharge_power_w"] == 0
    assert chg_chart["action_code"] == 1
    assert dis_chart["discharge_power_w"] > 0 and dis_chart["charge_power_w"] == 0
    assert dis_chart["action_code"] == -1


def test_flat_spread_below_break_even_holds_without_cycling() -> None:
    """When price spread does not cover efficiency loss + cycle cost, stay in HOLD."""
    start = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    # Break-even from 0.24 with eta=0.80 + 0.04 cycle + 0.01 margin = 0.35 EUR/kWh
    # Peak is only 0.30 -> unprofitable!
    hourly = [0.24] * 6 + [0.27] * 10 + [0.30] * 6 + [0.26] * 2
    slots = _make_slots(start, hourly)

    plan = SpreadSlotStrategy().plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=ControllerConfig(),
    )

    assert plan.current_action == ControlAction.HOLD
    assert all(s.action == ControlAction.HOLD for s in plan.slots)
    assert plan.expected_profit_eur == pytest.approx(0.0, abs=1e-6)
    assert plan.daily_spread_eur_kwh == pytest.approx(0.06, abs=1e-6)
    assert plan.break_even_discharge_price_eur_kwh == pytest.approx(0.35, abs=1e-4)


def test_causality_empty_battery_does_not_charge_after_only_peak() -> None:
    """If the expensive window is in the morning and cheap window is at night with empty battery, do nothing."""
    start = datetime(2026, 12, 7, 6, 0, tzinfo=UTC)
    # 06-10 expensive (0.45), 10-20 normal (0.25), 20-24 cheap (0.12)
    hourly = [0.45] * 4 + [0.25] * 10 + [0.12] * 4
    slots = _make_slots(start, hourly)

    plan = SpreadSlotStrategy().plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=ControllerConfig(min_soc_pct=10.0),
    )

    # Empty at 06:00 -> cannot discharge; no peak after 20:00 -> should not charge speculatively
    assert all(s.action == ControlAction.HOLD for s in plan.slots)


def test_existing_stored_energy_is_not_discharged_at_a_loss() -> None:
    """Already-stored battery energy must be held when remaining prices are below its purchase cost."""
    start = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    # All remaining slots are 0.24 - 0.28, while stored energy effectively cost 0.30 EUR/kWh
    hourly = [0.24] * 4 + [0.28] * 4 + [0.25] * 4
    slots = _make_slots(start, hourly)

    plan = SpreadSlotStrategy().plan(
        now=start,
        prices=slots,
        current_soc_pct=70.0,
        stored_energy_price_eur_kwh=0.30,
        config=ControllerConfig(
            min_soc_pct=10.0,
            cycle_cost_eur_kwh=0.04,
            min_profit_margin_eur_kwh=0.01,
        ),
    )

    assert all(s.action == ControlAction.HOLD for s in plan.slots)
    assert plan.break_even_discharge_price_eur_kwh == pytest.approx(0.35, abs=1e-4)


def test_negative_prices_trigger_charging_even_without_later_peak() -> None:
    """Negative electricity prices should immediately trigger charging up to max_soc."""
    start = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    hourly = [-0.08] * 3 + [0.15] * 5
    slots = _make_slots(start, hourly)

    plan = SpreadSlotStrategy().plan(
        now=start,
        prices=slots,
        current_soc_pct=15.0,
        stored_energy_price_eur_kwh=0.25,
        config=ControllerConfig(max_soc_pct=95.0),
    )

    assert plan.current_action == ControlAction.CHARGE
    charge_slots = [s for s in plan.slots if s.action == ControlAction.CHARGE]
    assert len(charge_slots) > 0
    assert all(s.price_eur_kwh < 0 for s in charge_slots)
    # Projected SoC reaches near max_soc
    assert max(s.projected_soc_pct for s in plan.slots) >= 94.0


def test_double_daily_cycle_exploits_both_night_and_midday_dips() -> None:
    """DP should discover two profitable cycles when both night and midday dips are deep."""
    start = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    # 00-03 cheap (0.10), 06-10 peak (0.42), 12-15 solar dip (0.08), 18-22 evening peak (0.45)
    hourly = (
        [0.10] * 3
        + [0.25] * 3
        + [0.42] * 4
        + [0.25] * 2
        + [0.08] * 3
        + [0.25] * 3
        + [0.45] * 4
        + [0.25] * 2
    )
    slots = _make_slots(start, hourly)

    plan = SpreadSlotStrategy().plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.25,
        config=ControllerConfig(
            assumed_discharge_load_w=800.0,
            max_discharge_power_w=800.0,
            max_charge_power_w=2500.0,
        ),
    )

    morning_charges = [
        s for s in plan.slots if s.action == ControlAction.CHARGE and s.starts_at.hour < 6
    ]
    midday_charges = [
        s for s in plan.slots if s.action == ControlAction.CHARGE and 12 <= s.starts_at.hour < 15
    ]
    morning_discharges = [
        s for s in plan.slots if s.action == ControlAction.DISCHARGE and 6 <= s.starts_at.hour < 10
    ]
    evening_discharges = [
        s for s in plan.slots if s.action == ControlAction.DISCHARGE and 18 <= s.starts_at.hour < 22
    ]

    assert morning_charges and morning_discharges
    assert midday_charges and evening_discharges


def test_disabled_controller_returns_idle() -> None:
    """When controller_enabled is False, planner immediately returns IDLE."""
    start = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    slots = _make_slots(start, [0.10, 0.45])
    plan = SpreadSlotStrategy().plan(
        now=start,
        prices=slots,
        current_soc_pct=20.0,
        stored_energy_price_eur_kwh=0.25,
        config=ControllerConfig(controller_enabled=False),
    )
    assert plan.current_action == ControlAction.IDLE
    assert plan.slots == []


def test_hourly_load_profile_integrates_exactly_to_daily_consumption() -> None:
    """The 24h household load profile must integrate to exactly daily_consumption_kwh."""
    for daily_kwh in (4.0, 10.0, 22.5):
        total_wh = sum(estimate_hourly_load_w(h, daily_kwh) for h in range(24))
        assert total_wh == pytest.approx(daily_kwh * 1000.0, rel=1e-6)
    # Evening peak (19:00) must be substantially higher than night base load (02:00)
    assert estimate_hourly_load_w(19, 10.0) > estimate_hourly_load_w(2, 10.0) * 2.5


def test_daily_consumption_and_battery_capacity_scale_charge_amount() -> None:
    """Low daily consumption avoids overcharging; larger battery stores more when demand is high."""
    start = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    # 00-04 cheap (0.12), 04-17 neutral (0.20), 17-22 expensive (0.45), 22-24 neutral (0.20)
    hourly = [0.12] * 4 + [0.20] * 13 + [0.45] * 5 + [0.20] * 2
    slots = _make_slots(start, hourly)
    strategy = SpreadSlotStrategy()

    # Very low household consumption (3 kWh/day): evening 5h uses only ~1.0 kWh -> don't fill 5.12 kWh to 95%
    plan_low = strategy.plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=ControllerConfig(capacity_kwh=5.12, daily_consumption_kwh=3.0),
    )
    # High household consumption (18 kWh/day): evening 5h easily drains full 5.12 kWh battery
    plan_high = strategy.plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=ControllerConfig(capacity_kwh=5.12, daily_consumption_kwh=18.0),
    )
    # Larger battery (10.24 kWh, 2x Venus E3) with high consumption & 2000 W discharge yields higher profit
    plan_big_bat = strategy.plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=ControllerConfig(
            capacity_kwh=10.24,
            daily_consumption_kwh=25.0,
            max_discharge_power_w=2000.0,
        ),
    )
    plan_small_bat = strategy.plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=ControllerConfig(
            capacity_kwh=2.56,
            daily_consumption_kwh=25.0,
            max_discharge_power_w=2000.0,
        ),
    )

    peak_soc_low = max(s.projected_soc_pct for s in plan_low.slots)
    peak_soc_high = max(s.projected_soc_pct for s in plan_high.slots)
    assert peak_soc_low < peak_soc_high
    assert peak_soc_low < 65.0
    assert peak_soc_high >= 85.0
    assert plan_big_bat.expected_profit_eur > plan_small_bat.expected_profit_eur * 2.0


def test_max_two_charge_cycles_per_day_caps_three_profitable_valleys() -> None:
    """Even with 3 deep profitable valleys in one day, optimizer enforces <= 2 charge cycles/day."""
    start = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    # Three distinct profitable charge->discharge waves in a single 24h day:
    # Wave 1: 00-02 (0.10) -> 04-07 (0.44)
    # Wave 2: 08-10 (0.12) -> 12-15 (0.38)   <-- smallest spread of the three
    # Wave 3: 16-18 (0.09) -> 20-23 (0.48)
    hourly = (
        [0.10] * 2
        + [0.22] * 2
        + [0.44] * 3
        + [0.22] * 1
        + [0.12] * 2
        + [0.22] * 2
        + [0.38] * 3
        + [0.22] * 1
        + [0.09] * 2
        + [0.22] * 2
        + [0.48] * 3
        + [0.22] * 1
    )
    assert len(hourly) == 24
    slots = _make_slots(start, hourly)

    cfg_cap2 = ControllerConfig(
        capacity_kwh=5.12,
        daily_consumption_kwh=24.0,
        max_discharge_power_w=1500.0,
        max_charge_cycles_per_day=2,
    )
    cfg_cap3 = ControllerConfig(
        capacity_kwh=5.12,
        daily_consumption_kwh=24.0,
        max_discharge_power_w=1500.0,
        max_charge_cycles_per_day=3,
    )

    plan_cap2 = SpreadSlotStrategy().plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=cfg_cap2,
    )
    plan_cap3 = SpreadSlotStrategy().plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=cfg_cap3,
    )

    charge_windows_2 = [w for w in plan_cap2.windows if w.action == ControlAction.CHARGE]
    charge_windows_3 = [w for w in plan_cap3.windows if w.action == ControlAction.CHARGE]

    assert len(charge_windows_2) == 2
    assert plan_cap2.planned_charge_cycles_today == 2
    # With cap=3 all 3 valleys are exploited; with cap=2 the least profitable middle valley is skipped
    assert len(charge_windows_3) == 3
    assert all(w.starts_at.hour != 8 for w in charge_windows_2)


def test_cycle_budget_already_exhausted_today_blocks_today_but_allows_tomorrow() -> None:
    """Once 2 cycles were used today, no new charge starts today, while tomorrow resets to 0."""
    # 16:00 today through 24:00 tomorrow (32 hours)
    start = datetime(2026, 12, 7, 16, 0, tzinfo=UTC)
    today_rest = [0.08] * 2 + [0.45] * 4 + [0.20] * 2  # 16-24 today (very profitable!)
    tomorrow = [0.10] * 4 + [0.20] * 12 + [0.45] * 6 + [0.20] * 2
    slots = _make_slots(start, today_rest + tomorrow)

    cfg = ControllerConfig(
        capacity_kwh=5.12,
        daily_consumption_kwh=14.0,
        max_charge_cycles_per_day=2,
    )

    # Case 1: 2 cycles already finished today (currently_charging=False) -> NO charging today!
    plan_blocked = SpreadSlotStrategy().plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=cfg,
        context=OptimizationContext(charge_cycles_used_today=2, currently_charging=False),
    )
    today_charges = [
        s for s in plan_blocked.slots
        if s.action == ControlAction.CHARGE and s.starts_at.date() == start.date()
    ]
    tomorrow_charges = [
        s for s in plan_blocked.slots
        if s.action == ControlAction.CHARGE and s.starts_at.date() > start.date()
    ]
    assert len(today_charges) == 0
    assert len(tomorrow_charges) > 0

    # Case 2: 2nd cycle is currently IN PROGRESS (currently_charging=True) -> allowed to finish!
    plan_continue = SpreadSlotStrategy().plan(
        now=start,
        prices=slots,
        current_soc_pct=30.0,
        stored_energy_price_eur_kwh=0.30,
        config=cfg,
        context=OptimizationContext(charge_cycles_used_today=2, currently_charging=True),
    )
    assert plan_continue.current_action == ControlAction.CHARGE
    assert plan_continue.planned_charge_cycles_today == 2
