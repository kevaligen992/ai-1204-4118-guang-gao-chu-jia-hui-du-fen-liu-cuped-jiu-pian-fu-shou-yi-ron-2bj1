"""M1: Staged ad bidding canary ramp scheduler with effective-window overlap protection."""

from cuped_gatekeeper.canary_ramp_scheduler.contracts import (
    FreezeRecord,
    RampPlanSpec,
    RampScheduleDecision,
    RampWindow,
    TrafficAllocation,
)
from cuped_gatekeeper.canary_ramp_scheduler.service import CanaryRampSchedulerService

__all__ = [
    "CanaryRampSchedulerService",
    "FreezeRecord",
    "RampPlanSpec",
    "RampScheduleDecision",
    "RampWindow",
    "TrafficAllocation",
]
