"""Unit & 24h integration tests for BatterySimulator and SavingsTracker."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.marstek_tibber_batterycontrol.core.models import (
    ControlAction,
    ControllerConfig,
    PriceSlot,
    SavingsState,
)
from custom_components.marstek_tibber_batterycontrol.core.optimizer import (
    SpreadSlotStrategy,
)
from custom_components.marstek_tibber_batterycontrol.core.savings import SavingsTracker
from custom_components.marstek_tibber_batterycontrol.core.simulator import BatterySimulator


def test_exact_round_trip_savings_accounting() -> None:
    """Charging 1.0 kWh at 0.20 EUR and discharging 0.80 kWh at 0.40 EUR yields exactly 0.12 EUR."""
    cfg = ControllerConfig(
        capacity_kwh=5.12,
        min_soc_pct=10.0,
        max_soc_pct=95.0,
        max_charge_power_w=1000.0,
        max_discharge_power_w=800.0,
        round_trip_efficiency=0.80,
    )
    t0 = datetime(2026, 12, 7, 1, 0, tzinfo=UTC)
    tracker = SavingsTracker(SavingsState(soc_pct=10.0, last_updated=t0, initialized_from_price=True))
    sim = BatterySimulator(tracker)

    # Step 1: Charge at 1000 W for 1 hour -> 1.0 kWh AC drawn from grid at 0.20 EUR/kWh
    res_charge = sim.step(
        now=t0 + timedelta(hours=1),
        action=ControlAction.CHARGE,
        price_eur_kwh=0.20,
        grid_power_w=300.0,
        config=cfg,
    )
    assert res_charge.charged_ac_kwh == pytest.approx(1.0, rel=1e-4)
    # Effective purchase price per deliverable AC kWh = 0.20 / 0.80 = 0.25 EUR/kWh
    assert res_charge.avg_stored_price_eur_kwh == pytest.approx(0.25, rel=1e-4)

    # Step 2: Discharge at 800 W (Shelly shows 1200 W house load) for 1 hour -> 0.80 kWh AC delivered
    res_discharge = sim.step(
        now=t0 + timedelta(hours=2),
        action=ControlAction.DISCHARGE,
        price_eur_kwh=0.40,
        grid_power_w=1200.0,
        config=cfg,
    )
    assert res_discharge.discharged_ac_kwh == pytest.approx(0.80, rel=1e-4)
    # Net savings = 0.80 * 0.40 - 1.00 * 0.20 = 0.32 - 0.20 = 0.12 EUR
    assert res_discharge.savings_delta_eur == pytest.approx(0.12, abs=1e-4)
    assert sim.state.daily_savings_eur == pytest.approx(0.12, abs=1e-4)
    assert sim.state.total_savings_eur == pytest.approx(0.12, abs=1e-4)
    # Battery is back at min_soc
    assert sim.state.soc_pct == pytest.approx(10.0, abs=1e-3)


def test_shelly_3em_load_clamping_and_zero_export_protection() -> None:
    """Discharge power must follow Shelly 3EM import, clamp to max_discharge, and stop on PV export."""
    cfg = ControllerConfig(
        capacity_kwh=5.12,
        min_soc_pct=10.0,
        max_soc_pct=95.0,
        max_discharge_power_w=800.0,
        round_trip_efficiency=0.80,
    )
    t0 = datetime(2026, 12, 7, 17, 0, tzinfo=UTC)
    tracker = SavingsTracker(
        SavingsState(
            soc_pct=80.0,
            avg_stored_price_eur_kwh=0.20,
            last_updated=t0,
            initialized_from_price=True,
        )
    )
    sim = BatterySimulator(tracker)

    # 1) House draws 450 W -> discharge exactly 450 W (negative ac_power_w)
    r1 = sim.step(
        now=t0 + timedelta(minutes=15),
        action=ControlAction.DISCHARGE,
        price_eur_kwh=0.40,
        grid_power_w=450.0,
        config=cfg,
    )
    assert r1.ac_power_w == pytest.approx(-450.0, abs=1e-2)

    # 2) House draws 2200 W -> capped at 800 W max_discharge_power_w
    r2 = sim.step(
        now=t0 + timedelta(minutes=30),
        action=ControlAction.DISCHARGE,
        price_eur_kwh=0.40,
        grid_power_w=2200.0,
        config=cfg,
    )
    assert r2.ac_power_w == pytest.approx(-800.0, abs=1e-2)

    # 3) Shelly reports -600 W (PV surplus export) -> discharge 0 W!
    r3 = sim.step(
        now=t0 + timedelta(minutes=45),
        action=ControlAction.DISCHARGE,
        price_eur_kwh=0.40,
        grid_power_w=-600.0,
        config=cfg,
    )
    assert r3.ac_power_w == pytest.approx(0.0, abs=1e-6)
    assert r3.discharged_ac_kwh == pytest.approx(0.0, abs=1e-6)


def test_midnight_reset_preserves_total_savings_and_state_roundtrip() -> None:
    """Daily counters reset at midnight while cumulative counters and serialization remain intact."""
    cfg = ControllerConfig()
    day1 = datetime(2026, 12, 7, 23, 45, tzinfo=UTC)
    tracker = SavingsTracker(
        SavingsState(
            soc_pct=60.0,
            avg_stored_price_eur_kwh=0.20,
            last_updated=day1 - timedelta(minutes=15),
            last_reset_date="2026-12-07",
            initialized_from_price=True,
        )
    )
    sim = BatterySimulator(tracker)

    sim.step(
        now=day1,
        action=ControlAction.DISCHARGE,
        price_eur_kwh=0.40,
        grid_power_w=800.0,
        config=cfg,
    )
    day1_savings = sim.state.daily_savings_eur
    assert day1_savings > 0.0
    assert sim.state.total_savings_eur == pytest.approx(day1_savings)

    # Persistence roundtrip
    restored = SavingsState.from_dict(sim.state.to_dict())
    assert restored.total_savings_eur == pytest.approx(day1_savings)
    assert restored.soc_pct == pytest.approx(sim.state.soc_pct)

    # Next day at 00:00 -> daily counters reset, total_savings kept
    sim2 = BatterySimulator(SavingsTracker(restored))
    sim2.step(
        now=datetime(2026, 12, 8, 0, 0, tzinfo=UTC),
        action=ControlAction.HOLD,
        price_eur_kwh=0.22,
        grid_power_w=250.0,
        config=cfg,
    )
    assert sim2.state.daily_savings_eur == pytest.approx(0.0)
    assert sim2.state.total_savings_eur == pytest.approx(day1_savings)
    assert sim2.state.last_reset_date == "2026-12-08"


def test_full_24h_simulation_with_optimizer_and_shelly_profile() -> None:
    """End-to-end 24h closed-loop simulation using SpreadSlotStrategy and realistic Shelly 3EM load."""
    start = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    hourly_prices = (
        [0.14, 0.12, 0.11, 0.13, 0.18, 0.24]
        + [0.30, 0.34, 0.32, 0.27, 0.24, 0.22]
        + [0.20, 0.19, 0.21, 0.26, 0.35, 0.42]
        + [0.45, 0.43, 0.38, 0.31, 0.25, 0.21]
    )
    # Typical German household power profile (W) from Shelly 3EM
    hourly_load_w = (
        [220, 200, 190, 190, 210, 300]
        + [550, 700, 500, 400, 350, 450]
        + [600, 450, 350, 400, 650, 950]
        + [1100, 900, 750, 550, 380, 260]
    )

    slots: list[PriceSlot] = []
    cur = start
    for p in hourly_prices:
        for _ in range(4):
            slots.append(PriceSlot(starts_at=cur, ends_at=cur + timedelta(minutes=15), total=p))
            cur += timedelta(minutes=15)

    cfg = ControllerConfig(
        capacity_kwh=5.12,
        min_soc_pct=10.0,
        max_soc_pct=95.0,
        max_charge_power_w=2500.0,
        max_discharge_power_w=800.0,
        round_trip_efficiency=0.80,
        cycle_cost_eur_kwh=0.04,
        min_profit_margin_eur_kwh=0.01,
        assumed_discharge_load_w=600.0,
    )
    strategy = SpreadSlotStrategy()
    sim = BatterySimulator(
        SavingsTracker(
            SavingsState(
                soc_pct=10.0,
                last_updated=start,
                initialized_from_price=True,
                avg_stored_price_eur_kwh=0.25,
            )
        )
    )

    daily_before_midnight: tuple[float, float, float, float, float] | None = None
    for idx, slot in enumerate(slots):
        plan = strategy.plan(
            now=slot.starts_at,
            prices=slots,
            current_soc_pct=sim.state.soc_pct,
            stored_energy_price_eur_kwh=sim.state.avg_stored_price_eur_kwh,
            config=cfg,
        )
        load_w = hourly_load_w[slot.starts_at.hour]
        sim.step(
            now=slot.ends_at,
            action=plan.current_action,
            price_eur_kwh=slot.total,
            grid_power_w=load_w,
            config=cfg,
        )
        assert cfg.min_soc_pct - 0.1 <= sim.state.soc_pct <= cfg.max_soc_pct + 0.1
        # Slot 94 ends at 23:45 on day 1 (last step before midnight rollover at 00:00)
        if idx == len(slots) - 2:
            daily_before_midnight = (
                sim.state.daily_charged_kwh,
                sim.state.daily_discharged_kwh,
                sim.state.daily_savings_eur,
                sim.state.daily_cost_with_battery_eur,
                sim.state.daily_cost_without_battery_eur,
            )

    assert daily_before_midnight is not None
    d_chg, d_dis, d_sav, d_with, d_without = daily_before_midnight
    assert d_chg > 2.0
    assert d_dis > 1.5
    assert d_sav > 0.30
    assert d_with < d_without

    # After 00:00 rollover, cumulative totals are preserved while daily counters reset
    assert sim.state.total_charged_kwh > 2.0
    assert sim.state.total_discharged_kwh > 1.5
    assert sim.state.total_savings_eur > 0.30
    assert sim.state.daily_savings_eur == pytest.approx(0.0)
