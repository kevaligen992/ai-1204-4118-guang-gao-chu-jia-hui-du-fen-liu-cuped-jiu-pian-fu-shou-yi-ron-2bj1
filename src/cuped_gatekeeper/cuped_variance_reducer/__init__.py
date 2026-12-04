"""M3: CUPED variance reducer with covariate spec config-hash cache invalidation."""

from cuped_gatekeeper.cuped_variance_reducer.contracts import (
    AdjustedArmMetrics,
    AdjustedObservation,
    CupedAdjustmentResult,
    CupedEvalRequest,
)
from cuped_gatekeeper.cuped_variance_reducer.service import CupedVarianceReducerService

__all__ = [
    "AdjustedArmMetrics",
    "AdjustedObservation",
    "CupedAdjustmentResult",
    "CupedEvalRequest",
    "CupedVarianceReducerService",
]
