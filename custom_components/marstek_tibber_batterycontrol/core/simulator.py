"""Digital twin simulator for dry-run operation with real Shelly 3EM load data."""

from __future__ import annotations

from datetime import datetime

from .models import (
    ControlAction,
    ControllerConfig,
    SavingsState,
    SimulationStepResult,
)
from .optimizer import estimate_hourly_load_w
from .savings import SavingsTracker, split_efficiency

# Cap single integration step to avoid huge jumps after long HA downtime
_MAX_STEP_HOURS = 1.0


class BatterySimulator:
    """Simulates a Marstek Venus E 3.0 battery in dry-run mode.

    Uses real Tibber prices and (when available) real Shelly 3EM grid power
    measurements to calculate realistic SoC progression and EUR savings without
    sending any write commands to the physical battery.
    """

    def __init__(self, tracker: SavingsTracker | None = None) -> None:
        """Initialize the digital twin around a SavingsTracker."""
        self.tracker = tracker if tracker is not None else SavingsTracker()

    @property
    def state(self) -> SavingsState:
        """Return the underlying persistent SavingsState."""
        return self.tracker.state

    def step(
        self,
        *,
        now: datetime,
        action: ControlAction,
        price_eur_kwh: float | None,
        grid_power_w: float | None,
        config: ControllerConfig,
        charge_power_w: float | None = None,
    ) -> SimulationStepResult:
        """Advance the simulated battery from last_updated to now.

        Args:
            now: Current timezone-aware timestamp.
            action: Planned action for this interval (CHARGE / DISCHARGE / HOLD / IDLE).
            price_eur_kwh: Current electricity price in EUR/kWh.
            grid_power_w: Real house grid import power from Shelly 3EM in Watts
                (positive = importing from grid, negative = exporting/surplus).
                If None, falls back to ``config.assumed_discharge_load_w``.
            config: Active controller configuration.
            charge_power_w: Optional paced AC charge power limit in Watts.
        """
        cfg = config.sanitized()
        self.tracker.ensure_daily_reset(now)
        self.tracker.initialize_stored_price_if_needed(
            price_eur_kwh, cfg.round_trip_efficiency
        )

        last_ts = self.state.last_updated
        self.state.last_updated = now

        if last_ts is None:
            self.state.last_power_w = 0.0
            return SimulationStepResult(
                dt_hours=0.0,
                action=action,
                ac_power_w=0.0,
                charged_ac_kwh=0.0,
                discharged_ac_kwh=0.0,
                savings_delta_eur=0.0,
                new_soc_pct=self.state.soc_pct,
                avg_stored_price_eur_kwh=self.state.avg_stored_price_eur_kwh,
            )

        dt_seconds = (now - last_ts).total_seconds()
        if dt_seconds <= 0.0 or price_eur_kwh is None:
            self.state.last_power_w = 0.0
            return SimulationStepResult(
                dt_hours=0.0,
                action=action,
                ac_power_w=0.0,
                charged_ac_kwh=0.0,
                discharged_ac_kwh=0.0,
                savings_delta_eur=0.0,
                new_soc_pct=self.state.soc_pct,
                avg_stored_price_eur_kwh=self.state.avg_stored_price_eur_kwh,
            )

        dt_hours = min(dt_seconds / 3600.0, _MAX_STEP_HOURS)
        eta_chg, eta_dis = split_efficiency(cfg.round_trip_efficiency)

        # Effective house import demand (positive Watts). Exporting (grid_power_w <= 0) => 0 demand.
        if grid_power_w is not None:
            house_import_w = max(0.0, float(grid_power_w))
        elif cfg.daily_consumption_kwh > 0.0:
            house_import_w = estimate_hourly_load_w(now.hour, cfg.daily_consumption_kwh)
        else:
            house_import_w = cfg.assumed_discharge_load_w
        house_load_kwh = (house_import_w / 1000.0) * dt_hours

        prev_soc = self.state.soc_pct
        bat_kwh = cfg.capacity_kwh * (prev_soc / 100.0)
        min_bat_kwh = cfg.capacity_kwh * (cfg.min_soc_pct / 100.0)
        max_bat_kwh = cfg.capacity_kwh * (cfg.max_soc_pct / 100.0)

        charged_ac_kwh = 0.0
        discharged_ac_kwh = 0.0
        savings_delta_eur = 0.0
        ac_power_w = 0.0

        if action == ControlAction.CHARGE and bat_kwh < max_bat_kwh:
            headroom_bat_kwh = max_bat_kwh - bat_kwh
            eff_charge_w = (
                min(cfg.max_charge_power_w, max(100.0, float(charge_power_w)))
                if charge_power_w is not None
                else cfg.max_charge_power_w
            )
            max_ac_in_kwh = (eff_charge_w / 1000.0) * dt_hours
            charged_ac_kwh = min(max_ac_in_kwh, headroom_bat_kwh / eta_chg)
            added_bat_kwh = charged_ac_kwh * eta_chg
            bat_kwh = min(max_bat_kwh, bat_kwh + added_bat_kwh)
            ac_power_w = (charged_ac_kwh / dt_hours) * 1000.0

            self.tracker.record_charge(
                ac_charged_kwh=charged_ac_kwh,
                price_eur_kwh=price_eur_kwh,
                prev_soc_pct=prev_soc,
                capacity_kwh=cfg.capacity_kwh,
                min_soc_pct=cfg.min_soc_pct,
                round_trip_efficiency=cfg.round_trip_efficiency,
            )

        elif action == ControlAction.DISCHARGE and bat_kwh > min_bat_kwh and house_import_w > 0.0:
            avail_bat_kwh = bat_kwh - min_bat_kwh
            max_deliverable_ac_kwh = avail_bat_kwh * eta_dis
            target_dis_w = min(house_import_w, cfg.max_discharge_power_w)
            requested_ac_out_kwh = (target_dis_w / 1000.0) * dt_hours
            discharged_ac_kwh = min(requested_ac_out_kwh, max_deliverable_ac_kwh)
            removed_bat_kwh = discharged_ac_kwh / eta_dis
            bat_kwh = max(min_bat_kwh, bat_kwh - removed_bat_kwh)
            ac_power_w = -((discharged_ac_kwh / dt_hours) * 1000.0)

            savings_delta_eur = self.tracker.record_discharge(
                ac_discharged_kwh=discharged_ac_kwh,
                price_eur_kwh=price_eur_kwh,
            )

        self.tracker.update_charge_cycle_state(
            is_charging=(action == ControlAction.CHARGE and charged_ac_kwh > 0.0),
            is_discharging=(action == ControlAction.DISCHARGE and discharged_ac_kwh > 0.0),
            now=now,
        )

        self.tracker.record_grid_comparison(
            house_load_kwh=house_load_kwh,
            ac_charged_kwh=charged_ac_kwh,
            ac_discharged_kwh=discharged_ac_kwh,
            price_eur_kwh=price_eur_kwh,
        )

        new_soc_pct = max(0.0, min(100.0, (bat_kwh / cfg.capacity_kwh) * 100.0))
        self.state.soc_pct = new_soc_pct
        self.state.last_power_w = ac_power_w

        return SimulationStepResult(
            dt_hours=dt_hours,
            action=action,
            ac_power_w=ac_power_w,
            charged_ac_kwh=charged_ac_kwh,
            discharged_ac_kwh=discharged_ac_kwh,
            savings_delta_eur=savings_delta_eur,
            new_soc_pct=new_soc_pct,
            avg_stored_price_eur_kwh=self.state.avg_stored_price_eur_kwh,
        )
