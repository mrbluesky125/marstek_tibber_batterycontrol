"""Platform-independent core package for Marstek Tibber Battery Control."""

from .models import (
    BatteryCommand,
    BatteryStatus,
    ControlAction,
    ControllerConfig,
    DischargeMode,
    OptimizationContext,
    OptimizationPlan,
    PlanSlot,
    PriceSlot,
    SavingsState,
    SimulationStepResult,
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
    "OptimizationContext",
    "OptimizationPlan",
    "OptimizationStrategy",
    "PlanSlot",
    "PriceSlot",
    "SavingsState",
    "SavingsTracker",
    "SimulationStepResult",
    "SpreadSlotStrategy",
    "split_efficiency",
]
