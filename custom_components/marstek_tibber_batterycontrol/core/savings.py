"""Economic accounting & weighted stored-energy cost tracker."""

from __future__ import annotations

import math
from datetime import datetime

from .models import SavingsState


def split_efficiency(round_trip_efficiency: float) -> tuple[float, float]:
    """Split round-trip efficiency symmetrically into charge and discharge efficiency."""
    eta_rt = max(0.50, min(1.00, float(round_trip_efficiency)))
    one_way = math.sqrt(eta_rt)
    return one_way, one_way


class SavingsTracker:
    """Tracks weighted effective stored-energy cost and realized savings in EUR.

    The weighted stored price ``avg_stored_price_eur_kwh`` represents the effective
    purchase cost per *deliverable AC kWh* stored in the battery (already accounting
    for round-trip conversion losses). As a result, when discharging ``e_out_kwh``
    at electricity price ``p_now``, the exact net financial saving is:

        savings = e_out_kwh * (p_now - avg_stored_price_eur_kwh)
    """

    def __init__(self, state: SavingsState | None = None) -> None:
        """Initialize the tracker with an existing or fresh SavingsState."""
        self.state = state if state is not None else SavingsState()

    def ensure_daily_reset(self, now: datetime) -> None:
        """Reset daily, monthly, and yearly counters when new calendar periods begin."""
        day_key = now.date().isoformat()
        month_key = now.strftime("%Y-%m")
        year_key = str(now.year)

        if self.state.first_recorded_at is None:
            self.state.first_recorded_at = now

        if self.state.last_reset_date is None:
            self.state.last_reset_date = day_key
        elif self.state.last_reset_date != day_key:
            self.state.daily_savings_eur = 0.0
            self.state.daily_charged_kwh = 0.0
            self.state.daily_discharged_kwh = 0.0
            self.state.daily_house_load_kwh = 0.0
            self.state.daily_cost_without_battery_eur = 0.0
            self.state.daily_cost_with_battery_eur = 0.0
            self.state.daily_charge_cycles = 0
            self.state.in_charge_cycle = False
            self.state.last_charge_at = None
            self.state.last_reset_date = day_key

        if self.state.last_reset_month is None:
            self.state.last_reset_month = month_key
        elif self.state.last_reset_month != month_key:
            self.state.monthly_savings_eur = 0.0
            self.state.last_reset_month = month_key

        if self.state.last_reset_year is None:
            self.state.last_reset_year = year_key
        elif self.state.last_reset_year != year_key:
            self.state.yearly_savings_eur = 0.0
            self.state.last_reset_year = year_key

    def update_charge_cycle_state(
        self,
        *,
        is_charging: bool,
        is_discharging: bool = False,
        now: datetime | None = None,
        idle_gap_seconds: float = 900.0,
    ) -> None:
        """Track discrete daily charge cycle starts with glitch-resistant hysteresis.

        A running charge cycle ends immediately when meaningful discharging begins,
        or once continuous non-charging lasts at least ``idle_gap_seconds`` (default
        15 min). Short UDP/Wi-Fi dropouts or brief 0 W pauses never split a single
        charge session into multiple fake daily cycles.
        """
        if is_charging:
            if not self.state.in_charge_cycle:
                self.state.daily_charge_cycles += 1
                self.state.in_charge_cycle = True
            if now is not None:
                self.state.last_charge_at = now
            return

        if not self.state.in_charge_cycle:
            return

        if is_discharging or now is None or self.state.last_charge_at is None:
            self.state.in_charge_cycle = False
            return

        if (now - self.state.last_charge_at).total_seconds() >= idle_gap_seconds:
            self.state.in_charge_cycle = False

    def initialize_stored_price_if_needed(
        self, reference_price_eur_kwh: float | None, round_trip_efficiency: float
    ) -> None:
        """Set a fair initial stored-energy cost once so initial SoC creates no fake savings."""
        if self.state.initialized_from_price or reference_price_eur_kwh is None:
            return
        eta_rt = max(0.50, min(1.00, round_trip_efficiency))
        self.state.avg_stored_price_eur_kwh = reference_price_eur_kwh / eta_rt
        self.state.initialized_from_price = True

    def record_charge(
        self,
        *,
        ac_charged_kwh: float,
        price_eur_kwh: float,
        prev_soc_pct: float,
        capacity_kwh: float,
        min_soc_pct: float,
        round_trip_efficiency: float,
    ) -> None:
        """Update weighted stored energy cost and energy counters after charging."""
        if ac_charged_kwh <= 0.0:
            return

        _, eta_dis = split_efficiency(round_trip_efficiency)
        eta_rt = max(0.50, min(1.00, round_trip_efficiency))

        # Deliverable AC kWh already available above min_soc before this charge step
        prev_usable_bat_kwh = max(0.0, (prev_soc_pct - min_soc_pct) / 100.0 * capacity_kwh)
        prev_deliverable_kwh = prev_usable_bat_kwh * eta_dis

        # New deliverable AC kWh added by this charge step
        added_deliverable_kwh = ac_charged_kwh * eta_rt
        added_cost_eur = ac_charged_kwh * price_eur_kwh

        total_deliverable_kwh = prev_deliverable_kwh + added_deliverable_kwh
        if total_deliverable_kwh > 1e-9:
            prev_cost_eur = prev_deliverable_kwh * self.state.avg_stored_price_eur_kwh
            self.state.avg_stored_price_eur_kwh = (
                prev_cost_eur + added_cost_eur
            ) / total_deliverable_kwh

        self.state.daily_charged_kwh += ac_charged_kwh
        self.state.total_charged_kwh += ac_charged_kwh

    def record_discharge(
        self,
        *,
        ac_discharged_kwh: float,
        price_eur_kwh: float,
    ) -> float:
        """Update realized EUR savings (daily, monthly, yearly, total) and energy counters.

        Returns the realized net savings delta in EUR for this step.
        """
        if ac_discharged_kwh <= 0.0:
            return 0.0

        savings_delta = ac_discharged_kwh * (
            price_eur_kwh - self.state.avg_stored_price_eur_kwh
        )
        self.state.daily_discharged_kwh += ac_discharged_kwh
        self.state.total_discharged_kwh += ac_discharged_kwh
        self.state.daily_savings_eur += savings_delta
        self.state.monthly_savings_eur += savings_delta
        self.state.yearly_savings_eur += savings_delta
        self.state.total_savings_eur += savings_delta
        return savings_delta

    def record_grid_comparison(
        self,
        *,
        house_load_kwh: float,
        ac_charged_kwh: float,
        ac_discharged_kwh: float,
        price_eur_kwh: float,
    ) -> None:
        """Track daily and cumulative grid cost comparison (without battery vs. with battery)."""
        load_kwh = max(0.0, house_load_kwh)
        cost_without = load_kwh * price_eur_kwh
        net_grid_with_battery = max(0.0, load_kwh - ac_discharged_kwh) + ac_charged_kwh
        cost_with = net_grid_with_battery * price_eur_kwh
        self.state.daily_house_load_kwh += load_kwh
        self.state.total_house_load_kwh += load_kwh
        self.state.daily_cost_without_battery_eur += cost_without
        self.state.daily_cost_with_battery_eur += cost_with
        self.state.total_cost_without_battery_eur += cost_without
        self.state.total_cost_with_battery_eur += cost_with

    def reset(self, *, initial_soc_pct: float = 20.0, reference_price_eur_kwh: float | None = None, round_trip_efficiency: float = 0.80) -> None:
        """Reset all simulation and savings counters."""
        eta_rt = max(0.50, min(1.00, round_trip_efficiency))
        stored_price = (
            reference_price_eur_kwh / eta_rt if reference_price_eur_kwh is not None else 0.25
        )
        self.state = SavingsState(
            soc_pct=initial_soc_pct,
            avg_stored_price_eur_kwh=stored_price,
            initialized_from_price=reference_price_eur_kwh is not None,
        )
