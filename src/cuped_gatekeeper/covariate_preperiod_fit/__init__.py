"""M2: Pre-period covariate theta estimator with Welford numerical stability and leakage isolation."""

from cuped_gatekeeper.covariate_preperiod_fit.contracts import (
    AuctionObservation,
    PreperiodCovariateSpec,
    ThetaEstimate,
    WelfordMomentStats,
)
from cuped_gatekeeper.covariate_preperiod_fit.service import CovariatePreperiodFitService

__all__ = [
    "AuctionObservation",
    "CovariatePreperiodFitService",
    "PreperiodCovariateSpec",
    "ThetaEstimate",
    "WelfordMomentStats",
]
