"""Contract for expert panels (#1634, epic #1633): 3-4 experts discuss a topic in turns.

A panel is a ``kind="panel"`` thread. Each expert is a read-only chat seat with a
perspective; the moderator (the reserved name ``Moderator``) writes the closing
synthesis. The request model is the single boundary check for the API and the engine.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

import provider_switch
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationInfo, field_validator, model_validator
from staff.adapter_policies import _CHAT_READ_ONLY_FLAGS
from staff.panel_images import MAX_IMAGES, PanelImage, admit_images

MODERATOR_NAME = "Moderator"
PANEL_MODES = ("debate", "brainstorm")
STANCES = ("agree", "partly", "disagree")
# Providers that can run a read-only chat turn: a panel seat never gets write tools.
PANEL_PROVIDERS: tuple[str, ...] = tuple(sorted(_CHAT_READ_ONLY_FLAGS))
DEFAULT_TURN_TIMEOUT_SECONDS = 300.0
MAX_ACTIVE_PANELS = 2
CODEBASE_REPOS = (
    "UpstreamDrift",
    "AffineDrift",
    "Gasification_Model",
    "Tools",
    "Repository_Management",
    "Runner_Dashboard",
)


def enabled_panel_providers() -> tuple[str, ...]:
    """Panel providers not switched off on this node (#1597); read per call so the env file governs."""
    return tuple(p for p in PANEL_PROVIDERS if not provider_switch.is_disabled(p))


# A model id is appended to the provider CLI argv (``--model <id>``); this shape can never be a flag
# (no leading '-'), a shell fragment or whitespace, so it cannot inject arguments.
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/][A-Za-z0-9._:/-]{0,79}$")
# ``repo#number``, e.g. "Runner_Dashboard#3313" (#3313).
REF_RE = re.compile(r"^([A-Za-z][\w.-]*)#([0-9]+)$")


def _check_model(model: str | None, seat: str) -> str | None:
    if model is not None and not MODEL_ID_RE.fullmatch(model):
        raise ValueError(
            f"seat {seat!r}: model id must match [A-Za-z0-9._:/-]{{1,80}} and not start with '-' (got {model[:40]!r})"
        )
    return model


def default_quorum(seats: int) -> int:
    """A majority of ``seats``."""
    return seats // 2 + 1


def _check_read_only_mode(provider: str) -> str:
    if provider not in PANEL_PROVIDERS:
        raise ValueError(f"provider {provider!r} has no read-only chat mode; use one of {', '.join(PANEL_PROVIDERS)}")
    return provider


def _check_provider(provider: str) -> str:
    """Full strict check: read-only chat mode and not switched off on this node (#4223 path)."""
    _check_read_only_mode(provider)
    if provider_switch.is_disabled(provider):
        raise ValueError(f"provider {provider!r} is {provider_switch.DISABLED_DETAIL}")
    return provider


class PanelExpert(BaseModel):
    """One panelist: a display name, the perspective it argues from, and the CLI seat that speaks for it.

    A provider switched off on this node is not rejected here (#4944): ``seat_fallback.steps_for_speaker``
    stands the seat in on a live provider when its turn runs. Only the opt-in ``require_verified_subscription``
    path refuses a disabled provider up front, where no substitution is allowed.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z][\w .-]*$")
    perspective: str = Field(min_length=1, max_length=600)
    provider: str = "claude"
    model: str | None = None  # shape + length checked by _safe_model

    @field_validator("provider")
    @classmethod
    def _read_only_provider(cls, v: str, info: ValidationInfo) -> str:
        try:
            return _check_read_only_mode(v)
        except ValueError as exc:
            raise ValueError(f"seat {info.data.get('name', '?')!r}: {exc}") from exc

    @field_validator("model")
    @classmethod
    def _safe_model(cls, v: str | None, info: ValidationInfo) -> str | None:
        return _check_model(v, str(info.data.get("name", "?")))


class PanelCreateRequest(BaseModel):
    """``POST /api/v1/staff/panels`` body.

    Pre: 3-4 experts with unique names (case-insensitive, never ``Moderator``), 1-6 rounds,
    a non-blank topic, and a read-only chat mode for every seat. A seat whose provider is
    switched off on this node still starts the panel and falls back at turn time (#4944),
    except under ``require_verified_subscription``, where every seat and the moderator must
    also be enabled -- that path never substitutes a provider.
    """

    model_config = ConfigDict(extra="forbid")

    images: list[str] = Field(
        default_factory=list,
        max_length=MAX_IMAGES,
        description="PNG/JPEG paths under STAFF_PANEL_IMAGE_DIR, up to 5 MiB each",
    )
    _attachments: tuple[PanelImage, ...] = PrivateAttr(default=())

    @model_validator(mode="after")
    def _validate_images(self) -> PanelCreateRequest:
        self._attachments = admit_images(self.images)
        return self

    @property
    def attachments(self) -> tuple[PanelImage, ...]:
        return self._attachments

    topic: str = Field(min_length=1, max_length=4000)
    experts: list[PanelExpert] = Field(min_length=3, max_length=4)
    rounds: int = Field(default=3, ge=1, le=6)
    mode: Literal["debate", "brainstorm"] = "debate"
    title: str | None = Field(default=None, max_length=120)
    confirm_cost: bool = False
    moderator_provider: str = "claude"
    moderator_model: str | None = None  # shape + length checked by _safe_model
    # Seats that must take part for the panel to count as quorate; default is a majority of the seats.
    quorum: int | None = Field(default=None, ge=1, le=4)
    pack_id: Literal["cartographer"] | None = "cartographer"
    repos: list[str] | None = Field(default=None, min_length=1, max_length=6)
    preload_codebase: bool = True
    # With ``repos``: seats read a read-only snapshot of origin/main for those repos (#2511).
    ground_repos: bool = True
    # ``repo#n``: RD fetches each issue/PR's own facts and prepends them to the topic (#3313).
    refs: list[str] | None = Field(default=None, min_length=1, max_length=4)
    # Opt-in (#4223): every seat's provider must be independently verified before the panel starts
    # and again before each turn, and no seat ever substitutes a different provider or model.
    require_verified_subscription: bool = False

    @field_validator("repos")
    @classmethod
    def _known_repositories(cls, repos: list[str] | None) -> list[str] | None:
        if repos is not None and (len(set(repos)) != len(repos) or any(repo not in CODEBASE_REPOS for repo in repos)):
            raise ValueError("repos must contain unique configured fleet repository names")
        return repos

    @field_validator("refs")
    @classmethod
    def _known_refs(cls, refs: list[str] | None) -> list[str] | None:
        if refs is None:
            return refs
        if len(set(refs)) != len(refs):
            raise ValueError("refs must be unique")
        for ref in refs:
            match = REF_RE.fullmatch(ref)
            if not match or match.group(1) not in CODEBASE_REPOS:
                raise ValueError(f"ref {ref!r} must be 'repo#number' naming a configured fleet repository")
        return refs

    @field_validator("moderator_provider")
    @classmethod
    def _read_only_moderator(cls, v: str) -> str:
        return _check_read_only_mode(v)

    @field_validator("moderator_model")
    @classmethod
    def _safe_moderator_model(cls, v: str | None) -> str | None:
        return _check_model(v, MODERATOR_NAME)

    @field_validator("topic")
    @classmethod
    def _topic_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("topic must not be blank")
        return v.strip()

    @model_validator(mode="after")
    def _unique_names(self) -> PanelCreateRequest:
        if not self.confirm_cost and (
            self.moderator_provider == "deepseek-api" or any(e.provider == "deepseek-api" for e in self.experts)
        ):
            raise ValueError("DeepSeek API is paid and requires confirm_cost")
        names = [e.name.strip().lower() for e in self.experts]
        if len(set(names)) != len(names):
            raise ValueError("expert names must be unique (case-insensitive)")
        if MODERATOR_NAME.lower() in names:
            raise ValueError(f"{MODERATOR_NAME!r} is reserved for the synthesis turn")
        if self.quorum is not None and self.quorum > len(self.experts):
            raise ValueError(f"quorum {self.quorum} exceeds the {len(self.experts)} seats")
        return self

    @model_validator(mode="after")
    def _strict_policy_rejects_disabled(self) -> PanelCreateRequest:
        """#4944 keeps the #4223 opt-in path fail-closed: it never substitutes a provider, so a seat
        or the moderator switched off on this node rejects the request instead of degrading at turn time.
        """
        if not self.require_verified_subscription:
            return self
        for expert in self.experts:
            try:
                _check_provider(expert.provider)
            except ValueError as exc:
                raise ValueError(f"seat {expert.name!r}: {exc}") from exc
        try:
            _check_provider(self.moderator_provider)
        except ValueError as exc:
            raise ValueError(f"seat {MODERATOR_NAME!r}: {exc}") from exc
        return self


@dataclass(frozen=True)
class PanelSpeaker:
    """Who speaks a turn: an expert or the moderator. Flat so a turn runner needs nothing else."""

    name: str
    perspective: str
    provider: str
    model: str | None = None
    images: tuple[PanelImage, ...] = ()


@dataclass(frozen=True)
class TurnOutcome:
    """What a turn runner returns: the reply text, or why there is none."""

    ok: bool
    text: str = ""
    error: str | None = None


def _expert(name: str, perspective: str, provider: str | None = None, model: str | None = None) -> dict[str, Any]:
    """A preset seat; ``provider``/``model`` are set only for presets that pin real CLI seats."""
    seat: dict[str, Any] = {"name": name, "perspective": perspective}
    if provider is not None:
        seat["provider"] = provider
        seat["model"] = model
    return seat


PANEL_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "fleet-decision",
        "title": "Fleet decision panel (Neon / Astra / Fable)",
        "experts": [
            _expert(
                "Neon",
                "Systems efficiency, cost and latency, algorithmic rigor.",
                "antigravity",
                "gemini-4-neon",
            ),
            _expert(
                "Astra",
                "Architecture, contracts, security boundaries and testability.",
                "codex",
                "gpt-6.2-astra",
            ),
            _expert(
                "Fable",
                "Skeptic: failure modes, edge cases and long-term maintainability.",
                "claude",
                "claude-fable-5-2",
            ),
        ],
    },
    {
        "id": "engineering-review",
        "title": "Engineering design review",
        "experts": [
            _expert("Architect", "System architecture, interfaces and long-term maintainability."),
            _expert("Skeptic", "Failure modes, hidden assumptions and what could go wrong."),
            _expert("Operator", "Day-to-day operation, cost, monitoring and recovery."),
        ],
    },
    {
        "id": "science",
        "title": "Scientific method",
        "experts": [
            _expert("Theorist", "First principles, governing equations and physical plausibility."),
            _expert("Experimentalist", "Measurement, uncertainty, controls and what the data can show."),
            _expert("Statistician", "Sample sizes, bias, confounders and strength of evidence."),
            _expert("Reviewer", "Prior literature, novelty and how a critical referee would respond."),
        ],
    },
    {
        "id": "product",
        "title": "Product and strategy",
        "experts": [
            _expert("User Advocate", "What the user actually needs and how they will experience it."),
            _expert("Engineer", "Feasibility, effort, technical risk and sequencing."),
            _expert("Strategist", "Market, cost-benefit, opportunity cost and timing."),
        ],
    },
)


def preset_view() -> list[dict[str, Any]]:
    """The presets for the API: every seat gets its ``provider`` (default claude), ``model`` and ``available``.

    Post: ``available`` is False exactly when the seat's provider is switched off on this node (#1597) or
    has no read-only chat mode; the seat is never swapped here, the caller shows the fallback.
    """
    usable = set(enabled_panel_providers())
    return [
        {
            **preset,
            "experts": [
                {
                    **e,
                    "provider": e.get("provider", "claude"),
                    "model": e.get("model"),
                    "available": e.get("provider", "claude") in usable,
                }
                for e in preset["experts"]
            ],
        }
        for preset in PANEL_PRESETS
    ]
