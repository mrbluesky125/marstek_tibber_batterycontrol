"""Unit tests for dynamic charge pacing, LFP 100% calibration, diagnostics redaction & Tibber outage fallback."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.marstek_tibber_batterycontrol.const import (
    CONF_PULSE_API_TOKEN,
    CONF_PULSE_PASSWORD,
    CONF_TIBBER_TOKEN,
)
from custom_components.marstek_tibber_batterycontrol.core.load_profile import (
    AdaptiveLoadProfile,
)
from custom_components.marstek_tibber_batterycontrol.core.metrics import (
    ChannelMetricsSnapshot,
)
from custom_components.marstek_tibber_batterycontrol.core.models import (
    BatteryCommand,
    BatteryStatus,
    CalibrationState,
    ControlAction,
    ControllerConfig,
    DischargeMode,
    ManualOverrideState,
    OptimizationPlan,
    PriceSlot,
    PulseLocalStatus,
    SavingsState,
    ShellyEmulatorStatus,
    TibberFallbackMode,
)
from custom_components.marstek_tibber_batterycontrol.core.optimizer import (
    SpreadSlotStrategy,
)
from custom_components.marstek_tibber_batterycontrol.core.savings import SavingsTracker
from custom_components.marstek_tibber_batterycontrol.core.simulator import (
    BatterySimulator,
)
from custom_components.marstek_tibber_batterycontrol.diagnostics import (
    build_diagnostics_payload,
)
from custom_components.marstek_tibber_batterycontrol.drivers.marstek_udp import (
    MarstekUdpDriver,
)
from custom_components.marstek_tibber_batterycontrol.repairs import (
    ISSUE_MARSTEK_OFFLINE,
    ISSUE_SHELLY_EMULATOR_BIND_FAILED,
    ISSUE_TIBBER_AUTH_FAILED,
    ISSUE_TIBBER_PRICES_EXPIRED,
    clear_repair_issue,
    report_repair_issue,
)


def _make_slots(start: datetime, hourly_prices: list[float]) -> list[PriceSlot]:
    slots: list[PriceSlot] = []
    cur = start
    step = timedelta(minutes=15)
    for price in hourly_prices:
        for _ in range(4):
            slots.append(PriceSlot(starts_at=cur, ends_at=cur + step, total=price))
            cur += step
    return slots


def test_dynamic_charge_pacing_spreads_flat_valley_and_respects_floor() -> None:
    """In a flat 4-hour cheap valley, dynamic charge pacing lowers charge power smoothly instead of 2500 W bursts."""
    start = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
    # 4h flat cheap valley (0.14) -> 10h neutral (0.24) -> 6h evening peak (0.44)
    slots = _make_slots(start, [0.14] * 4 + [0.24] * 10 + [0.44] * 6 + [0.24] * 4)

    cfg_paced = ControllerConfig(
        capacity_kwh=5.12,
        min_soc_pct=10.0,
        max_soc_pct=95.0,
        max_charge_power_w=2500.0,
        max_discharge_power_w=800.0,
        assumed_discharge_load_w=600.0,
        daily_consumption_kwh=12.0,
        dynamic_charge_pacing=True,
    )
    cfg_unpaced = ControllerConfig(
        capacity_kwh=5.12,
        min_soc_pct=10.0,
        max_soc_pct=95.0,
        max_charge_power_w=2500.0,
        max_discharge_power_w=800.0,
        assumed_discharge_load_w=600.0,
        daily_consumption_kwh=12.0,
        dynamic_charge_pacing=False,
    )

    strategy = SpreadSlotStrategy()
    plan_paced = strategy.plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=cfg_paced,
    )
    plan_unpaced = strategy.plan(
        now=start,
        prices=slots,
        current_soc_pct=10.0,
        stored_energy_price_eur_kwh=0.30,
        config=cfg_unpaced,
    )

    assert plan_paced.current_action == ControlAction.CHARGE
    assert plan_unpaced.current_action == ControlAction.CHARGE
    assert plan_paced.recommended_charge_power_w is not None
    assert plan_unpaced.recommended_charge_power_w == pytest.approx(2500.0)

    # Paced power is meaningfully gentler than 2500 W, above 600 W efficiency floor, and on 50 W steps
    assert 600.0 <= plan_paced.recommended_charge_power_w < 2000.0
    assert plan_paced.recommended_charge_power_w % 50.0 == 0.0

    # Paced plan spreads charging over more cheap slots while reaching the exact same target SoC
    paced_charge_slots = [s for s in plan_paced.slots if s.action == ControlAction.CHARGE]
    unpaced_charge_slots = [s for s in plan_unpaced.slots if s.action == ControlAction.CHARGE]
    assert len(paced_charge_slots) > len(unpaced_charge_slots)
    assert all(s.price_eur_kwh == pytest.approx(0.14) for s in paced_charge_slots)
    assert paced_charge_slots[-1].projected_soc_pct == pytest.approx(
        unpaced_charge_slots[-1].projected_soc_pct, abs=0.5
    )

    # Driver and simulator both honor the paced charge power override cleanly
    driver = MarstekUdpDriver(host="127.0.0.1")
    cmd = driver.build_command(
        action=ControlAction.CHARGE,
        config=cfg_paced,
        charge_power_w=plan_paced.recommended_charge_power_w,
    )
    assert cmd is not None
    assert cmd.power_w == -int(round(plan_paced.recommended_charge_power_w))

    t0 = start
    sim = BatterySimulator(
        SavingsTracker(SavingsState(soc_pct=10.0, last_updated=t0, initialized_from_price=True))
    )
    res = sim.step(
        now=t0 + timedelta(minutes=15),
        action=ControlAction.CHARGE,
        price_eur_kwh=0.14,
        grid_power_w=300.0,
        config=cfg_paced,
        charge_power_w=1200.0,
    )
    assert res.ac_power_w == pytest.approx(1200.0, rel=1e-3)


def test_lfp_calibration_state_lifecycle_and_roundtrip() -> None:
    """LFP 100% calibration becomes due after interval_days, clears at >=99% SoC, and serializes cleanly."""
    t0 = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    cal = CalibrationState()

    # Initial anchor at 50% SoC -> not due on day 0
    assert cal.record_soc(soc_pct=50.0, now=t0) is True
    assert cal.is_due(now=t0, interval_days=21, max_soc_pct=95.0) is False
    assert cal.days_since_last(t0 + timedelta(days=10)) == pytest.approx(10.0)

    # Day 22 -> calibration becomes due (when max_soc < 99.5% and interval > 0)
    t_due = t0 + timedelta(days=22)
    assert cal.is_due(now=t_due, interval_days=21, max_soc_pct=95.0) is True
    assert cal.is_due(now=t_due, interval_days=0, max_soc_pct=95.0) is False  # disabled
    assert cal.is_due(now=t_due, interval_days=21, max_soc_pct=100.0) is False  # already 100%

    # Reaching >= 99% SoC completes calibration and resets timer
    assert cal.record_soc(soc_pct=99.5, now=t_due) is True
    assert cal.is_due(now=t_due + timedelta(days=1), interval_days=21, max_soc_pct=95.0) is False
    assert cal.last_calibrated_at == t_due

    # Roundtrip persistence
    restored = CalibrationState.from_dict(cal.to_dict())
    assert restored.last_calibrated_at == t_due
    assert restored.initialized_at == t0


def test_diagnostics_payload_exports_telemetry_and_redacts_all_secrets() -> None:
    """build_diagnostics_payload includes full telemetry while redacting tokens & passwords."""
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    plan = OptimizationPlan(
        generated_at=now,
        current_action=ControlAction.CHARGE,
        current_reason="Low-price window (paced 1250 W)",
        current_price_eur_kwh=0.14,
        break_even_discharge_price_eur_kwh=0.225,
        cheapest_price_eur_kwh=0.14,
        most_expensive_price_eur_kwh=0.42,
        daily_spread_eur_kwh=0.28,
        next_charge_start=now,
        next_discharge_start=now + timedelta(hours=6),
        recommended_charge_power_w=1250.0,
        calibration_active=True,
    )
    fake_data = SimpleNamespace(
        plan=plan,
        battery_status=BatteryStatus(
            available=True,
            soc=55.0,
            power_w=1250.0,
            operating_mode="Passive",
            raw={"ES.GetMode": {"mode": "Passive"}, "Authorization": "Bearer leak"},
        ),
        sim_savings=SavingsState(soc_pct=55.0),
        live_savings=SavingsState(soc_pct=55.0, total_savings_eur=12.34),
        config=ControllerConfig(),
        pulse_status=PulseLocalStatus(configured=True, available=True, total_power_w=450.0),
        shelly_emulator_status=ShellyEmulatorStatus(enabled=True, running=True, requests_served=42),
        load_profile=AdaptiveLoadProfile(),
        manual_override=ManualOverrideState(),
        calibration_state=CalibrationState(initialized_at=now - timedelta(days=22)),
        calibration_due=True,
        active_roi={"payback_years": 4.2},
        prices=[],
        grid_power_w=450.0,
        grid_power_source="tibber_pulse_local",
        last_command=BatteryCommand(
            action=ControlAction.CHARGE,
            mode="Passive",
            power_w=-1250,
            cd_time_s=360,
            payload={},
            dry_run=False,
            sent=True,
        ),
        switch_history=[],
        price_resolution="QUARTER_HOURLY",
        last_error=None,
        marstek_udp_metrics=ChannelMetricsSnapshot(tx_count=10, rx_count=10, total_per_min=8.0),
        marstek_consecutive_failures=0,
        shelly_udp_metrics=ChannelMetricsSnapshot(tx_count=50, rx_count=50, total_per_min=40.0),
        pulse_http_metrics=ChannelMetricsSnapshot(tx_count=20, rx_count=20, tx_per_min=16.0),
        tibber_api_metrics=ChannelMetricsSnapshot(tx_count=2, rx_count=2),
    )

    payload = build_diagnostics_payload(
        entry_id="entry-123",
        entry_title="Marstek Venus E",
        entry_data={
            CONF_TIBBER_TOKEN: "super-secret-tibber-token",
            CONF_PULSE_API_TOKEN: "super-secret-pulse-token",
            CONF_PULSE_PASSWORD: "super-secret-password",
        },
        entry_options={"marstek_host": "192.168.1.99"},
        data=fake_data,  # type: ignore[arg-type]
    )

    dumped = json.dumps(payload)
    assert "super-secret-tibber-token" not in dumped
    assert "super-secret-pulse-token" not in dumped
    assert "super-secret-password" not in dumped
    assert "Bearer leak" not in dumped
    assert payload["entry"]["data"][CONF_TIBBER_TOKEN] == "**REDACTED**"
    assert payload["entry"]["data"][CONF_PULSE_API_TOKEN] == "**REDACTED**"
    assert payload["entry"]["data"][CONF_PULSE_PASSWORD] == "**REDACTED**"
    assert payload["plan"]["recommended_charge_power_w"] == 1250.0
    assert payload["plan"]["calibration_active"] is True
    assert payload["communication_metrics"]["marstek_udp"]["total_packets"] == 20
    assert payload["state"]["lfp_calibration"]["due"] is True


def test_tibber_outage_fallback_modes_and_repair_issue_translations() -> None:
    """Verify Auto vs Hold Tibber outage fallback commands and HA Repair Issue translations."""
    driver = MarstekUdpDriver(host="127.0.0.1")

    # Auto self-consumption fallback produces ES.SetMode -> Auto
    cfg_auto = ControllerConfig(
        discharge_mode=DischargeMode.AUTO_SELF_CONSUMPTION,
        tibber_fallback_mode=TibberFallbackMode.AUTO_SELF_CONSUMPTION,
    )
    cmd_auto = driver.build_command(action=ControlAction.DISCHARGE, config=cfg_auto)
    assert cmd_auto is not None
    assert cmd_auto.mode == "Auto"

    # Hold fallback produces ES.SetMode -> Passive 0 W
    cfg_hold = ControllerConfig(tibber_fallback_mode=TibberFallbackMode.HOLD)
    cmd_hold = driver.build_command(action=ControlAction.HOLD, config=cfg_hold)
    assert cmd_hold is not None
    assert cmd_hold.mode == "Passive"
    assert cmd_hold.power_w == 0

    # Repair helpers degrade safely outside Home Assistant
    report_repair_issue(None, entry_id="e1", issue_key=ISSUE_MARSTEK_OFFLINE, severity="warning")
    clear_repair_issue(None, entry_id="e1", issue_key=ISSUE_MARSTEK_OFFLINE)

    # All 4 repair issue keys exist in both strings.json and translations/en.json
    comp = (
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / "marstek_tibber_batterycontrol"
    )
    expected_issues = {
        ISSUE_MARSTEK_OFFLINE,
        ISSUE_TIBBER_AUTH_FAILED,
        ISSUE_TIBBER_PRICES_EXPIRED,
        ISSUE_SHELLY_EMULATOR_BIND_FAILED,
    }
    for rel in ("strings.json", "translations/en.json"):
        parsed = json.loads((comp / rel).read_text(encoding="utf-8"))
        assert expected_issues <= set(parsed["issues"].keys())
