"""Platform-independent core package for Marstek Tibber Battery Control."""

from .live_metering import LiveMeteringResult, LiveMeteringTracker
from .models import (
    BatteryCommand,
    BatteryStatus,
    ControlAction,
    ControllerConfig,
    DischargeMode,
    OptimizationContext,
    OptimizationPlan,
    PlannedWindow,
    PlanSlot,
    PriceSlot,
    SavingsState,
    SimulationStepResult,
    SwitchingEvent,
)
from .optimizer import OptimizationStrategy, SpreadSlotStrategy
from .savings import SavingsTracker, split_efficiency
from .simulator import BatterySimulator

__all__ = [
    "BatteryCommand",
    "BatterySimulator",
    "BatteryStatus",
    "ControlAction",
    "ControllerConfig",
    "DischargeMode",
    "LiveMeteringResult",
    "LiveMeteringTracker",
    "OptimizationContext",
    "OptimizationPlan",
    "OptimizationStrategy",
    "PlanSlot",
    "PlannedWindow",
    "PriceSlot",
    "SavingsState",
    "SavingsTracker",
    "SimulationStepResult",
    "SpreadSlotStrategy",
    "SwitchingEvent",
    "split_efficiency",
]
