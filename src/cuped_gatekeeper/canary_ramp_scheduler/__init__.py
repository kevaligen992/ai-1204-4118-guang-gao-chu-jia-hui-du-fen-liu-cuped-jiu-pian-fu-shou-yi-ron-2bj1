"""M1: Staged ad bidding canary ramp scheduler with effective-window overlap protection."""

from cuped_gatekeeper.canary_ramp_scheduler.contracts import (
    IN_FLIGHT_ASSIGNMENT_POLICY,
    AssignmentRecord,
    FreezeRecord,
    RatioEpoch,
    RatioUpgradeCommand,
    RatioUpgradeReceipt,
    RampPlanSpec,
    RampScheduleDecision,
    RampWindow,
    TRAFFIC_UNIT_BUCKETS,
    TrafficAllocation,
    WindowClosureAudit,
)
from cuped_gatekeeper.canary_ramp_scheduler.service import CanaryRampSchedulerService

__all__ = [
    "AssignmentRecord",
    "CanaryRampSchedulerService",
    "FreezeRecord",
    "IN_FLIGHT_ASSIGNMENT_POLICY",
    "RatioEpoch",
    "RatioUpgradeCommand",
    "RatioUpgradeReceipt",
    "RampPlanSpec",
    "RampScheduleDecision",
    "RampWindow",
    "TRAFFIC_UNIT_BUCKETS",
    "TrafficAllocation",
    "WindowClosureAudit",
]
