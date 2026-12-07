"""Core data models for Marstek Tibber Battery Control (Home Assistant independent)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class ControlAction(StrEnum):
    """High-level control decision for the battery."""

    CHARGE = "charge"
    HOLD = "hold"
    DISCHARGE = "discharge"
    IDLE = "idle"


class DischargeMode(StrEnum):
    """Strategy for discharging the battery in live mode."""

    AUTO_SELF_CONSUMPTION = "auto_self_consumption"
    PASSIVE_POWER = "passive_power"


@dataclass(frozen=True, slots=True)
class PriceSlot:
    """Single electricity price interval (typically 15 min or 60 min)."""

    starts_at: datetime
    ends_at: datetime
    total: float
    energy: float | None = None
    tax: float | None = None
    level: str | None = None

    @property
    def duration_hours(self) -> float:
        """Return slot duration in hours."""
        seconds = (self.ends_at - self.starts_at).total_seconds()
        return max(seconds / 3600.0, 0.0)

    def contains(self, moment: datetime) -> bool:
        """Return True if moment falls inside [starts_at, ends_at)."""
        return self.starts_at <= moment < self.ends_at

    def to_chart_dict(self) -> dict[str, Any]:
        """Serialize compactly for Home Assistant attributes / graphs."""
        return {
            "starts_at": self.starts_at.isoformat(),
            "total": round(self.total, 5),
            "level": self.level,
        }


@dataclass(slots=True)
class BatteryStatus:
    """Measured live status of the physical Marstek Venus E 3.0 battery."""

    soc: float | None = None
    capacity_wh: float | None = None
    # Unified sign convention: positive = charging from grid, negative = discharging
    power_w: float | None = None
    ongrid_power_w: float | None = None
    pv_power_w: float | None = None
    operating_mode: str | None = None
    ct_connected: bool | None = None
    grid_import_wh: float | None = None
    grid_export_wh: float | None = None
    available: bool = False
    last_error: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class PulseLocalStatus:
    """Measured live smart meter & bridge status from a local Tibber Pulse Bridge."""

    configured: bool = False
    available: bool = False
    # Unified sign convention: positive = importing from grid, negative = exporting
    total_power_w: float | None = None
    power_l1_w: float | None = None
    power_l2_w: float | None = None
    power_l3_w: float | None = None
    voltage_l1_v: float | None = None
    voltage_l2_v: float | None = None
    voltage_l3_v: float | None = None
    current_l1_a: float | None = None
    current_l2_a: float | None = None
    current_l3_a: float | None = None
    frequency_hz: float | None = None
    total_import_kwh: float | None = None
    total_export_kwh: float | None = None
    meter_serial: str | None = None
    bridge_fw_version: str | None = None
    node_eui: str | None = None
    battery_voltage_v: float | None = None
    battery_pct: int | None = None
    node_temperature_c: float | None = None
    rssi_dbm: float | None = None
    lqi: float | None = None
    pdr_pct: float | None = None
    protocol: str | None = None
    obis_values: dict[str, Any] = field(default_factory=dict)
    last_error: str | None = None


@dataclass(slots=True)
class ShellyEmulatorStatus:
    """Live runtime status of the built-in Shelly Pro 3EM UDP emulator."""

    enabled: bool = False
    running: bool = False
    device_id: str = ""
    mac_address: str = ""
    bound_ports: tuple[int, ...] = ()
    power_offset_w: float = 0.0
    requests_served: int = 0
    last_client_ip: str | None = None
    last_client_port: int | None = None
    last_request_at: datetime | None = None
    last_sent_total_power_w: float | None = None
    last_sent_phases_w: tuple[float, float, float] | None = None
    mdns_registered: bool = False
    last_error: str | None = None


@dataclass(slots=True)
class ControllerConfig:
    """Runtime configuration parameters for optimization and simulation."""

    capacity_kwh: float = 5.12
    daily_consumption_kwh: float = 10.0
    max_charge_cycles_per_day: int = 2
    min_soc_pct: float = 10.0
    max_soc_pct: float = 95.0
    max_charge_power_w: float = 2500.0
    max_discharge_power_w: float = 800.0
    round_trip_efficiency: float = 0.80
    cycle_cost_eur_kwh: float = 0.04
    min_profit_margin_eur_kwh: float = 0.01
    assumed_discharge_load_w: float = 350.0
    discharge_mode: DischargeMode = DischargeMode.AUTO_SELF_CONSUMPTION
    simulation_mode: bool = True
    controller_enabled: bool = True

    def sanitized(self) -> ControllerConfig:
        """Return a copy with safe bounded numerical values."""
        min_soc = max(0.0, min(95.0, float(self.min_soc_pct)))
        max_soc = max(min_soc + 1.0, min(100.0, float(self.max_soc_pct)))
        efficiency = max(0.50, min(1.00, float(self.round_trip_efficiency)))
        return ControllerConfig(
            capacity_kwh=max(0.5, min(100.0, float(self.capacity_kwh))),
            daily_consumption_kwh=max(0.0, min(200.0, float(self.daily_consumption_kwh))),
            max_charge_cycles_per_day=max(0, min(10, int(round(self.max_charge_cycles_per_day)))),
            min_soc_pct=min_soc,
            max_soc_pct=max_soc,
            max_charge_power_w=max(100.0, min(5000.0, float(self.max_charge_power_w))),
            max_discharge_power_w=max(100.0, min(5000.0, float(self.max_discharge_power_w))),
            round_trip_efficiency=efficiency,
            cycle_cost_eur_kwh=max(0.0, float(self.cycle_cost_eur_kwh)),
            min_profit_margin_eur_kwh=max(0.0, float(self.min_profit_margin_eur_kwh)),
            assumed_discharge_load_w=max(50.0, float(self.assumed_discharge_load_w)),
            discharge_mode=self.discharge_mode,
            simulation_mode=bool(self.simulation_mode),
            controller_enabled=bool(self.controller_enabled),
        )


@dataclass(slots=True)
class OptimizationContext:
    """Extensible context passed into OptimizationStrategy (ready for PV / load forecasts)."""

    pv_forecast_wh_by_slot: dict[datetime, float] | None = None
    load_forecast_w_by_slot: dict[datetime, float] | None = None
    current_grid_power_w: float | None = None
    charge_cycles_used_today: int = 0
    currently_charging: bool = False


@dataclass(frozen=True, slots=True)
class PlanSlot:
    """Planned battery action for a single time interval."""

    starts_at: datetime
    ends_at: datetime
    price_eur_kwh: float
    action: ControlAction
    target_power_w: float
    projected_soc_pct: float
    reason: str

    def to_chart_dict(self) -> dict[str, Any]:
        """Serialize compactly for Home Assistant dashboards (ApexCharts / Plotly)."""
        action_code = (
            1
            if self.action == ControlAction.CHARGE
            else (-1 if self.action == ControlAction.DISCHARGE else 0)
        )
        charge_w = round(max(0.0, self.target_power_w), 1)
        discharge_w = round(max(0.0, -self.target_power_w), 1)
        return {
            "starts_at": self.starts_at.isoformat(),
            "ends_at": self.ends_at.isoformat(),
            "price": round(self.price_eur_kwh, 5),
            "action": self.action.value,
            "action_code": action_code,
            "target_power_w": round(self.target_power_w, 1),
            "charge_power_w": charge_w,
            "discharge_power_w": discharge_w,
            "projected_soc": round(self.projected_soc_pct, 1),
        }


@dataclass(frozen=True, slots=True)
class PlannedWindow:
    """Contiguous planned CHARGE or DISCHARGE time block for clear UI display."""

    action: ControlAction
    starts_at: datetime
    ends_at: datetime
    avg_price_eur_kwh: float
    min_price_eur_kwh: float
    max_price_eur_kwh: float
    target_soc_pct: float
    slot_count: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize for Home Assistant sensor attributes / Markdown tables."""
        return {
            "action": self.action.value,
            "starts_at": self.starts_at.isoformat(),
            "ends_at": self.ends_at.isoformat(),
            "avg_price": round(self.avg_price_eur_kwh, 4),
            "min_price": round(self.min_price_eur_kwh, 4),
            "max_price": round(self.max_price_eur_kwh, 4),
            "target_soc": round(self.target_soc_pct, 1),
            "slots": self.slot_count,
        }


@dataclass(frozen=True, slots=True)
class SwitchingEvent:
    """Recorded transition when charging or discharging is turned on/off or mode switches."""

    timestamp: datetime
    from_action: str
    to_action: str
    is_live: bool
    command_mode: str | None
    command_power_w: int | None
    price_eur_kwh: float | None
    soc_pct: float | None
    reason: str
    sent: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize for persistent HA storage and dashboard Markdown tables."""
        return {
            "timestamp": self.timestamp.isoformat(),
            "from_action": self.from_action,
            "to_action": self.to_action,
            "mode": "live" if self.is_live else "simulation",
            "command_mode": self.command_mode,
            "command_power_w": self.command_power_w,
            "price_eur_kwh": round(self.price_eur_kwh, 4) if self.price_eur_kwh is not None else None,
            "soc_pct": round(self.soc_pct, 1) if self.soc_pct is not None else None,
            "reason": self.reason,
            "sent": self.sent,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SwitchingEvent:
        """Restore a SwitchingEvent from persistent storage."""
        return cls(
            timestamp=datetime.fromisoformat(str(data["timestamp"])),
            from_action=str(data.get("from_action", "unknown")),
            to_action=str(data.get("to_action", "unknown")),
            is_live=str(data.get("mode", "simulation")) == "live",
            command_mode=data.get("command_mode"),
            command_power_w=(
                int(data["command_power_w"])
                if data.get("command_power_w") is not None
                else None
            ),
            price_eur_kwh=(
                float(data["price_eur_kwh"])
                if data.get("price_eur_kwh") is not None
                else None
            ),
            soc_pct=float(data["soc_pct"]) if data.get("soc_pct") is not None else None,
            reason=str(data.get("reason", "")),
            sent=bool(data.get("sent", False)),
        )


@dataclass(slots=True)
class OptimizationPlan:
    """Result of running an OptimizationStrategy across the known price horizon."""

    generated_at: datetime
    current_action: ControlAction
    current_reason: str
    current_price_eur_kwh: float | None
    break_even_discharge_price_eur_kwh: float | None
    cheapest_price_eur_kwh: float | None
    most_expensive_price_eur_kwh: float | None
    daily_spread_eur_kwh: float | None
    next_charge_start: datetime | None
    next_discharge_start: datetime | None
    expected_profit_eur: float = 0.0
    planned_charge_cycles_today: int = 0
    slots: list[PlanSlot] = field(default_factory=list)
    windows: list[PlannedWindow] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class BatteryCommand:
    """Prepared low-level command for the battery driver."""

    action: ControlAction
    mode: str
    power_w: int
    cd_time_s: int
    payload: dict[str, Any]
    dry_run: bool = True
    sent: bool = False


@dataclass(slots=True)
class SavingsState:
    """Persistent state of the virtual twin and economic savings tracker."""

    soc_pct: float = 20.0
    avg_stored_price_eur_kwh: float = 0.25
    last_power_w: float = 0.0
    daily_savings_eur: float = 0.0
    total_savings_eur: float = 0.0
    daily_charged_kwh: float = 0.0
    daily_discharged_kwh: float = 0.0
    total_charged_kwh: float = 0.0
    total_discharged_kwh: float = 0.0
    daily_cost_without_battery_eur: float = 0.0
    daily_cost_with_battery_eur: float = 0.0
    daily_charge_cycles: int = 0
    in_charge_cycle: bool = False
    last_updated: datetime | None = None
    last_reset_date: str | None = None
    initialized_from_price: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize state for Home Assistant persistent storage."""
        return {
            "soc_pct": self.soc_pct,
            "avg_stored_price_eur_kwh": self.avg_stored_price_eur_kwh,
            "last_power_w": self.last_power_w,
            "daily_savings_eur": self.daily_savings_eur,
            "total_savings_eur": self.total_savings_eur,
            "daily_charged_kwh": self.daily_charged_kwh,
            "daily_discharged_kwh": self.daily_discharged_kwh,
            "total_charged_kwh": self.total_charged_kwh,
            "total_discharged_kwh": self.total_discharged_kwh,
            "daily_cost_without_battery_eur": self.daily_cost_without_battery_eur,
            "daily_cost_with_battery_eur": self.daily_cost_with_battery_eur,
            "daily_charge_cycles": self.daily_charge_cycles,
            "in_charge_cycle": self.in_charge_cycle,
            "last_updated": self.last_updated.isoformat() if self.last_updated else None,
            "last_reset_date": self.last_reset_date,
            "initialized_from_price": self.initialized_from_price,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SavingsState:
        """Restore state from a stored dictionary."""
        last_updated_raw = data.get("last_updated")
        last_updated = (
            datetime.fromisoformat(last_updated_raw)
            if isinstance(last_updated_raw, str)
            else None
        )
        return cls(
            soc_pct=float(data.get("soc_pct", 20.0)),
            avg_stored_price_eur_kwh=float(data.get("avg_stored_price_eur_kwh", 0.25)),
            last_power_w=float(data.get("last_power_w", 0.0)),
            daily_savings_eur=float(data.get("daily_savings_eur", 0.0)),
            total_savings_eur=float(data.get("total_savings_eur", 0.0)),
            daily_charged_kwh=float(data.get("daily_charged_kwh", 0.0)),
            daily_discharged_kwh=float(data.get("daily_discharged_kwh", 0.0)),
            total_charged_kwh=float(data.get("total_charged_kwh", 0.0)),
            total_discharged_kwh=float(data.get("total_discharged_kwh", 0.0)),
            daily_cost_without_battery_eur=float(
                data.get("daily_cost_without_battery_eur", 0.0)
            ),
            daily_cost_with_battery_eur=float(data.get("daily_cost_with_battery_eur", 0.0)),
            daily_charge_cycles=int(data.get("daily_charge_cycles", 0)),
            in_charge_cycle=bool(data.get("in_charge_cycle", False)),
            last_updated=last_updated,
            last_reset_date=data.get("last_reset_date"),
            initialized_from_price=bool(data.get("initialized_from_price", False)),
        )


@dataclass(frozen=True, slots=True)
class SimulationStepResult:
    """Outcome of a single simulation time-step."""

    dt_hours: float
    action: ControlAction
    ac_power_w: float
    charged_ac_kwh: float
    discharged_ac_kwh: float
    savings_delta_eur: float
    new_soc_pct: float
    avg_stored_price_eur_kwh: float
