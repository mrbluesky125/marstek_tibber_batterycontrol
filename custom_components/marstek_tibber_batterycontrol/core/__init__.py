"""Platform-independent core package for Marstek Tibber Battery Control."""

from .live_metering import LiveMeteringResult, LiveMeteringTracker
from .load_profile import AdaptiveLoadProfile
from .models import (
    BatteryCommand,
    BatteryStatus,
    ControlAction,
    ControllerConfig,
    DischargeMode,
    ManualOverrideMode,
    ManualOverrideState,
    OptimizationContext,
    OptimizationPlan,
    PlannedWindow,
    PlanSlot,
    PriceSlot,
    PulseLocalStatus,
    SavingsState,
    ShellyEmulatorStatus,
    SimulationStepResult,
    SwitchingEvent,
)
from .optimizer import (
    HOURLY_LOAD_WEIGHTS,
    OptimizationStrategy,
    SpreadSlotStrategy,
    estimate_hourly_load_w,
)
from .savings import SavingsTracker, split_efficiency
from .simulator import BatterySimulator

__all__ = [
    "AdaptiveLoadProfile",
    "BatteryCommand",
    "BatterySimulator",
    "BatteryStatus",
    "ControlAction",
    "ControllerConfig",
    "DischargeMode",
    "HOURLY_LOAD_WEIGHTS",
    "LiveMeteringResult",
    "LiveMeteringTracker",
    "ManualOverrideMode",
    "ManualOverrideState",
    "OptimizationContext",
    "OptimizationPlan",
    "OptimizationStrategy",
    "PlanSlot",
    "PlannedWindow",
    "PriceSlot",
    "PulseLocalStatus",
    "SavingsState",
    "SavingsTracker",
    "ShellyEmulatorStatus",
    "SimulationStepResult",
    "SpreadSlotStrategy",
    "SwitchingEvent",
    "estimate_hourly_load_w",
    "split_efficiency",
]
