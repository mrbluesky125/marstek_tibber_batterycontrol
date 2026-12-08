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

# Scale-invariant per-kWh tie-breakers:
# - _ENERGY_TIE_BREAK_EUR_KWH prevents zero-profit cycling regardless of slot count.
# - _EARLY_SLOT_BONUS_EUR_KWH (strictly smaller even over 200 slots) prefers contiguous
#   earlier execution within identical-price blocks without ever inducing unprofitable cycles.
_ENERGY_TIE_BREAK_EUR_KWH = 1e-4
_EARLY_SLOT_BONUS_EUR_KWH = 2e-7
_SOC_STEP_PCT = 1.0

# Typical German residential 24h load profile weights (hours 0..23), normalized to sum == 24.0
_RAW_HOURLY_LOAD_WEIGHTS: tuple[float, ...] = (
    # 00..05 night base load
    0.50, 0.50, 0.50, 0.50, 0.50, 0.50,
    # 06..09 morning peak
    1.20, 1.20, 1.20, 1.20,
    # 10..16 daytime
    0.95, 0.95, 0.95, 0.95, 0.95, 0.95, 0.95,
    # 17..21 evening peak
    1.65, 1.65, 1.65, 1.65, 1.65,
    # 22..23 late evening
    0.90, 0.90,
)
_WEIGHT_SCALE = 24.0 / sum(_RAW_HOURLY_LOAD_WEIGHTS)
HOURLY_LOAD_WEIGHTS: tuple[float, ...] = tuple(
    w * _WEIGHT_SCALE for w in _RAW_HOURLY_LOAD_WEIGHTS
)


def estimate_hourly_load_w(hour: int, daily_consumption_kwh: float) -> float:
    """Estimate realistic household power demand (W) for a given hour of day.

    Integrating ``estimate_hourly_load_w(h, daily_kwh)`` over ``h = 0..23``
    equals ``daily_consumption_kwh * 1000`` Wh exactly.
    """
    if daily_consumption_kwh <= 0.0:
        return 0.0
    avg_w = (daily_consumption_kwh * 1000.0) / 24.0
    return avg_w * HOURLY_LOAD_WEIGHTS[hour % 24]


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
    - Respects battery capacity (``capacity_kwh``), realistic daily household consumption
      (``daily_consumption_kwh`` via 24h load profile), and SoC limits.
    - Hard limit on discrete charge cycles per calendar day (``max_charge_cycles_per_day``,
      default 2) including cycles already started earlier today.
    - Accounts for round-trip efficiency, battery cycle wear cost, and minimum profit margin.
    - Preserves already-stored energy against discharging below its weighted purchase cost.
    - Exploits negative electricity prices automatically when SoC headroom & cycle budget allow.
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

        # Price statistics for today's calendar day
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

        used_today = max(0, context.charge_cycles_used_today) if context else 0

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
                planned_charge_cycles_today=used_today,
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
                planned_charge_cycles_today=used_today,
                slots=[],
            )

        plan_slots, expected_profit = self._solve_dp(
            horizon=horizon,
            current_soc_pct=current_soc_pct,
            stored_energy_price_eur_kwh=stored_energy_price_eur_kwh,
            config=cfg,
            context=context,
        )

        if cfg.dynamic_charge_pacing and plan_slots:
            plan_slots = self._apply_dynamic_charge_pacing(
                plan_slots=plan_slots,
                now=now,
                current_soc_pct=current_soc_pct,
                config=cfg,
            )

        first = plan_slots[0]
        next_charge = next(
            (s.starts_at for s in plan_slots if s.action == ControlAction.CHARGE), None
        )
        next_discharge = next(
            (s.starts_at for s in plan_slots if s.action == ControlAction.DISCHARGE), None
        )
        windows = self._group_planned_windows(plan_slots)

        today_date = horizon[0].starts_at.date()
        future_charge_windows_today = sum(
            1
            for w in windows
            if w.action == ControlAction.CHARGE and w.starts_at.date() == today_date
        )
        currently_charging = bool(context.currently_charging) if context else False
        # Avoid double-counting an already active charge block that continues into slot 0
        continuation_overlap = (
            1
            if (
                currently_charging
                and used_today > 0
                and plan_slots[0].action == ControlAction.CHARGE
            )
            else 0
        )
        total_cycles_today = used_today + max(
            0, future_charge_windows_today - continuation_overlap
        )

        recommended_charge_w: float | None = None
        if first.action == ControlAction.CHARGE:
            recommended_charge_w = (
                round(first.target_power_w, 1)
                if cfg.dynamic_charge_pacing and first.target_power_w > 0.0
                else round(cfg.max_charge_power_w, 1)
            )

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
            planned_charge_cycles_today=total_cycles_today,
            recommended_charge_power_w=recommended_charge_w,
            slots=plan_slots,
            windows=windows,
        )

    @staticmethod
    def _apply_dynamic_charge_pacing(
        *,
        plan_slots: list[PlanSlot],
        now: datetime,
        current_soc_pct: float,
        config: ControllerConfig,
    ) -> list[PlanSlot]:
        """Distribute each CHARGE block smoothly across flat-price valleys for gentler LFP charging.

        Expands a contiguous CHARGE block into immediately following same-day HOLD slots
        within 0.5 ct/kWh of the block's max charge price, then computes a steady AC charge
        power rounded to 50 W steps above an inverter-efficiency floor (600 W).
        """
        flat_tol = 0.005  # 0.5 ct/kWh
        min_eff_w = min(config.max_charge_power_w, 600.0)
        step_w = 50.0
        eta_chg, _ = split_efficiency(config.round_trip_efficiency)

        result = list(plan_slots)
        n = len(result)
        idx = 0

        while idx < n:
            if result[idx].action != ControlAction.CHARGE:
                idx += 1
                continue

            start = idx
            end = idx
            while (
                end + 1 < n
                and result[end + 1].action == ControlAction.CHARGE
                and result[end + 1].starts_at == result[end].ends_at
            ):
                end += 1

            start_soc = current_soc_pct if start == 0 else result[start - 1].projected_soc_pct
            target_soc = result[end].projected_soc_pct
            needed_bat_kwh = max(0.0, (target_soc - start_soc) / 100.0 * config.capacity_kwh)

            if needed_bat_kwh <= 1e-4:
                idx = end + 1
                continue

            max_block_price = max(result[k].price_eur_kwh for k in range(start, end + 1))
            expanded_end = end
            while expanded_end + 1 < n:
                nxt = result[expanded_end + 1]
                if (
                    nxt.action == ControlAction.HOLD
                    and nxt.starts_at == result[expanded_end].ends_at
                    and nxt.starts_at.date() == result[end].starts_at.date()
                    and nxt.price_eur_kwh <= max_block_price + flat_tol
                ):
                    expanded_end += 1
                else:
                    break

            durations_h: list[float] = []
            for k in range(start, expanded_end + 1):
                slot_k = result[k]
                if k == 0 and slot_k.starts_at <= now < slot_k.ends_at:
                    dt_h = max(0.02, (slot_k.ends_at - now).total_seconds() / 3600.0)
                else:
                    dt_h = max(0.02, (slot_k.ends_at - slot_k.starts_at).total_seconds() / 3600.0)
                durations_h.append(dt_h)

            total_window_h = sum(durations_h)
            if total_window_h <= 0.0:
                idx = expanded_end + 1
                continue

            total_ac_kwh = needed_bat_kwh / eta_chg
            raw_w = (total_ac_kwh / total_window_h) * 1000.0
            paced_w = math.ceil(raw_w / step_w) * step_w
            paced_w = min(config.max_charge_power_w, max(min_eff_w, paced_w))

            is_gently_paced = paced_w < config.max_charge_power_w - 25.0
            base_reason = result[start].reason

            soc = start_soc
            for offset, k in enumerate(range(start, expanded_end + 1)):
                slot_k = result[k]
                dt_h = durations_h[offset]
                remaining_bat_kwh = max(0.0, (target_soc - soc) / 100.0 * config.capacity_kwh)
                if remaining_bat_kwh <= 1e-4:
                    result[k] = PlanSlot(
                        starts_at=slot_k.starts_at,
                        ends_at=slot_k.ends_at,
                        price_eur_kwh=slot_k.price_eur_kwh,
                        action=ControlAction.HOLD,
                        target_power_w=0.0,
                        projected_soc_pct=round(target_soc, 2),
                        reason=slot_k.reason if slot_k.action == ControlAction.HOLD else "Target SoC reached",
                    )
                    continue

                max_add_bat_kwh = (paced_w / 1000.0) * dt_h * eta_chg
                added_bat_kwh = min(remaining_bat_kwh, max_add_bat_kwh)
                soc = min(target_soc, soc + (added_bat_kwh / config.capacity_kwh) * 100.0)

                reason = slot_k.reason if slot_k.action == ControlAction.CHARGE else base_reason
                if is_gently_paced and "paced" not in reason:
                    reason = f"{reason} (paced {paced_w:.0f} W)"

                result[k] = PlanSlot(
                    starts_at=slot_k.starts_at,
                    ends_at=slot_k.ends_at,
                    price_eur_kwh=slot_k.price_eur_kwh,
                    action=ControlAction.CHARGE,
                    target_power_w=round(paced_w, 1),
                    projected_soc_pct=round(min(100.0, max(0.0, soc)), 2),
                    reason=reason,
                )

            idx = expanded_end + 1

        return result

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

    @staticmethod
    def _expected_slot_load_w(
        slot: PriceSlot,
        config: ControllerConfig,
        context: OptimizationContext | None,
    ) -> float:
        """Determine expected household load (W) for a slot from forecast or daily consumption."""
        if context and context.load_forecast_w_by_slot:
            explicit = context.load_forecast_w_by_slot.get(slot.starts_at)
            if explicit is not None:
                return max(0.0, float(explicit))
        if config.daily_consumption_kwh > 0.0:
            return estimate_hourly_load_w(slot.starts_at.hour, config.daily_consumption_kwh)
        return config.assumed_discharge_load_w

    @staticmethod
    def _best_charge_transitions(
        target_v: list[float],
        *,
        num_states: int,
        chg_steps: int,
        c_step: float,
    ) -> tuple[list[float], list[int]]:
        """Compute best CHARGE target j in [offset+1, min(max, offset+chg_steps)] in O(N)."""
        best_val = [float("-inf")] * num_states
        best_j = [-1] * num_states
        if chg_steps <= 0:
            return best_val, best_j

        dq: deque[tuple[int, float]] = deque()
        for offset in range(num_states - 2, -1, -1):
            j_add = offset + 1
            f_add = target_v[j_add] - j_add * c_step
            # Strictly '>' keeps larger j (fuller charge) on exact ties
            while dq and f_add > dq[-1][1]:
                dq.pop()
            dq.append((j_add, f_add))
            while dq and dq[0][0] > offset + chg_steps:
                dq.popleft()
            j_opt, f_opt = dq[0]
            best_j[offset] = j_opt
            best_val[offset] = f_opt + offset * c_step
        return best_val, best_j

    @staticmethod
    def _best_discharge_transitions(
        target_v: list[float],
        *,
        num_states: int,
        dis_steps: int,
        r_step: float,
    ) -> tuple[list[float], list[int]]:
        """Compute best DISCHARGE target j in [max(0, offset-dis_steps), offset-1] in O(N)."""
        best_val = [float("-inf")] * num_states
        best_j = [-1] * num_states
        if dis_steps <= 0:
            return best_val, best_j

        dq: deque[tuple[int, float]] = deque()
        for offset in range(1, num_states):
            j_add = offset - 1
            g_add = target_v[j_add] - j_add * r_step
            # Strictly '>' keeps smaller j (fuller discharge) on exact ties
            while dq and g_add > dq[-1][1]:
                dq.pop()
            dq.append((j_add, g_add))
            while dq and dq[0][0] < offset - dis_steps:
                dq.popleft()
            j_opt, g_opt = dq[0]
            best_j[offset] = j_opt
            best_val[offset] = g_opt + offset * r_step
        return best_val, best_j

    def _solve_dp(
        self,
        *,
        horizon: list[PriceSlot],
        current_soc_pct: float,
        stored_energy_price_eur_kwh: float | None,
        config: ControllerConfig,
        context: OptimizationContext | None,
    ) -> tuple[list[PlanSlot], float]:
        """Solve the cycle-constrained finite-horizon DP via backward induction.

        State at step t is (cycles_used_today, is_currently_charging, soc_offset) where:
        - cycles_used_today in 0..M counts discrete charge blocks started on day(t)
        - is_currently_charging in {0, 1} allows continuing an active charge block without
          consuming an additional daily cycle
        - daily counters reset cleanly to (0, 0) at midnight calendar-day boundaries.
        """
        eta_chg, eta_dis = split_efficiency(config.round_trip_efficiency)
        step_pct = self._soc_step_pct
        step_bat_kwh = config.capacity_kwh * (step_pct / 100.0)
        max_cycles = config.max_charge_cycles_per_day

        min_idx = int(round(config.min_soc_pct / step_pct))
        max_idx = int(round(config.max_soc_pct / step_pct))
        if max_idx <= min_idx:
            max_idx = min_idx + 1

        clamped_start_soc = max(config.min_soc_pct, min(config.max_soc_pct, current_soc_pct))
        start_idx = max(min_idx, min(max_idx, int(round(clamped_start_soc / step_pct))))

        num_states = max_idx - min_idx + 1
        num_steps = len(horizon)
        discharge_penalty = config.cycle_cost_eur_kwh + config.min_profit_margin_eur_kwh

        # Terminal value preserves already-stored energy at its effective purchase cost
        keep_value_per_bat_kwh = (
            max(0.0, eta_dis * stored_energy_price_eur_kwh)
            if stored_energy_price_eur_kwh is not None
            else 0.0
        )
        base_terminal = [
            max(0, min(min_idx + offset, start_idx) - min_idx)
            * step_bat_kwh
            * keep_value_per_bat_kwh
            for offset in range(num_states)
        ]

        # Value table v_next[c][chg][offset] for c in 0..max_cycles, chg in {0, 1}
        v_next: list[list[list[float]]] = [
            [list(base_terminal), list(base_terminal)] for _ in range(max_cycles + 1)
        ]

        # Policy table: policy[t][c][chg][offset] -> (action, next_c, next_chg, next_offset)
        policy: list[list[list[list[tuple[ControlAction, int, int, int]]]]] = []

        # Precompute per-slot step sizes & day boundary flags
        slot_charge_steps: list[int] = []
        slot_discharge_steps: list[int] = []
        slot_discharge_power_w: list[float] = []
        same_day_next: list[bool] = []

        for idx, slot in enumerate(horizon):
            dt_h = slot.duration_hours or 0.25
            max_chg_bat_kwh = (config.max_charge_power_w / 1000.0) * dt_h * eta_chg
            chg_steps = max(1, int(round(max_chg_bat_kwh / step_bat_kwh)))

            expected_load_w = self._expected_slot_load_w(slot, config, context)
            eff_dis_w = max(0.0, min(expected_load_w, config.max_discharge_power_w))
            max_dis_bat_kwh = (eff_dis_w / 1000.0) * dt_h / eta_dis
            dis_steps = int(round(max_dis_bat_kwh / step_bat_kwh)) if eff_dis_w > 0 else 0
            if eff_dis_w > 0 and dis_steps == 0:
                dis_steps = 1

            slot_charge_steps.append(chg_steps)
            slot_discharge_steps.append(dis_steps)
            slot_discharge_power_w.append(eff_dis_w)
            same_day_next.append(
                idx + 1 < num_steps
                and horizon[idx + 1].starts_at.date() == slot.starts_at.date()
            )

        # Allocate policy storage in reverse order, then reverse once at the end
        rev_policy: list[list[list[list[tuple[ControlAction, int, int, int]]]]] = []

        for t in range(num_steps - 1, -1, -1):
            price = horizon[t].total
            chg_steps = slot_charge_steps[t]
            dis_steps = slot_discharge_steps[t]
            early_eur_kwh = min(
                _ENERGY_TIE_BREAK_EUR_KWH * 0.4,
                (num_steps - t) * _EARLY_SLOT_BONUS_EUR_KWH,
            )
            same_day = same_day_next[t]

            c_step = (step_bat_kwh / eta_chg) * (
                price + _ENERGY_TIE_BREAK_EUR_KWH - early_eur_kwh
            )
            r_step = (
                step_bat_kwh
                * eta_dis
                * (price - discharge_penalty - _ENERGY_TIE_BREAK_EUR_KWH + early_eur_kwh)
            )

            # Precompute O(N) deque tables per distinct destination layer at t+1
            if same_day:
                dis_tables = [
                    self._best_discharge_transitions(
                        v_next[c][0],
                        num_states=num_states,
                        dis_steps=dis_steps,
                        r_step=r_step,
                    )
                    for c in range(max_cycles + 1)
                ]
                chg_tables: list[tuple[list[float], list[int]] | None] = [None] * (
                    max_cycles + 1
                )
                for c_dest in range(1, max_cycles + 1):
                    chg_tables[c_dest] = self._best_charge_transitions(
                        v_next[c_dest][1],
                        num_states=num_states,
                        chg_steps=chg_steps,
                        c_step=c_step,
                    )
            else:
                reset_dis = self._best_discharge_transitions(
                    v_next[0][0],
                    num_states=num_states,
                    dis_steps=dis_steps,
                    r_step=r_step,
                )
                reset_chg = self._best_charge_transitions(
                    v_next[0][0],
                    num_states=num_states,
                    chg_steps=chg_steps,
                    c_step=c_step,
                )
                dis_tables = [reset_dis] * (max_cycles + 1)
                chg_tables = [reset_chg] * (max_cycles + 1)

            v_curr: list[list[list[float]]] = []
            pol_t: list[list[list[tuple[ControlAction, int, int, int]]]] = []

            for c in range(max_cycles + 1):
                nc_idle = c if same_day else 0
                v_hold_layer = v_next[nc_idle][0]
                dis_vals, dis_js = dis_tables[c]

                c_vals: list[list[float]] = []
                c_pol: list[list[tuple[ControlAction, int, int, int]]] = []

                for chg in (0, 1):
                    # Determine whether CHARGE is permitted from (c, chg) and which target cycle it uses
                    if chg == 1 and c >= 1:
                        can_charge = True
                        target_c = c
                    elif chg == 0 and c < max_cycles:
                        can_charge = True
                        target_c = c + 1
                    else:
                        can_charge = False
                        target_c = -1

                    chg_vals: list[float] | None = None
                    chg_js: list[int] | None = None
                    nc_chg = (target_c if same_day else 0) if can_charge else 0
                    nchg_chg = 1 if same_day else 0
                    if can_charge and chg_tables[target_c] is not None:
                        chg_vals, chg_js = chg_tables[target_c]  # type: ignore[misc]

                    row_v = [0.0] * num_states
                    row_p: list[tuple[ControlAction, int, int, int]] = [
                        (ControlAction.HOLD, nc_idle, 0, 0)
                    ] * num_states

                    for offset in range(num_states):
                        best_val = v_hold_layer[offset]
                        best_act = ControlAction.HOLD
                        best_nc = nc_idle
                        best_nchg = 0
                        best_noff = offset

                        if chg_vals is not None and chg_js is not None:
                            vc = chg_vals[offset]
                            if vc > best_val:
                                best_val = vc
                                best_act = ControlAction.CHARGE
                                best_nc = nc_chg
                                best_nchg = nchg_chg
                                best_noff = chg_js[offset]

                        vd = dis_vals[offset]
                        if vd > best_val:
                            best_val = vd
                            best_act = ControlAction.DISCHARGE
                            best_nc = nc_idle
                            best_nchg = 0
                            best_noff = dis_js[offset]

                        row_v[offset] = best_val
                        row_p[offset] = (best_act, best_nc, best_nchg, best_noff)

                    c_vals.append(row_v)
                    c_pol.append(row_p)

                v_curr.append(c_vals)
                pol_t.append(c_pol)

            v_next = v_curr
            rev_policy.append(pol_t)

        policy = list(reversed(rev_policy))

        # Initial cycle state at t = 0
        used_today = max(0, context.charge_cycles_used_today) if context else 0
        start_c = min(max_cycles, used_today)
        start_chg = (
            1
            if (context and context.currently_charging and start_c >= 1)
            else 0
        )
        start_offset = start_idx - min_idx

        baseline_hold_val = base_terminal[start_offset]
        expected_profit = max(0.0, v_next[start_c][start_chg][start_offset] - baseline_hold_val)

        # Forward pass: reconstruct optimal schedule & projected SoC curve
        plan_slots: list[PlanSlot] = []
        curr_c = start_c
        curr_chg = start_chg
        curr_off = start_offset

        for t, slot in enumerate(horizon):
            action, next_c, next_chg, next_off = policy[t][curr_c][curr_chg][curr_off]
            dt_h = slot.duration_hours or 0.25
            projected_soc = (min_idx + next_off) * step_pct
            if action == ControlAction.CHARGE:
                delta_bat_kwh = (next_off - curr_off) * step_bat_kwh
                ac_w = min(config.max_charge_power_w, (delta_bat_kwh / eta_chg / dt_h) * 1000.0)
                target_power = round(ac_w, 1)
                cycle_num = curr_c if curr_chg == 1 else (curr_c + 1)
                reason = (
                    f"Negative price ({slot.total:.4f} EUR/kWh) – cycle {cycle_num}/{max_cycles}"
                    if slot.total < 0
                    else f"Low-price charge window ({slot.total:.4f} EUR/kWh) – cycle {cycle_num}/{max_cycles}"
                )
            elif action == ControlAction.DISCHARGE:
                delta_bat_kwh = (curr_off - next_off) * step_bat_kwh
                ac_w = min(slot_discharge_power_w[t], (delta_bat_kwh * eta_dis / dt_h) * 1000.0)
                target_power = -round(ac_w, 1)
                reason = f"High-price discharge window ({slot.total:.4f} EUR/kWh)"
            else:
                target_power = 0.0
                if curr_c >= max_cycles and curr_chg == 0 and curr_off < num_states - 1 and slot.total < 0:
                    reason = f"Daily charge cycle limit reached ({max_cycles}/{max_cycles})"
                elif curr_off == num_states - 1 and slot.total < 0:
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
            curr_c, curr_chg, curr_off = next_c, next_chg, next_off

        # Guard edge cases where actual SoC is already at boundary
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

        if not math.isfinite(expected_profit):
            expected_profit = 0.0

        return plan_slots, expected_profit
