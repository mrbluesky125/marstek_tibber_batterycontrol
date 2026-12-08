"""Live metering & real EUR savings accounting from physical Marstek + Shelly 3EM telemetry."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .models import BatteryStatus, ControllerConfig, SavingsState
from .savings import SavingsTracker

# Ignore tiny inverter standby noise below 15 W when accounting charge/discharge
_POWER_DEADBAND_W = 15.0
# Minimum sustained charge power to count as a real grid charge cycle (ignores BMS balancing trickle)
_CHARGE_CYCLE_MIN_POWER_W = 100.0
# Minimum discharge energy in one step (30 Wh) to immediately close an active charge cycle
_CYCLE_END_DISCHARGE_KWH = 0.03
# Cap integration interval after HA restarts or long disconnects to prevent phantom spikes
_MAX_LIVE_STEP_HOURS = 0.25


@dataclass(frozen=True, slots=True)
class LiveMeteringResult:
    """Outcome of integrating one live measurement interval."""

    dt_hours: float
    measured_power_w: float
    charged_ac_kwh: float
    discharged_ac_kwh: float
    savings_delta_eur: float
    avg_stored_price_eur_kwh: float


class LiveMeteringTracker:
    """Tracks real EUR savings and weighted stored-energy cost in live operation.

    Completely decoupled from the dry-run BatterySimulator so simulated numbers
    never contaminate real financial accounting.
    """

    def __init__(self, tracker: SavingsTracker | None = None) -> None:
        """Initialize live metering around a dedicated SavingsTracker."""
        self.tracker = tracker if tracker is not None else SavingsTracker()

    @property
    def state(self) -> SavingsState:
        """Return the persistent live SavingsState."""
        return self.tracker.state

    def step(
        self,
        *,
        now: datetime,
        battery_status: BatteryStatus,
        price_eur_kwh: float | None,
        grid_power_w: float | None,
        config: ControllerConfig,
    ) -> LiveMeteringResult:
        """Integrate measured Marstek power over [last_updated, now] into live savings.

        Sign conventions:
        - ``battery_status.power_w``: positive = charging from grid, negative = discharging.
        - ``grid_power_w`` (Shelly 3EM): positive = grid import, negative = grid export.
        - True household load is reconstructed as ``max(0, grid_power_w - battery_power_w)``.
        """
        cfg = config.sanitized()
        self.tracker.ensure_daily_reset(now)

        if not battery_status.available or battery_status.power_w is None:
            # Do not integrate across unavailable periods; reset anchor timestamp
            self.state.last_updated = now
            self.state.last_power_w = 0.0
            return LiveMeteringResult(
                dt_hours=0.0,
                measured_power_w=0.0,
                charged_ac_kwh=0.0,
                discharged_ac_kwh=0.0,
                savings_delta_eur=0.0,
                avg_stored_price_eur_kwh=self.state.avg_stored_price_eur_kwh,
            )

        self.tracker.initialize_stored_price_if_needed(
            price_eur_kwh, cfg.round_trip_efficiency
        )

        prev_soc = self.state.soc_pct
        measured_soc = battery_status.soc if battery_status.soc is not None else prev_soc
        measured_power_w = float(battery_status.power_w)
        last_ts = self.state.last_updated
        self.state.last_updated = now
        self.state.soc_pct = max(0.0, min(100.0, float(measured_soc)))
        self.state.last_power_w = measured_power_w

        if last_ts is None or price_eur_kwh is None:
            return LiveMeteringResult(
                dt_hours=0.0,
                measured_power_w=measured_power_w,
                charged_ac_kwh=0.0,
                discharged_ac_kwh=0.0,
                savings_delta_eur=0.0,
                avg_stored_price_eur_kwh=self.state.avg_stored_price_eur_kwh,
            )

        dt_seconds = (now - last_ts).total_seconds()
        if dt_seconds <= 0.0:
            return LiveMeteringResult(
                dt_hours=0.0,
                measured_power_w=measured_power_w,
                charged_ac_kwh=0.0,
                discharged_ac_kwh=0.0,
                savings_delta_eur=0.0,
                avg_stored_price_eur_kwh=self.state.avg_stored_price_eur_kwh,
            )

        dt_hours = min(dt_seconds / 3600.0, _MAX_LIVE_STEP_HOURS)

        charged_ac_kwh = 0.0
        discharged_ac_kwh = 0.0
        savings_delta_eur = 0.0

        if measured_power_w > _POWER_DEADBAND_W:
            charged_ac_kwh = (measured_power_w / 1000.0) * dt_hours
            self.tracker.record_charge(
                ac_charged_kwh=charged_ac_kwh,
                price_eur_kwh=price_eur_kwh,
                prev_soc_pct=prev_soc,
                capacity_kwh=cfg.capacity_kwh,
                min_soc_pct=cfg.min_soc_pct,
                round_trip_efficiency=cfg.round_trip_efficiency,
            )
            self.tracker.update_charge_cycle_state(
                is_charging=(measured_power_w >= _CHARGE_CYCLE_MIN_POWER_W),
                is_discharging=False,
                now=now,
            )
        elif measured_power_w < -_POWER_DEADBAND_W:
            discharged_ac_kwh = (abs(measured_power_w) / 1000.0) * dt_hours
            savings_delta_eur = self.tracker.record_discharge(
                ac_discharged_kwh=discharged_ac_kwh,
                price_eur_kwh=price_eur_kwh,
            )
            self.tracker.update_charge_cycle_state(
                is_charging=False,
                is_discharging=(discharged_ac_kwh >= _CYCLE_END_DISCHARGE_KWH),
                now=now,
            )
        else:
            self.tracker.update_charge_cycle_state(
                is_charging=False,
                is_discharging=False,
                now=now,
            )

        # Reconstruct real house consumption from Shelly 3EM net grid power + battery flow:
        # grid_import = house_load + battery_charge - battery_discharge
        # => house_load = grid_import - battery_power_w
        if grid_power_w is not None:
            reconstructed_house_w = max(0.0, float(grid_power_w) - measured_power_w)
            house_load_kwh = (reconstructed_house_w / 1000.0) * dt_hours
            self.tracker.record_grid_comparison(
                house_load_kwh=house_load_kwh,
                ac_charged_kwh=charged_ac_kwh,
                ac_discharged_kwh=discharged_ac_kwh,
                price_eur_kwh=price_eur_kwh,
            )

        return LiveMeteringResult(
            dt_hours=dt_hours,
            measured_power_w=measured_power_w,
            charged_ac_kwh=charged_ac_kwh,
            discharged_ac_kwh=discharged_ac_kwh,
            savings_delta_eur=savings_delta_eur,
            avg_stored_price_eur_kwh=self.state.avg_stored_price_eur_kwh,
        )

    def pause(self) -> None:
        """Clear timestamp anchor when switching back to simulation so live dt won't jump."""
        self.state.last_updated = None
        self.state.last_power_w = 0.0
