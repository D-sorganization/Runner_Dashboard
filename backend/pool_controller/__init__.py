"""Pool controller: lane files, claim-as-queue, and drain semantics (#4279, WP27).

Slice 1 is module-only; orchestration stays behind ``DASHBOARD_ENABLE_POOL_CONTROLLER``.
``LanePool`` enforces the lane-file cap from ``LaneFileCapConfig`` (K-19).
"""

from pool_controller.config import pool_controller_enabled
from pool_controller.lane_cap import LaneCapError, LaneFileCapConfig, LanePool, PoolCapExceeded, load_lane_file_cap
from pool_controller.lane_state import LaneState, validate_lane_transition

__all__ = [
    "LaneCapError",
    "LaneFileCapConfig",
    "LanePool",
    "LaneState",
    "PoolCapExceeded",
    "load_lane_file_cap",
    "pool_controller_enabled",
    "validate_lane_transition",
]
