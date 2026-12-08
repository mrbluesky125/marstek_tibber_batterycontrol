"""Unit tests for LiveMeteringTracker and SwitchingEvent serialization."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.marstek_tibber_batterycontrol.core.live_metering import (
    LiveMeteringTracker,
)
from custom_components.marstek_tibber_batterycontrol.core.models import (
    BatteryStatus,
    ControllerConfig,
    SavingsState,
    SwitchingEvent,
)
from custom_components.marstek_tibber_batterycontrol.core.savings import SavingsTracker


def test_live_metering_charge_discharge_and_house_load_reconstruction() -> None:
    """Live metering tracks real Marstek power, reconstructs house load from Shelly 3EM and computes exact EUR savings."""
    cfg = ControllerConfig(
        capacity_kwh=5.12,
        min_soc_pct=10.0,
        max_soc_pct=95.0,
        round_trip_efficiency=0.80,
    )
    t0 = datetime(2026, 12, 7, 2, 0, tzinfo=UTC)
    live = LiveMeteringTracker(
        SavingsTracker(
            SavingsState(
                soc_pct=10.0,
                last_updated=t0,
                initialized_from_price=True,
                avg_stored_price_eur_kwh=0.30,
            )
        )
    )

    # 1) Live battery charges at +2000 W for 15 min (= 0.50 kWh AC) at 0.16 EUR/kWh.
    #    House consumes 300 W, so Shelly 3EM measures +2300 W net grid import.
    res_chg = live.step(
        now=t0 + timedelta(minutes=15),
        battery_status=BatteryStatus(available=True, soc=18.7, power_w=2000.0),
        price_eur_kwh=0.16,
        grid_power_w=2300.0,
        config=cfg,
    )
    assert res_chg.charged_ac_kwh == pytest.approx(0.50, rel=1e-4)
    # Effective stored price per deliverable AC kWh = 0.16 / 0.80 = 0.20 EUR/kWh
    assert res_chg.avg_stored_price_eur_kwh == pytest.approx(0.20, rel=1e-4)
    # Reconstructed house load = 2300 - 2000 = 300 W -> 0.075 kWh * 0.16 = 0.012 EUR without battery
    assert live.state.daily_cost_without_battery_eur == pytest.approx(0.012, abs=1e-5)

    # 2) Jump to evening (pause & re-anchor at 18:00, then discharge -800 W for 15 min = 0.20 kWh AC at 0.40 EUR/kWh).
    #    House consumes 1000 W, battery supplies 800 W (-800 W), so Shelly 3EM measures +200 W net grid import.
    t_evening = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)
    live.pause()
    live.step(
        now=t_evening,
        battery_status=BatteryStatus(available=True, soc=18.7, power_w=0.0),
        price_eur_kwh=0.40,
        grid_power_w=1000.0,
        config=cfg,
    )
    res_dis = live.step(
        now=t_evening + timedelta(minutes=15),
        battery_status=BatteryStatus(available=True, soc=14.3, power_w=-800.0),
        price_eur_kwh=0.40,
        grid_power_w=200.0,
        config=cfg,
    )
    assert res_dis.discharged_ac_kwh == pytest.approx(0.20, rel=1e-4)
    # Exact realized savings = 0.20 kWh * (0.40 - 0.20) = 0.04 EUR
    assert res_dis.savings_delta_eur == pytest.approx(0.04, abs=1e-4)
    assert live.state.daily_savings_eur == pytest.approx(0.04, abs=1e-4)
    assert live.state.total_savings_eur == pytest.approx(0.04, abs=1e-4)
    assert live.state.total_charged_kwh == pytest.approx(0.50, rel=1e-4)
    assert live.state.total_discharged_kwh == pytest.approx(0.20, rel=1e-4)


def test_live_metering_ignores_standby_deadband_and_unavailable_gaps() -> None:
    """Tiny standby noise (<15 W) and offline battery periods must not accumulate fake energy."""
    cfg = ControllerConfig()
    t0 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    live = LiveMeteringTracker(
        SavingsTracker(SavingsState(soc_pct=50.0, last_updated=t0, initialized_from_price=True))
    )

    # Deadband: 10 W standby noise
    r_noise = live.step(
        now=t0 + timedelta(minutes=10),
        battery_status=BatteryStatus(available=True, soc=50.0, power_w=10.0),
        price_eur_kwh=0.25,
        grid_power_w=300.0,
        config=cfg,
    )
    assert r_noise.charged_ac_kwh == 0.0
    assert r_noise.discharged_ac_kwh == 0.0

    # Offline battery -> zero energy integrated
    r_off = live.step(
        now=t0 + timedelta(minutes=20),
        battery_status=BatteryStatus(available=False, last_error="timeout"),
        price_eur_kwh=0.25,
        grid_power_w=300.0,
        config=cfg,
    )
    assert r_off.dt_hours == 0.0
    assert live.state.total_charged_kwh == 0.0
    assert live.state.total_discharged_kwh == 0.0


def test_switching_event_roundtrip_serialization() -> None:
    """SwitchingEvent serializes cleanly for HA Store and dashboard tables."""
    ts = datetime(2026, 12, 7, 17, 0, tzinfo=UTC)
    ev = SwitchingEvent(
        timestamp=ts,
        from_action="hold",
        to_action="discharge",
        is_live=True,
        command_mode="Auto",
        command_power_w=0,
        price_eur_kwh=0.4123,
        soc_pct=88.5,
        reason="High-price discharge window",
        sent=True,
    )
    as_dict = ev.to_dict()
    assert as_dict["mode"] == "live"
    assert as_dict["sent"] is True

    restored = SwitchingEvent.from_dict(as_dict)
    assert restored == ev


def test_live_metering_counts_discrete_daily_charge_cycles_and_resets_at_midnight() -> None:
    """Two separate charging sessions count as 2 daily charge cycles and reset to 0 at midnight."""
    cfg = ControllerConfig()
    t0 = datetime(2026, 12, 7, 1, 0, tzinfo=UTC)
    live = LiveMeteringTracker(
        SavingsTracker(SavingsState(soc_pct=15.0, last_updated=t0, initialized_from_price=True))
    )

    # Cycle 1 (two consecutive charging steps = still 1 cycle)
    live.step(
        now=t0 + timedelta(minutes=10),
        battery_status=BatteryStatus(available=True, soc=25.0, power_w=2000.0),
        price_eur_kwh=0.14,
        grid_power_w=2300.0,
        config=cfg,
    )
    live.step(
        now=t0 + timedelta(minutes=20),
        battery_status=BatteryStatus(available=True, soc=35.0, power_w=2000.0),
        price_eur_kwh=0.14,
        grid_power_w=2300.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 1
    assert live.state.in_charge_cycle is True

    # Pause / discharge ends cycle 1
    live.step(
        now=t0 + timedelta(minutes=30),
        battery_status=BatteryStatus(available=True, soc=33.0, power_w=-500.0),
        price_eur_kwh=0.38,
        grid_power_w=100.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 1
    assert live.state.in_charge_cycle is False

    # Cycle 2 starts later the same day
    live.step(
        now=t0 + timedelta(minutes=40),
        battery_status=BatteryStatus(available=True, soc=45.0, power_w=2200.0),
        price_eur_kwh=0.12,
        grid_power_w=2500.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 2
    assert live.state.in_charge_cycle is True

    # Midnight rollover resets daily_charge_cycles to 0
    live.step(
        now=datetime(2026, 12, 8, 0, 5, tzinfo=UTC),
        battery_status=BatteryStatus(available=True, soc=45.0, power_w=0.0),
        price_eur_kwh=0.20,
        grid_power_w=250.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 0
    assert live.state.in_charge_cycle is False


def test_live_metering_hysteresis_resists_dropouts_fallback_blips_and_trickle() -> None:
    """Short 0 W glitches, brief Auto fallback blips and balancing trickle must not burn extra daily cycles."""
    cfg = ControllerConfig()
    t0 = datetime(2026, 12, 8, 1, 15, tzinfo=UTC)
    live = LiveMeteringTracker(
        SavingsTracker(SavingsState(soc_pct=15.0, last_updated=t0, initialized_from_price=True))
    )

    # 1) Start charging at +2500 W -> cycle 1 active
    live.step(
        now=t0 + timedelta(minutes=2),
        battery_status=BatteryStatus(available=True, soc=17.0, power_w=2500.0),
        price_eur_kwh=0.14,
        grid_power_w=2800.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 1
    assert live.state.in_charge_cycle is True

    # 2) Simulate a 2-minute 0 W readout glitch (e.g. ES.GetStatus hiccup) -> still inside cycle 1
    live.step(
        now=t0 + timedelta(minutes=4),
        battery_status=BatteryStatus(available=True, soc=17.0, power_w=0.0),
        price_eur_kwh=0.14,
        grid_power_w=300.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 1
    assert live.state.in_charge_cycle is True

    # 3) Simulate a brief 30-second Auto-mode fallback blip (-300 W = 2.5 Wh < 30 Wh threshold)
    live.step(
        now=t0 + timedelta(minutes=4, seconds=30),
        battery_status=BatteryStatus(available=True, soc=17.0, power_w=-300.0),
        price_eur_kwh=0.14,
        grid_power_w=0.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 1
    assert live.state.in_charge_cycle is True

    # 4) Resume charging at +2500 W -> MUST NOT burn cycle 2!
    live.step(
        now=t0 + timedelta(minutes=6),
        battery_status=BatteryStatus(available=True, soc=19.0, power_w=2500.0),
        price_eur_kwh=0.14,
        grid_power_w=2800.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 1
    assert live.state.in_charge_cycle is True

    # Verify SavingsState roundtrip preserves last_charge_at and stays backward-compatible
    serialized = live.state.to_dict()
    assert serialized["last_charge_at"] is not None
    restored = SavingsState.from_dict(serialized)
    assert restored.last_charge_at == live.state.last_charge_at
    legacy_payload = dict(serialized)
    legacy_payload.pop("last_charge_at")
    assert SavingsState.from_dict(legacy_payload).last_charge_at is None

    # 5) Genuine 16-minute idle pause closes cycle 1 cleanly
    live.step(
        now=t0 + timedelta(minutes=22),
        battery_status=BatteryStatus(available=True, soc=19.0, power_w=0.0),
        price_eur_kwh=0.20,
        grid_power_w=300.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 1
    assert live.state.in_charge_cycle is False

    # 6) Tiny 40 W BMS balancing trickle (<100 W threshold) must NOT start cycle 2
    live.step(
        now=t0 + timedelta(minutes=25),
        battery_status=BatteryStatus(available=True, soc=19.0, power_w=40.0),
        price_eur_kwh=0.20,
        grid_power_w=340.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 1
    assert live.state.in_charge_cycle is False

    # 7) Genuine second charge window later starts cycle 2
    live.step(
        now=t0 + timedelta(minutes=30),
        battery_status=BatteryStatus(available=True, soc=24.0, power_w=2400.0),
        price_eur_kwh=0.13,
        grid_power_w=2700.0,
        config=cfg,
    )
    assert live.state.daily_charge_cycles == 2
    assert live.state.in_charge_cycle is True

