"""Extensible price-based battery optimization strategies."""

from __future__ import annotations

import math
from collections import deque
from datetime import datetime
from typing import Protocol

from .models import (
    ControlAction,
    ControllerConfig,
    OptimizationContext,
    OptimizationPlan,
    PlannedWindow,
    PlanSlot,
    PriceSlot,
)
from .savings import split_efficiency

# Small tie-breaking penalty (EUR) to prefer HOLD over zero-profit toggling.
# Early-slot preference is strictly smaller so it only breaks ties among equally profitable slots.
_SWITCH_TIE_BREAK_EUR = 1e-4
_EARLY_SLOT_BONUS_EUR = 1e-7
_SOC_STEP_PCT = 0.5


class OptimizationStrategy(Protocol):
    """Protocol for pluggable battery control strategies.

    Future versions can implement PV-forecast or load-profile aware strategies
    by fulfilling this single method without changing the coordinator or drivers.
    """

    def plan(
        self,
        *,
        now: datetime,
        prices: list[PriceSlot],
        current_soc_pct: float,
        stored_energy_price_eur_kwh: float | None,
        config: ControllerConfig,
        context: OptimizationContext | None = None,
    ) -> OptimizationPlan:
        """Compute an optimal action schedule over the available price horizon."""


class SpreadSlotStrategy:
    """Causal dynamic-programming arbitrage strategy over 15-min or 1-hour price slots.

    Features:
    - Strictly causal: never schedules a discharge before enough energy is available.
    - Accounts for round-trip efficiency, battery cycle wear cost, and minimum profit margin.
    - Preserves already-stored energy against discharging below its weighted purchase cost.
    - Supports multiple profitable charge/discharge cycles per day (e.g. night dip + solar dip).
    - Exploits negative electricity prices automatically when SoC headroom exists.
    """

    def __init__(self, soc_step_pct: float = _SOC_STEP_PCT) -> None:
        """Initialize the strategy with a SoC discretization step in percent."""
        self._soc_step_pct = max(0.25, min(5.0, soc_step_pct))

    def plan(
        self,
        *,
        now: datetime,
        prices: list[PriceSlot],
        current_soc_pct: float,
        stored_energy_price_eur_kwh: float | None,
        config: ControllerConfig,
        context: OptimizationContext | None = None,
    ) -> OptimizationPlan:
        """Compute the optimal battery schedule from now through the end of known prices."""
        cfg = config.sanitized()
        sorted_prices = sorted(prices, key=lambda s: s.starts_at)

        # Price statistics for today's calendar day (using the timezone of the prices / now)
        today_prices = [s for s in sorted_prices if s.starts_at.date() == now.date()]
        stat_pool = today_prices or sorted_prices
        cheapest_price = min((s.total for s in stat_pool), default=None)
        most_expensive_price = max((s.total for s in stat_pool), default=None)
        daily_spread = (
            (most_expensive_price - cheapest_price)
            if cheapest_price is not None and most_expensive_price is not None
            else None
        )

        # Relevant horizon: active slot + all future slots
        horizon = [s for s in sorted_prices if s.ends_at > now]
        current_slot = next((s for s in horizon if s.contains(now)), None)
        current_price = current_slot.total if current_slot is not None else (
            horizon[0].total if horizon else None
        )

        break_even_price = self._compute_break_even_price(
            current_soc_pct=current_soc_pct,
            stored_energy_price_eur_kwh=stored_energy_price_eur_kwh,
            cheapest_future_price=min((s.total for s in horizon), default=cheapest_price),
            config=cfg,
        )

        if not cfg.controller_enabled:
            return OptimizationPlan(
                generated_at=now,
                current_action=ControlAction.IDLE,
                current_reason="Controller is disabled",
                current_price_eur_kwh=current_price,
                break_even_discharge_price_eur_kwh=break_even_price,
                cheapest_price_eur_kwh=cheapest_price,
                most_expensive_price_eur_kwh=most_expensive_price,
                daily_spread_eur_kwh=daily_spread,
                next_charge_start=None,
                next_discharge_start=None,
                expected_profit_eur=0.0,
                slots=[],
            )

        if not horizon:
            return OptimizationPlan(
                generated_at=now,
                current_action=ControlAction.HOLD,
                current_reason="No price forecast available",
                current_price_eur_kwh=None,
                break_even_discharge_price_eur_kwh=break_even_price,
                cheapest_price_eur_kwh=cheapest_price,
                most_expensive_price_eur_kwh=most_expensive_price,
                daily_spread_eur_kwh=daily_spread,
                next_charge_start=None,
                next_discharge_start=None,
                expected_profit_eur=0.0,
                slots=[],
            )

        plan_slots, expected_profit = self._solve_dp(
            horizon=horizon,
            current_soc_pct=current_soc_pct,
            stored_energy_price_eur_kwh=stored_energy_price_eur_kwh,
            config=cfg,
            context=context,
        )

        first = plan_slots[0]
        next_charge = next(
            (s.starts_at for s in plan_slots if s.action == ControlAction.CHARGE), None
        )
        next_discharge = next(
            (s.starts_at for s in plan_slots if s.action == ControlAction.DISCHARGE), None
        )
        windows = self._group_planned_windows(plan_slots)

        return OptimizationPlan(
            generated_at=now,
            current_action=first.action,
            current_reason=first.reason,
            current_price_eur_kwh=current_price,
            break_even_discharge_price_eur_kwh=break_even_price,
            cheapest_price_eur_kwh=cheapest_price,
            most_expensive_price_eur_kwh=most_expensive_price,
            daily_spread_eur_kwh=daily_spread,
            next_charge_start=next_charge,
            next_discharge_start=next_discharge,
            expected_profit_eur=round(expected_profit, 4),
            slots=plan_slots,
            windows=windows,
        )

    @staticmethod
    def _group_planned_windows(slots: list[PlanSlot]) -> list[PlannedWindow]:
        """Group contiguous CHARGE or DISCHARGE slots into human-readable time blocks."""
        windows: list[PlannedWindow] = []
        active_group: list[PlanSlot] = []

        def _flush() -> None:
            if not active_group:
                return
            prices = [s.price_eur_kwh for s in active_group]
            windows.append(
                PlannedWindow(
                    action=active_group[0].action,
                    starts_at=active_group[0].starts_at,
                    ends_at=active_group[-1].ends_at,
                    avg_price_eur_kwh=sum(prices) / len(prices),
                    min_price_eur_kwh=min(prices),
                    max_price_eur_kwh=max(prices),
                    target_soc_pct=active_group[-1].projected_soc_pct,
                    slot_count=len(active_group),
                )
            )
            active_group.clear()

        for slot in slots:
            if slot.action not in (ControlAction.CHARGE, ControlAction.DISCHARGE):
                _flush()
                continue
            if (
                active_group
                and active_group[-1].action == slot.action
                and active_group[-1].ends_at == slot.starts_at
            ):
                active_group.append(slot)
            else:
                _flush()
                active_group.append(slot)

        _flush()
        return windows

    @staticmethod
    def _compute_break_even_price(
        *,
        current_soc_pct: float,
        stored_energy_price_eur_kwh: float | None,
        cheapest_future_price: float | None,
        config: ControllerConfig,
    ) -> float | None:
        """Return the minimum discharge price (EUR/kWh) that breaks even economically."""
        extra_cost = config.cycle_cost_eur_kwh + config.min_profit_margin_eur_kwh
        has_usable_energy = current_soc_pct > config.min_soc_pct + 0.5

        if has_usable_energy and stored_energy_price_eur_kwh is not None:
            return round(stored_energy_price_eur_kwh + extra_cost, 5)
        if cheapest_future_price is not None:
            return round(
                (cheapest_future_price / config.round_trip_efficiency) + extra_cost, 5
            )
        return None

    def _solve_dp(
        self,
        *,
        horizon: list[PriceSlot],
        current_soc_pct: float,
        stored_energy_price_eur_kwh: float | None,
        config: ControllerConfig,
        context: OptimizationContext | None,
    ) -> tuple[list[PlanSlot], float]:
        """Solve the 1D finite-horizon battery scheduling problem via backward DP."""
        eta_chg, eta_dis = split_efficiency(config.round_trip_efficiency)
        step_pct = self._soc_step_pct
        step_bat_kwh = config.capacity_kwh * (step_pct / 100.0)

        min_idx = int(round(config.min_soc_pct / step_pct))
        max_idx = int(round(config.max_soc_pct / step_pct))
        if max_idx <= min_idx:
            max_idx = min_idx + 1

        # Clamp start SoC to allowable grid while preserving excess if SoC > max_soc
        clamped_start_soc = max(config.min_soc_pct, min(config.max_soc_pct, current_soc_pct))
        start_idx = int(round(clamped_start_soc / step_pct))
        start_idx = max(min_idx, min(max_idx, start_idx))

        num_states = max_idx - min_idx + 1
        num_steps = len(horizon)
        discharge_penalty = config.cycle_cost_eur_kwh + config.min_profit_margin_eur_kwh

        # Terminal value function V_T(idx):
        # Energy already present at t=0 (up to start_idx) is valued at its weighted effective
        # purchase cost so it will NEVER be discharged at a loss before horizon end.
        # Newly charged energy above start_idx has 0 terminal value, so the battery only
        # charges extra energy when a profitable later discharge exists (or price < 0).
        if stored_energy_price_eur_kwh is not None:
            keep_value_per_bat_kwh = max(0.0, eta_dis * stored_energy_price_eur_kwh)
        else:
            keep_value_per_bat_kwh = 0.0

        v_next = [0.0] * num_states
        for offset in range(num_states):
            idx = min_idx + offset
            kept_steps = max(0, min(idx, start_idx) - min_idx)
            v_next[offset] = kept_steps * step_bat_kwh * keep_value_per_bat_kwh

        # Policy table: action[t][offset] -> (ControlAction, next_offset)
        policy: list[list[tuple[ControlAction, int]]] = [
            [(ControlAction.HOLD, offset) for offset in range(num_states)]
            for _ in range(num_steps)
        ]

        # Precompute per-slot charge/discharge step sizes
        slot_charge_steps: list[int] = []
        slot_discharge_steps: list[int] = []
        slot_discharge_power_w: list[float] = []

        for slot in horizon:
            dt_h = slot.duration_hours or 0.25
            # Max internal battery energy added by charging for dt_h
            max_chg_bat_kwh = (config.max_charge_power_w / 1000.0) * dt_h * eta_chg
            chg_steps = max(1, int(round(max_chg_bat_kwh / step_bat_kwh)))

            # Expected house load during discharge (uses forecast if supplied, else config default)
            forecast_load_w = (
                context.load_forecast_w_by_slot.get(slot.starts_at)
                if context and context.load_forecast_w_by_slot
                else None
            )
            expected_load_w = (
                forecast_load_w
                if forecast_load_w is not None
                else config.assumed_discharge_load_w
            )
            eff_dis_w = max(0.0, min(expected_load_w, config.max_discharge_power_w))
            max_dis_bat_kwh = (eff_dis_w / 1000.0) * dt_h / eta_dis
            dis_steps = int(round(max_dis_bat_kwh / step_bat_kwh)) if eff_dis_w > 0 else 0
            if eff_dis_w > 0 and dis_steps == 0:
                dis_steps = 1

            slot_charge_steps.append(chg_steps)
            slot_discharge_steps.append(dis_steps)
            slot_discharge_power_w.append(eff_dis_w)

        # Backward induction from t = N-1 down to 0.
        # Using monotonic deques lets the battery charge/discharge any exact amount up to
        # the per-slot power limit in O(num_states) per step, preventing discrete overcharging.
        for t in range(num_steps - 1, -1, -1):
            price = horizon[t].total
            chg_steps = slot_charge_steps[t]
            dis_steps = slot_discharge_steps[t]
            early_bonus = (num_steps - t) * _EARLY_SLOT_BONUS_EUR
            v_curr = [0.0] * num_states
            pol_t = policy[t]

            # Precompute best CHARGE target j in [offset + 1, min(max, offset + chg_steps)]
            c_step = (step_bat_kwh / eta_chg) * price
            best_chg_val = [float("-inf")] * num_states
            best_chg_j = [-1] * num_states
            if chg_steps > 0:
                chg_dq: deque[tuple[int, float]] = deque()
                for offset in range(num_states - 2, -1, -1):
                    j_add = offset + 1
                    f_add = v_next[j_add] - j_add * c_step
                    # Strictly '>' keeps larger j (fuller charge) on exact ties
                    while chg_dq and f_add > chg_dq[-1][1]:
                        chg_dq.pop()
                    chg_dq.append((j_add, f_add))
                    while chg_dq and chg_dq[0][0] > offset + chg_steps:
                        chg_dq.popleft()
                    j_opt, f_opt = chg_dq[0]
                    best_chg_j[offset] = j_opt
                    best_chg_val[offset] = (
                        f_opt + offset * c_step - _SWITCH_TIE_BREAK_EUR + early_bonus
                    )

            # Precompute best DISCHARGE target j in [max(0, offset - dis_steps), offset - 1]
            r_step = step_bat_kwh * eta_dis * (price - discharge_penalty)
            best_dis_val = [float("-inf")] * num_states
            best_dis_j = [-1] * num_states
            if dis_steps > 0:
                dis_dq: deque[tuple[int, float]] = deque()
                for offset in range(1, num_states):
                    j_add = offset - 1
                    g_add = v_next[j_add] - j_add * r_step
                    # Strictly '>' keeps smaller j (fuller discharge) on exact ties
                    while dis_dq and g_add > dis_dq[-1][1]:
                        dis_dq.pop()
                    dis_dq.append((j_add, g_add))
                    while dis_dq and dis_dq[0][0] < offset - dis_steps:
                        dis_dq.popleft()
                    j_opt, g_opt = dis_dq[0]
                    best_dis_j[offset] = j_opt
                    best_dis_val[offset] = (
                        g_opt + offset * r_step - _SWITCH_TIE_BREAK_EUR + early_bonus
                    )

            for offset in range(num_states):
                best_val = v_next[offset]
                best_action = ControlAction.HOLD
                best_next = offset

                if best_chg_val[offset] > best_val:
                    best_val = best_chg_val[offset]
                    best_action = ControlAction.CHARGE
                    best_next = best_chg_j[offset]

                if best_dis_val[offset] > best_val:
                    best_val = best_dis_val[offset]
                    best_action = ControlAction.DISCHARGE
                    best_next = best_dis_j[offset]

                v_curr[offset] = best_val
                pol_t[offset] = (best_action, best_next)

            v_next = v_curr

        # Baseline value if we simply HOLD through the entire horizon
        start_offset = start_idx - min_idx
        baseline_hold_val = max(0, start_idx - min_idx) * step_bat_kwh * keep_value_per_bat_kwh
        expected_profit = max(0.0, v_next[start_offset] - baseline_hold_val)

        # Forward pass: reconstruct optimal schedule & projected SoC curve
        plan_slots: list[PlanSlot] = []
        curr_off = start_offset
        for t, slot in enumerate(horizon):
            action, next_off = policy[t][curr_off]
            dt_h = slot.duration_hours or 0.25
            projected_soc = (min_idx + next_off) * step_pct
            if action == ControlAction.CHARGE:
                delta_bat_kwh = (next_off - curr_off) * step_bat_kwh
                ac_w = min(config.max_charge_power_w, (delta_bat_kwh / eta_chg / dt_h) * 1000.0)
                target_power = round(ac_w, 1)
                reason = (
                    f"Negative price ({slot.total:.4f} EUR/kWh) – charging"
                    if slot.total < 0
                    else f"Low-price charge window ({slot.total:.4f} EUR/kWh)"
                )
            elif action == ControlAction.DISCHARGE:
                delta_bat_kwh = (curr_off - next_off) * step_bat_kwh
                ac_w = min(slot_discharge_power_w[t], (delta_bat_kwh * eta_dis / dt_h) * 1000.0)
                target_power = -round(ac_w, 1)
                reason = f"High-price discharge window ({slot.total:.4f} EUR/kWh)"
            else:
                target_power = 0.0
                if curr_off == num_states - 1 and slot.total < 0:
                    reason = "Battery at max SoC"
                elif curr_off == 0:
                    reason = "Holding at min SoC (waiting for profitable spread)"
                else:
                    reason = f"Holding charge for higher prices ({slot.total:.4f} EUR/kWh)"

            plan_slots.append(
                PlanSlot(
                    starts_at=slot.starts_at,
                    ends_at=slot.ends_at,
                    price_eur_kwh=slot.total,
                    action=action,
                    target_power_w=target_power,
                    projected_soc_pct=round(min(100.0, max(0.0, projected_soc)), 2),
                    reason=reason,
                )
            )
            curr_off = next_off

        # Handle edge case where actual SoC is already >= max_soc_pct or <= min_soc_pct
        if plan_slots:
            first = plan_slots[0]
            if first.action == ControlAction.CHARGE and current_soc_pct >= config.max_soc_pct - 0.1:
                plan_slots[0] = PlanSlot(
                    starts_at=first.starts_at,
                    ends_at=first.ends_at,
                    price_eur_kwh=first.price_eur_kwh,
                    action=ControlAction.HOLD,
                    target_power_w=0.0,
                    projected_soc_pct=round(current_soc_pct, 2),
                    reason="Battery already at max SoC",
                )
            elif (
                first.action == ControlAction.DISCHARGE
                and current_soc_pct <= config.min_soc_pct + 0.1
            ):
                plan_slots[0] = PlanSlot(
                    starts_at=first.starts_at,
                    ends_at=first.ends_at,
                    price_eur_kwh=first.price_eur_kwh,
                    action=ControlAction.HOLD,
                    target_power_w=0.0,
                    projected_soc_pct=round(current_soc_pct, 2),
                    reason="Battery already at min SoC",
                )

        # Ensure expected_profit is finite
        if not math.isfinite(expected_profit):
            expected_profit = 0.0

        return plan_slots, expected_profit
