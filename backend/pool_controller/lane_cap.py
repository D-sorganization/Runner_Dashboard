"""Lane-file cap for one pool (#4279, K-19; ADR 0012 section 6).

``max_lanes`` lives in :class:`LaneFileCapConfig`. :class:`LanePool` reads that
config and refuses a new lane when non-terminal lane files already fill it.
``exited`` and ``rolled_back`` lanes do not consume the cap.

The pool does not read ``DASHBOARD_ENABLE_POOL_CONTROLLER``. That flag stays
the launcher's activation switch. Spawn integration is a later slice.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pool_controller.lane_file import (
    lane_file_path,
    locked_pool_dir,
    read_lane_file,
    write_lane_file_holding_lock,
)
from pool_controller.lane_state import TERMINAL_LANE_STATES, LaneState

_MAX_SESSION_LEN = 128
_MAX_ROLE_LEN = 64


class LaneCapError(ValueError):
    """A lane-file cap precondition or postcondition failed."""


class PoolCapExceeded(LaneCapError):
    """Admitting this lane would put the pool past its lane-file cap."""


def _require_max_lanes(value: object) -> int:
    if type(value) is not int or value < 0:
        raise LaneCapError(f"precondition failed: max_lanes must be a non-negative int, got {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class LaneFileCapConfig:
    """Upper bound on non-terminal lane files in one pool.

    Invariant: ``max_lanes`` is a non-negative ``int`` (``bool`` is rejected).
    """

    max_lanes: int

    def __post_init__(self) -> None:
        _require_max_lanes(self.max_lanes)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> LaneFileCapConfig:
        """Build a cap from a config object.

        Precondition: ``raw`` is a mapping that contains integer ``max_lanes``.
        Other keys are ignored so a later full pool schema can embed this one.
        Postcondition: ``result.max_lanes`` is that integer.
        """
        if not isinstance(raw, Mapping):
            raise LaneCapError("precondition failed: lane-file cap config must be a mapping")
        if "max_lanes" not in raw:
            raise LaneCapError("precondition failed: lane-file cap config requires max_lanes")
        return cls(max_lanes=_require_max_lanes(raw["max_lanes"]))


def load_lane_file_cap(path: Path) -> LaneFileCapConfig:
    """Read a lane-file cap config from a JSON object.

    Precondition: ``path`` is a readable JSON object with ``max_lanes``.
    Postcondition: the returned config matches that field.
    """
    if not isinstance(path, Path):
        raise LaneCapError("precondition failed: cap config path must be a Path")
    try:
        parsed: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LaneCapError(f"precondition failed: cannot read lane-file cap config {path}") from exc
    if not isinstance(parsed, dict):
        raise LaneCapError("precondition failed: lane-file cap config must be a JSON object")
    return LaneFileCapConfig.from_mapping(parsed)


def _require_session(session: object) -> str:
    if not isinstance(session, str) or session == "" or session.strip() != session:
        raise LaneCapError("precondition failed: session must be a non-empty path segment")
    if session != Path(session).name or session in {".", ".."} or len(session) > _MAX_SESSION_LEN:
        raise LaneCapError("precondition failed: session must be a single path segment")
    return session


def _require_role(role: object) -> str:
    if not isinstance(role, str) or role == "" or role.strip() != role or len(role) > _MAX_ROLE_LEN:
        raise LaneCapError("precondition failed: role must be a non-empty string")
    return role


class LanePool:
    """One host pool. The cap is the config object, not a literal in this class."""

    def __init__(self, log_dir: Path, cap: LaneFileCapConfig) -> None:
        if not isinstance(log_dir, Path):
            raise LaneCapError("precondition failed: log_dir must be a Path")
        if not isinstance(cap, LaneFileCapConfig):
            raise LaneCapError("precondition failed: cap must be a LaneFileCapConfig")
        self._log_dir = log_dir
        self._cap = cap

    @property
    def cap(self) -> LaneFileCapConfig:
        return self._cap

    def live_count(self) -> int:
        """Number of non-terminal lane files. Holds the pool lock."""
        with locked_pool_dir(self._log_dir):
            return len(self._live_sessions())

    def admit(self, session: str, role: str) -> Path:
        """Admit one pending lane file when the pool is under its cap.

        Preconditions: ``session`` is a single path segment, ``role`` is a
        non-empty string, and every ``*.lane.json`` in the directory can be
        counted. A session that is already live is returned unchanged.

        Postcondition on a new admit: that session's lane file exists and the
        live count is still ``<= cap.max_lanes``.

        Raises :class:`PoolCapExceeded` when the session is new and the live
        count is already at the cap. No lane file is written in that case.
        """
        token = _require_session(session)
        lane_role = _require_role(role)
        with locked_pool_dir(self._log_dir):
            live = self._live_sessions()
            if token in live:
                return self._existing_lane(token)
            if len(live) >= self._cap.max_lanes:
                raise PoolCapExceeded(
                    f"pool lane-file cap {self._cap.max_lanes} reached ({len(live)} live); refused session {token!r}"
                )
            path = write_lane_file_holding_lock(self._log_dir, token, lane_role, LaneState.PENDING)
            admitted = self._live_sessions()
            if token not in admitted or len(admitted) > self._cap.max_lanes:
                raise LaneCapError(
                    f"postcondition failed: admit of {token!r} left "
                    f"{len(admitted)} live lanes against cap {self._cap.max_lanes}"
                )
            return path

    def _existing_lane(self, session: str) -> Path:
        path = lane_file_path(self._log_dir, session)
        if not path.is_file():
            raise LaneCapError(f"postcondition failed: live session {session!r} has no lane file")
        return path

    def _live_sessions(self) -> frozenset[str]:
        """Non-terminal sessions. Precondition: the caller holds the pool lock."""
        log_dir = self._log_dir
        if not log_dir.is_dir():
            return frozenset()
        live: set[str] = set()
        for path in log_dir.glob("*.lane.json"):
            if not path.is_file():
                continue
            session, state = _counted_lane(path)
            if state in TERMINAL_LANE_STATES:
                continue
            live.add(session)
        return frozenset(live)


def _counted_lane(path: Path) -> tuple[str, LaneState]:
    """One read of a lane file: its session identity and its state."""
    record = read_lane_file(path)
    session = str(record["session"])
    stem = path.name.removesuffix(".lane.json")
    if session != stem:
        raise LaneCapError(f"precondition failed: {path.name} session {session!r} does not match its file name")
    try:
        state = LaneState(str(record["state"]))
    except ValueError as exc:
        raise LaneCapError(f"precondition failed: {path.name} has no countable lane state") from exc
    return session, state
