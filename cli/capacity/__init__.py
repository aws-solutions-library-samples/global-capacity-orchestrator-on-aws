"""
Capacity checking utilities for GCO CLI.

This package provides EC2 capacity checking across regions using real AWS
signals (Spot Placement Scores, pricing, Capacity Blocks, etc.).

Submodules:
    models        — Data classes and GPU instance specs
    checker       — Single-region CapacityChecker
    multi_region  — Multi-region checking and weighted scoring
    backends      — Per-Region SageMaker HyperPod and AWS PCS capacity
    placement     — What a manifest asks of a Region (HyperPod routing, GPUs)
    data_locality — Where a job's input data is and what moving it costs
    stay_or_move  — Whether to wait for capacity where the data is or move it
    advisor       — Bedrock-powered AI capacity recommendations
"""

# Re-export everything so ``from cli.capacity import X`` keeps working.
# Re-export get_config so tests that patch cli.capacity.get_config keep working.
from cli.config import get_config as get_config

from .advisor import (
    BedrockCapacityAdvisor,
    BedrockCapacityRecommendation,
    CapacityPredictionResult,
    get_bedrock_capacity_advisor,
)
from .backends import (
    BACKEND_EKS,
    BACKEND_HYPERPOD,
    BACKEND_PCS,
    BACKENDS,
    HyperpodCapacity,
    NoEligibleRegionError,
    PcsCapacity,
)
from .checker import (
    CapacityBlockLookupError,
    CapacityBlockRequestError,
    CapacityBlockSearchError,
    CapacityChecker,
    SpotPlacementConfigLimitError,
    get_capacity_checker,
)
from .history import (
    CapacityHistoryStore,
    flatten_capacity_data,
    get_capacity_history_store,
)
from .models import (
    CapacityCheckError,
    CapacityEstimate,
    InstanceTypeInfo,
    SpotPriceInfo,
    instance_type_info_from_ec2,
)
from .multi_region import (
    MultiRegionCapacityChecker,
    RegionCapacity,
    compute_price_trend,
    compute_weighted_score,
    get_multi_region_capacity_checker,
)
from .placement import PlacementHints, manifest_placement, pipeline_placement
from .supportability import (
    CapacitySupportabilityStore,
    get_capacity_supportability_store,
)
from .traffic_dial import (
    RegionDialStatus,
    TrafficDialError,
    TrafficDialManager,
    get_traffic_dial_manager,
)

__all__ = [
    "BACKENDS",
    "BACKEND_EKS",
    "BACKEND_HYPERPOD",
    "BACKEND_PCS",
    "BedrockCapacityAdvisor",
    "BedrockCapacityRecommendation",
    "CapacityBlockLookupError",
    "CapacityBlockRequestError",
    "CapacityBlockSearchError",
    "CapacityCheckError",
    "CapacityChecker",
    "CapacityEstimate",
    "CapacityHistoryStore",
    "CapacityPredictionResult",
    "CapacitySupportabilityStore",
    "HyperpodCapacity",
    "InstanceTypeInfo",
    "MultiRegionCapacityChecker",
    "NoEligibleRegionError",
    "PcsCapacity",
    "PlacementHints",
    "RegionCapacity",
    "RegionDialStatus",
    "SpotPlacementConfigLimitError",
    "SpotPriceInfo",
    "TrafficDialError",
    "TrafficDialManager",
    "compute_price_trend",
    "compute_weighted_score",
    "flatten_capacity_data",
    "get_bedrock_capacity_advisor",
    "get_capacity_checker",
    "get_capacity_history_store",
    "get_capacity_supportability_store",
    "get_multi_region_capacity_checker",
    "get_traffic_dial_manager",
    "instance_type_info_from_ec2",
    "manifest_placement",
    "pipeline_placement",
]
