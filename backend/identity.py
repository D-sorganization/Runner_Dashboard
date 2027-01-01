# ruff: noqa: B008
import functools
import hmac
import ipaddress
import logging
import os
import secrets
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import session_management as sm
import yaml
from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyCookie, APIKeyHeader
from pydantic import BaseModel, Field
from security import safe_yaml_load, validate_config_path

log = logging.getLogger("dashboard")


class Quota(BaseModel):
    """Per-principal resource quotas."""

    max_runners: int = Field(default=2, ge=0)
    agent_spend_usd_day: float = Field(default=10.0, ge=0.0)
    local_app_slots: int = Field(default=1, ge=0)


class Principal(BaseModel):
    id: str
    type: str  # 'human' or 'bot'
    name: str
    roles: list[str] = []
    scopes: list[str] = []
    assistant_kind: str | None = None  # grokbot | codex | claude | other (config/agent_principals.yml)
    inbox_webhook_url: str | None = None  # optional off-tailnet push target (#3682 slice 4)
    inbox_roles: list[str] = Field(default_factory=list)  # agent-bus role addresses; defaults from id
    github_username: str | None = None
    email: str | None = None
    quotas: Quota = Field(default_factory=Quota)


class TokenRecord(BaseModel):
    token_hash: str
    principal_id: str
    created_at: float
    expires_at: float | None = None
    name: str


class IdentityManager:
    def __init__(self, config_dir: Path = Path("config")):
        self.config_dir = config_dir
        self.principals_path = self.config_dir / "principals.yml"
        self.tokens_path = self.config_dir / "tokens.yml"
        self.principals: dict[str, Principal] = {}
        self.tokens: list[TokenRecord] = []
        self._ephemeral_principals: dict[str, Principal] = {}
        self._ephemeral_tokens: dict[str, TokenRecord] = {}
        self.load_principals()
        self.load_tokens()
        from agent_principal_defaults import merge_agent_principal_defaults  # noqa: PLC0415

        merge_agent_principal_defaults(self)

    def load_principals(self):
        if not self.principals_path.exists():
            # Create default empty config
            self.principals_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.principals_path, "w") as f:
                yaml.dump({"principals": []}, f)
            return

        # Security validation for issue #355: validate path before loading
        validate_config_path(self.principals_path, allowed_roots=[self.config_dir.resolve()])

        # Use safe_yaml_load which validates path security
        data = safe_yaml_load(self.principals_path, allowed_roots=[self.config_dir.resolve()])

        if not data or "principals" not in data:
            return

        self.principals = {}
        for p in data["principals"]:
            prin = Principal(**p)
            self.principals[prin.id] = prin

    def save_principals(self) -> None:
        """Atomically persist the in-memory principals dict to ``principals.yml``.

        Uses a temp-file + os.replace pattern so readers never see a partial write.

        Security (issue #355): Validates that the config directory is within allowed
        roots before writing.
        """
        self.principals_path.parent.mkdir(parents=True, exist_ok=True)

        # Security validation: ensure config dir is within allowed roots
        validate_config_path(self.principals_path.parent, allowed_roots=[self.config_dir.resolve()])

        payload = {"principals": [p.model_dump() for p in self.principals.values()]}
        fd, tmp_path = tempfile.mkstemp(
            dir=self.principals_path.parent,
            prefix=".tmp-principals-",
            suffix=".yml",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                yaml.dump(payload, fh, default_flow_style=False, allow_unicode=True)
            os.replace(tmp_path, self.principals_path)
        except (OSError, yaml.YAMLError):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def get_principal(self, principal_id: str) -> Principal | None:
        return self.principals.get(principal_id) or self._ephemeral_principals.get(principal_id)

    def load_tokens(self):
        if not self.tokens_path.exists():
            self.tokens_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.tokens_path, "w") as f:
                yaml.dump({"tokens": []}, f)
            return

        # Security validation for issue #355: validate path before loading
        validate_config_path(self.tokens_path, allowed_roots=[self.config_dir.resolve()])

        # Use safe_yaml_load which validates path security
        data = safe_yaml_load(self.tokens_path, allowed_roots=[self.config_dir.resolve()])

        if not data or "tokens" not in data:
            return

        self.tokens = []
        for t in data["tokens"]:
            self.tokens.append(TokenRecord(**t))

    def save_tokens(self):
        """Atomically persist tokens to ``tokens.yml`` (security: issue #355).

        Crash-safety (issue #939a): writes via tempfile + ``os.replace`` so a
        crash mid-dump can never leave a truncated tokens.yml — which
        ``load_tokens`` would silently reset, locking every principal out.
        Mirrors :meth:`save_principals`.
        """
        self.tokens_path.parent.mkdir(parents=True, exist_ok=True)

        # Security validation: ensure config dir is within allowed roots
        validate_config_path(self.tokens_path.parent, allowed_roots=[self.config_dir.resolve()])

        payload = {"tokens": [t.model_dump() for t in self.tokens]}
        fd, tmp_path = tempfile.mkstemp(
            dir=self.tokens_path.parent,
            prefix=".tmp-tokens-",
            suffix=".yml",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                yaml.dump(payload, fh, default_flow_style=False, allow_unicode=True)
            os.replace(tmp_path, self.tokens_path)
        except (OSError, yaml.YAMLError):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def mint_service_token(self, principal_id: str, name: str, expires_in_days: int | None = None) -> str:
        if principal_id not in self.principals:
            raise ValueError(f"Principal {principal_id} not found")

        prin = self.principals[principal_id]
        if prin.type != "bot":
            raise ValueError("Service tokens can only be minted for bot principals")

        raw_token = "svc_" + secrets.token_urlsafe(32)
        import hashlib

        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

        expires_at = time.time() + (expires_in_days * 86400) if expires_in_days else None

        record = TokenRecord(
            token_hash=token_hash,
            principal_id=principal_id,
            created_at=time.time(),
            expires_at=expires_at,
            name=name,
        )
        self.tokens.append(record)
        self.save_tokens()
        return raw_token

    def revoke_token(self, token_hash: str):
        self.tokens = [t for t in self.tokens if t.token_hash != token_hash]
        self.save_tokens()

    def verify_token(self, raw_token: str) -> Principal | None:
        principal, _reason = self.resolve_bearer_token(raw_token)
        return principal

    def resolve_bearer_token(self, raw_token: str) -> tuple[Principal | None, str | None]:
        """Resolve a bearer token or return ``(None, reason_code)`` without logging secrets."""
        import hashlib

        from staff.run_jwt_service import run_jwt_bearer_gate

        jwt_reason = run_jwt_bearer_gate(raw_token)
        if jwt_reason:
            return None, jwt_reason

        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

        e_rec = self._ephemeral_tokens.get(token_hash)
        if e_rec is not None:
            if e_rec.expires_at and time.time() > e_rec.expires_at:
                return None, "ephemeral_token_expired"
            principal = self._ephemeral_principals.get(e_rec.principal_id)
            if principal is None:
                return None, "ephemeral_principal_missing"
            return principal, None

        for record in self.tokens:
            if record.token_hash != token_hash:
                continue
            if record.expires_at and time.time() > record.expires_at:
                return None, "token_expired"
            principal = self.principals.get(record.principal_id)
            if principal is None:
                return None, "principal_missing"
            return principal, None
        return None, "token_hash_not_registered"

    def add_ephemeral_token(
        self,
        token_hash: str,
        principal: Principal,
        expires_at: float | None = None,
        name: str = "",
    ) -> None:
        """Register an in-memory ephemeral token bound to an ephemeral principal (#1310)."""
        self._ephemeral_principals[principal.id] = principal
        self._ephemeral_tokens[token_hash] = TokenRecord(
            token_hash=token_hash,
            principal_id=principal.id,
            created_at=time.time(),
            expires_at=expires_at,
            name=name,
        )

    def revoke_ephemeral_principal(self, principal_id: str) -> None:
        """Revoke any in-memory ephemeral principal and associated tokens (#1310)."""
        self._ephemeral_principals.pop(principal_id, None)
        self._ephemeral_tokens = {th: t for th, t in self._ephemeral_tokens.items() if t.principal_id != principal_id}

    def revoke_ephemeral_token(self, token_hash: str) -> None:
        """Revoke one ephemeral token without touching its principal's other tokens (#3879).

        Unlike :meth:`revoke_ephemeral_principal`, this targets a single
        ``token_hash`` — needed because one principal can have more than one
        concurrent per-run JWT live at once.
        """
        self._ephemeral_tokens.pop(token_hash, None)


def resolve_identity_dir() -> Path:
    """Return the directory holding principals.yml / tokens.yml (issue #944).

    Anchored to a stable, CWD-independent location so launching the server from
    any working directory uses the *same* identity store (the old
    ``Path("config")`` default silently created a fresh empty store — and lost
    all principals/tokens — when started from another CWD).

    Resolution order:
    1. ``DASHBOARD_IDENTITY_DIR`` env override (explicit operator choice).
    2. ``XDG_CONFIG_HOME/runner-dashboard`` (or ``~/.config/runner-dashboard``)
       — the same convention as ``_load_or_generate_api_key`` (server.py) and
       ``auth_webauthn``.

    Post-condition: returns an absolute ``Path``.
    """
    override = os.environ.get("DASHBOARD_IDENTITY_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return (base / "runner-dashboard").expanduser().resolve()


_IDENTITY_DIR = resolve_identity_dir()
log.info("Identity store directory: %s", _IDENTITY_DIR)
identity_manager = IdentityManager(config_dir=_IDENTITY_DIR)


def token_store_health_snapshot() -> dict[str, int | bool]:
    """Compare in-memory tokens to ``tokens.yml`` for operator diagnostics (#3617)."""
    path = identity_manager.tokens_path
    on_disk = 0
    if path.exists():
        data = safe_yaml_load(path, allowed_roots=[identity_manager.config_dir.resolve()])
        tokens = data.get("tokens") if isinstance(data, dict) else None
        if isinstance(tokens, list):
            on_disk = len(tokens)
    loaded = len(identity_manager.tokens)
    return {
        "loaded_token_count": loaded,
        "on_disk_token_count": on_disk,
        "in_sync": loaded == on_disk,
    }


auth_header = APIKeyHeader(name="Authorization", auto_error=False)
auth_cookie = APIKeyCookie(name="dashboard_session", auto_error=False)


def _loopback_auth_enabled() -> bool:
    # Trusted Host validation runs in middleware before this path (#3010).
    return os.environ.get("DASHBOARD_LOOPBACK_AUTH") == "1"


def _loopback_operator_writes_enabled() -> bool:
    """Dev-only: allow loopback synthetic principal to mutate holds/directives (#2068)."""
    return os.environ.get("DASHBOARD_LOOPBACK_OPERATOR_WRITES", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


LOOPBACK_OPERATOR_WRITE_SCOPES = frozenset({"staff.holds.write", "priorities.write"})


def _is_loopback_synthetic_principal(principal: Principal) -> bool:
    return principal.id == "__loopback__" or "loopback" in principal.roles


def _hub_fleet_token() -> str:
    """Configured fleet token with surrounding whitespace removed.

    ``fleet_auth_headers`` sends this same value. A whitespace-only setting is
    unset, so a blank bearer cannot authenticate.
    """
    return os.environ.get("HUB_FLEET_TOKEN", "").strip()


def _presented_bearer(header_token: str | None) -> str:
    """Secret carried by ``Authorization: Bearer``, or empty when absent."""
    if not header_token or not header_token.startswith("Bearer "):
        return ""
    return header_token[len("Bearer ") :].strip()


def hub_fleet_token_configured() -> bool:
    """True when a usable ``HUB_FLEET_TOKEN`` is set; a whitespace-only value is unset (#4850).

    Gates that answer "not configured" must test this rather than the raw environment
    value so they agree with :func:`fleet_bearer_matches` about what configured means.
    """
    return bool(_hub_fleet_token())


def fleet_bearer_matches(header_token: str | None) -> bool:
    """True when the header presents the configured ``HUB_FLEET_TOKEN`` (#4850).

    Both sides are trimmed, agreeing with ``fleet_auth_headers``, which sends the
    stripped value. A whitespace-only token is unset, so no bearer authenticates
    against it. Gates that must answer differently when the token is unset call
    :func:`_hub_fleet_token` and :func:`_presented_bearer` themselves.
    """
    hub_token = _hub_fleet_token()
    presented = _presented_bearer(header_token)
    if not hub_token or not presented:
        return False
    return hmac.compare_digest(presented, hub_token)


def _reject_unauthenticated_bearer(header_token: str | None) -> None:
    """Fail closed when a Bearer token was sent but did not authenticate (#2068)."""
    if not header_token or not header_token.startswith("Bearer "):
        return
    raw = _presented_bearer(header_token)
    principal, failure_reason = identity_manager.resolve_bearer_token(raw)
    if principal:
        return
    hub_token = _hub_fleet_token()
    if hub_token and raw and hmac.compare_digest(raw, hub_token):
        return
    log.warning("bearer_token_rejected reason=%s", failure_reason or "unknown")
    raise HTTPException(status_code=401, detail="Authentication required")


def _is_loopback_request(request: Request) -> bool:
    if not request.client:
        return False
    try:
        return ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        return False


def _loopback_principal() -> Principal:
    return Principal(
        id="__loopback__",
        type="human",
        name="Loopback development admin",
        roles=["loopback"],
    )


# Proxy identity headers a Tailscale Serve request carries (#5530).
_TAILNET_PROXY_IDENTITY_HEADERS = frozenset({"tailscale-user-login", "x-forwarded-for"})


def _has_tailnet_proxy_headers(request: Any) -> bool:
    """True when the request carries ``Tailscale-User-Login`` or ``X-Forwarded-For`` (#5530).

    Pre: ``request`` exposes ``headers`` (Starlette ``Headers`` or a test double).
    Post: True iff at least one such header is present (case-insensitive); a
    request-shaped mock whose ``getlist`` is not a real list reports False.
    """
    headers = getattr(request, "headers", None)
    if headers is None:
        return False
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        for name in _TAILNET_PROXY_IDENTITY_HEADERS:
            values = getlist(name)
            if isinstance(values, (list, tuple)) and len(values) > 0:
                return True
    if isinstance(headers, Mapping):
        return any(str(key).lower() in _TAILNET_PROXY_IDENTITY_HEADERS for key in headers)
    return False


def loopback_fallback_allowed(request: Any) -> bool:
    """Whether the dev-only ``DASHBOARD_LOOPBACK_AUTH=1`` fallback may apply (#315, #5530).

    Post: True iff the flag is exactly ``"1"``, the resolved client is loopback,
    and the request carries no Tailscale proxy identity headers. A request that
    claims proxy identity but failed tailnet verification hard-denies (401)
    instead of being downgraded to the synthetic loopback principal.
    """
    return _loopback_auth_enabled() and _is_loopback_request(request) and not _has_tailnet_proxy_headers(request)


def _optional_session(request: Request) -> dict:
    """Read session state without triggering Starlette's missing-middleware assertion."""
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        session = scope.get("session")
    else:
        # Unit-level dependency tests use a request-shaped mock rather than an
        # ASGI Request. Preserve that supported test seam without probing the
        # assertion-raising Request.session property in production.
        session = getattr(request, "session", None)
    return session if isinstance(session, dict) else {}


def require_principal(
    request: Request,
    header_token: str | None = Depends(auth_header),
    cookie_token: str | None = Depends(auth_cookie),
) -> Principal:
    prin = None
    # 1. Check Bearer token
    if header_token and header_token.startswith("Bearer "):
        raw_token = header_token.replace("Bearer ", "")
        prin = identity_manager.verify_token(raw_token)

    # 2. Check session — also consult revocation store (issue #346)
    session = _optional_session(request)
    if not prin and session:
        principal_id = session.get("principal_id")
        session_id = session.get("session_id")
        if principal_id and principal_id in identity_manager.principals:
            from tailnet_identity import tailnet_principal as _tp_check  # noqa: PLC0415

            can_fallback = _tp_check(request) is not None or (
                _loopback_auth_enabled()
                and _is_loopback_request(request)
                and os.environ.get("DASHBOARD_LOOPBACK_SESSION_FALLBACK", "").strip().lower()
                in {"1", "true", "yes", "on"}
            )
            # Reject sessions that have been revoked or FIFO-evicted
            if session_id and not sm.touch_session(session_id):
                if can_fallback:
                    if hasattr(request, "session") and isinstance(request.session, dict):
                        request.session.clear()
                else:
                    raise HTTPException(status_code=401, detail="Session revoked or expired")
            else:
                from github_app_user_oauth import (  # noqa: PLC0415
                    UserOAuthRevokedError,
                    UserOAuthTransientError,
                    ensure_fresh_access_token,
                )

                try:
                    ensure_fresh_access_token(principal_id)
                    prin = identity_manager.principals[principal_id]
                except UserOAuthTransientError as exc:
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
                except UserOAuthRevokedError as exc:
                    request.session.clear()
                    if not can_fallback:
                        raise HTTPException(status_code=401, detail=str(exc)) from exc

    # 3. Optional phone sign-in over the tailnet via Tailscale identity headers
    # (issue #1755). Only admitted when the raw transport peer is loopback
    # (i.e. the request came in through the local tailscaled), so a direct
    # tailnet caller cannot forge the identity headers.
    if not prin:
        from tailnet_identity import tailnet_principal  # noqa: PLC0415

        prin = tailnet_principal(request)

    # 4. Optional local development bypass. Disabled by default and only grants
    # access to the transport peer address, never forwarded headers. A request
    # carrying Tailscale proxy identity headers that failed step 3 hard-denies
    # here instead of being downgraded to the loopback principal (#5530).
    if not prin and loopback_fallback_allowed(request):
        prin = _loopback_principal()
        peer = request.client.host if request.client else "unknown"
        log.info("loopback_auth_grant peer=%s principal_id=%s", peer, prin.id)

    if not prin:
        # Fail closed — all callers must present valid credentials (issue #315)
        raise HTTPException(status_code=401, detail="Authentication required")

    # Set default on_behalf_of
    if hasattr(request.state, "on_behalf_of"):
        pass  # already set?
    else:
        request.state.on_behalf_of = None

    # Check impersonation
    impersonate_target = request.headers.get("X-Impersonate-Principal")
    if impersonate_target:
        # Only admins can impersonate
        if "admin" in prin.roles:
            target_prin = identity_manager.principals.get(impersonate_target)
            if target_prin:
                # The returned principal is the target. The real user is on_behalf_of.
                request.state.on_behalf_of = prin.id
                client_ip = getattr(request.client, "host", "unknown") if request.client else "unknown"
                log.info(
                    "audit: impersonate admin=%s target=%s path=%s source_ip=%s",
                    prin.id,
                    target_prin.id,
                    request.url.path,
                    client_ip,
                )
                return target_prin
            else:
                raise HTTPException(status_code=400, detail="Impersonation target not found")
        else:
            raise HTTPException(status_code=403, detail="Only admins can impersonate")

    return prin


FLEET_PEER_SCOPES = frozenset(
    {
        "staff.read",
        "staff.dispatch",
        "staff.cancel",
        "staff.chat",
        "staff.relay.write",
        "coordination.related.read",
        "fleet.maintain",
        "fleet.read",
        "fleet.run_credential.mint",
        "memory.read",
        "activity.read",
        "runners.scale",
    }
)
LOOPBACK_SCOPES = frozenset(
    (
        "staff.read staff.chat staff.holds.write "
        "fleet.read coordination.write coordination.related.read priorities.write proposals.write "
        "memory.read activity.read activity.write"
    ).split()
)

# Operator preset scopes (whitespace-separated to keep this module under the cap).
_OPERATOR_PRESET_SCOPES: tuple[str, ...] = tuple(
    (
        "workflows.dispatch workflows.control runners.control fleet.control remediation.dispatch "
        "heavy-tests.dispatch tests.rerun github.dispatch assistant.chat assistant.execute "
        "assessments.dispatch code-requests.manage feature-requests.manage system.control "
        "coordination.write coordination.related.read priorities.write proposals.write "
        "staff.read staff.chat staff.dispatch staff.cancel staff.holds.write staff.write staff.approve staff.admin "
        "staff.audit.read staff.github_credential staff.dispatcher.ledger.write "
        "fleet.maintain fleet.read memory.read memory.write activity.read activity.write github.app_token"
    ).split()
)

# Barb lanes: same hub agent surface as `operator`, including owner-tap approval (`staff.approve`,
# #4148) so a Barb can approve another Barb's MEDIUM proposals. HIGH/CRITICAL/OWNER_ONLY actions
# still require the owner (OWNER_APPROVED_RISKS in approval_authority.py).
BARB_ROLE_SCOPES: tuple[str, ...] = tuple(sorted(_OPERATOR_PRESET_SCOPES))

SCOPE_PRESETS = {
    "admin": ["*"],
    "operator": list(_OPERATOR_PRESET_SCOPES),
    "viewer": ["assistant.chat", "staff.read", "fleet.read"],
    "barb": list(BARB_ROLE_SCOPES),
    # Barb (Grok Bot), Claude Cowork, Codex orchestrate staff runs and cancel stale runs, but cannot write holds/admin.
    "bot": (
        "remediation.dispatch workflows.dispatch heavy-tests.dispatch coordination.write "
        "coordination.related.read proposals.write "
        "staff.read staff.chat staff.dispatch staff.cancel memory.read memory.shared.summarize"
    ).split(),
    "fleet-peer": sorted(FLEET_PEER_SCOPES),
    # Agent-safe runner count target only (#2889); pair with ``bot`` for staff surfaces.
    "runner-scaler": ["runners.scale", "fleet.read", "staff.read", "staff.chat"],
    "loopback": sorted(LOOPBACK_SCOPES),
    # A Tailscale sign-in from another tailnet device, e.g. the owner's phone (#1770).
    "tailnet-approver": ["staff.approve"],
    "email-intake": ["intake.proposals.create"],
}

SCOPE_ALIASES: dict[str, str] = {
    "feature-requests.manage": "code-requests.manage",
    "code-requests.manage": "feature-requests.manage",
}


def principal_has_scope(principal: Principal, required_scope: str) -> bool:
    """True when any of the principal's role presets grants ``required_scope`` (``*`` and ``x.*`` wildcards)."""
    principal_scopes: set[str] = set(principal.scopes)
    for role in principal.roles:
        principal_scopes.update(SCOPE_PRESETS.get(role, []))
    if "*" in principal_scopes:
        return True
    alias = SCOPE_ALIASES.get(required_scope)
    return any(
        s == required_scope
        or (alias is not None and s == alias)
        or (s.endswith("*") and (required_scope.startswith(s[:-1]) or (alias is not None and alias.startswith(s[:-1]))))
        for s in principal_scopes
    )


def _resolve_principal_optional(request: Request, header_token: str | None) -> Principal | None:
    """Resolve a principal from a Bearer token, session, or Tailscale identity
    headers (#1755) WITHOUT raising.

    Mirrors the credential resolution in ``require_principal`` but returns
    ``None`` instead of a 401 when no valid credential is present. Used by
    ``require_fleet_peer`` so the fleet-token path can be tried as a fallback.
    """
    if header_token and header_token.startswith("Bearer "):
        raw_token = header_token.replace("Bearer ", "")
        prin = identity_manager.verify_token(raw_token)
        if prin:
            return prin

    session = _optional_session(request)
    if session:
        principal_id = session.get("principal_id")
        session_id = session.get("session_id")
        if principal_id and principal_id in identity_manager.principals:
            if session_id and not sm.touch_session(session_id):
                return None
            return identity_manager.principals[principal_id]

    # Phone sign-in over the tailnet via Tailscale identity headers (#1755).
    from tailnet_identity import tailnet_principal  # noqa: PLC0415

    return tailnet_principal(request)


@functools.cache
def require_scope(required_scope: str):
    def checker(
        request: Request,
        header_token: str | None = Depends(auth_header),
        cookie_token: str | None = Depends(auth_cookie),
    ) -> Principal:
        overrides = getattr(request.app, "dependency_overrides", {})
        if require_principal in overrides:
            override_fn = overrides[require_principal]
            prin = override_fn() if callable(override_fn) else override_fn
            if isinstance(prin, Principal):
                if principal_has_scope(prin, required_scope):
                    return prin
                raise HTTPException(
                    status_code=403,
                    detail={
                        "error": "Authorization failed",
                        "required_scope": required_scope,
                        "principal": prin.id,
                    },
                )
        if require_orchestrator_peer in overrides:
            return Principal(
                id="test-orchestrator",
                type="bot",
                name="Test Orchestrator",
                roles=["admin"],
            )
        if require_fleet_peer in overrides:
            return Principal(id="test-peer", type="bot", name="Test Peer", roles=["fleet-peer"])

        # 1. Bearer token, session, or Tailscale identity headers (#1755)
        prin = _resolve_principal_optional(request, header_token)
        hub_token = _hub_fleet_token()
        presented = _presented_bearer(header_token)
        if prin is None and hub_token and presented and hmac.compare_digest(presented, hub_token):
            prin = Principal(id="fleet-peer", type="bot", name="Fleet Peer", roles=["fleet-peer"])
        if prin is None and required_scope == "staff.read" and not hub_token:
            prin = Principal(
                id="anonymous:tailnet",
                type="human",
                name="Anonymous Tailnet",
                roles=["viewer"],
            )
        if prin is None:
            _reject_unauthenticated_bearer(header_token)
        if prin is None and loopback_fallback_allowed(request):
            prin = _loopback_principal()

        if prin is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        if (
            _is_loopback_synthetic_principal(prin)
            and required_scope in LOOPBACK_OPERATOR_WRITE_SCOPES
            and not _loopback_operator_writes_enabled()
        ):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "Loopback operator writes are disabled in production",
                    "required_scope": required_scope,
                    "hint": (
                        "Use an authenticated operator session or set "
                        "DASHBOARD_LOOPBACK_OPERATOR_WRITES=1 for local dev only"
                    ),
                },
            )
        if principal_has_scope(prin, required_scope):
            return prin
        raise HTTPException(
            status_code=403,
            detail={
                "error": "Authorization failed",
                "required_scope": required_scope,
                "principal": prin.id,
            },
        )

    return checker


@functools.cache
def _require_any_scope_impl(scopes: tuple[str, ...]):
    """Like ``require_scope`` but succeeds when the principal has any listed scope."""

    def checker(
        request: Request,
        header_token: str | None = Depends(auth_header),
        cookie_token: str | None = Depends(auth_cookie),
    ) -> Principal:
        overrides = getattr(request.app, "dependency_overrides", {})
        if require_principal in overrides:
            override_fn = overrides[require_principal]
            prin = override_fn() if callable(override_fn) else override_fn
            if isinstance(prin, Principal):
                if any(principal_has_scope(prin, s) for s in scopes):
                    return prin
                raise HTTPException(
                    status_code=403,
                    detail={
                        "error": "Authorization failed",
                        "required_scopes": list(scopes),
                        "principal": prin.id,
                    },
                )
        if require_orchestrator_peer in overrides:
            return Principal(
                id="test-orchestrator",
                type="bot",
                name="Test Orchestrator",
                roles=["admin"],
            )
        if require_fleet_peer in overrides:
            return Principal(id="test-peer", type="bot", name="Test Peer", roles=["fleet-peer"])

        prin = _resolve_principal_optional(request, header_token)
        hub_token = _hub_fleet_token()
        presented = _presented_bearer(header_token)
        if prin is None and hub_token and presented and hmac.compare_digest(presented, hub_token):
            prin = Principal(id="fleet-peer", type="bot", name="Fleet Peer", roles=["fleet-peer"])
        if prin is None:
            _reject_unauthenticated_bearer(header_token)
        if prin is None and loopback_fallback_allowed(request):
            prin = _loopback_principal()

        if prin is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        if any(principal_has_scope(prin, s) for s in scopes):
            return prin
        raise HTTPException(
            status_code=403,
            detail={
                "error": "Authorization failed",
                "required_scopes": list(scopes),
                "principal": prin.id,
            },
        )

    return checker


def require_any_scope(*scopes: str):
    """Dependency factory: principal must have one of ``scopes`` (OR)."""
    if not scopes:
        raise ValueError("require_any_scope needs at least one scope")
    return _require_any_scope_impl(tuple(scopes))


def _principal_may_read_fleet(principal: Principal) -> bool:
    """True when the principal may pass ``require_fleet_peer`` (read or scoped maintain/control)."""
    return any(principal_has_scope(principal, scope) for scope in ("fleet.read", "fleet.maintain", "fleet.control"))


def _loopback_fleet_reader(
    request: Request,
    header_token: str | None,
    cookie_token: str | None,
) -> Principal | None:
    """Resolve the existing dev loopback identity for unauthenticated fleet reads only."""
    if request.method not in {"GET", "HEAD"}:
        return None
    if header_token is not None or cookie_token is not None:
        return None
    if not loopback_fallback_allowed(request):
        return None
    principal = _loopback_principal()
    return principal if _principal_may_read_fleet(principal) else None


def require_fleet_peer(
    request: Request,
    header_token: str | None = Depends(auth_header),
    cookie_token: str | None = Depends(auth_cookie),
) -> str:
    """Authenticate an intra-fleet caller for hub-reachable fleet routes (#922).

    A request is accepted when EITHER:
      - it carries valid operator credentials (a principal resolved from a
        service token or session), OR
      - it presents ``Authorization: Bearer <HUB_FLEET_TOKEN>`` matching the
        hub's configured ``HUB_FLEET_TOKEN`` (constant-time compare), OR
      - it is a credential-free GET/HEAD from a real loopback peer with the
        existing loopback-auth flag enabled and a fleet-readable principal.

    Policy decision (documented in docs/runbooks/hub-credentials.md): when
    ``HUB_FLEET_TOKEN`` is UNSET on this node, non-coordination fleet reads stay
    tailnet-public so single-node telemetry keeps working. Coordination reads use
    :func:`require_coordination_reader` and fail closed instead (#4850). When the
    token IS set, the fleet trust boundary is enforced and an unauthenticated
    caller gets 401. Reversing that split needs an owner ruling; until one is
    recorded, main's policy is the contract.

    Surrounding whitespace on the configured token is ignored on both sides of
    the compare, and a whitespace-only token is unset, matching
    ``fleet_auth_headers`` (#4850).

    Returns a short principal/peer label for logging; never the token itself.
    """
    return _authenticate_fleet_peer(
        request,
        header_token,
        cookie_token,
        allow_anonymous_when_unset=True,
    )


def require_coordination_reader(
    request: Request,
    header_token: str | None = Depends(auth_header),
    cookie_token: str | None = Depends(auth_cookie),
) -> str:
    """Authenticate a coordination read. Fail closed when the fleet token is unset.

    Claims, jobs, sessions, inbox, and briefings are not tailnet-public telemetry.
    An unauthenticated caller is rejected even when ``HUB_FLEET_TOKEN`` is missing.
    A configured token still uses the same fleet-peer contract as
    :func:`require_fleet_peer`. Loopback dev readers and principals with fleet
    read scope remain accepted.

    Returns a short principal/peer label for logging; never the token itself.
    """
    return _authenticate_fleet_peer(
        request,
        header_token,
        cookie_token,
        allow_anonymous_when_unset=False,
    )


def _authenticate_fleet_peer(
    request: Request,
    header_token: str | None,
    cookie_token: str | None,
    *,
    allow_anonymous_when_unset: bool,
) -> str:
    """Shared fleet-reader decision for telemetry and coordination routes."""
    hub_token = _hub_fleet_token()

    principal = _resolve_principal_optional(request, header_token)
    if principal is not None:
        if _principal_may_read_fleet(principal):
            return f"principal:{principal.id}"
        raise HTTPException(
            status_code=403,
            detail={
                "error": "Fleet authorization failed",
                "required_scope": "fleet.read",
                "principal": principal.id,
            },
        )

    loopback_principal = _loopback_fleet_reader(request, header_token, cookie_token)
    if loopback_principal is not None:
        return f"principal:{loopback_principal.id}"

    # No token configured → telemetry stays tailnet-public; coordination does not.
    if not hub_token:
        if allow_anonymous_when_unset:
            return "anonymous:tailnet"
        raise HTTPException(status_code=401, detail="Fleet authentication required")

    # Token configured → require a constant-time match of the fleet bearer token.
    presented = _presented_bearer(header_token)
    if presented and hmac.compare_digest(presented, hub_token):
        return "fleet-peer"

    raise HTTPException(status_code=401, detail="Fleet authentication required")


def require_orchestrator_peer(
    request: Request,
    header_token: str | None = Depends(auth_header),
) -> str:
    """Authenticate an orchestrator caller for lease/release/queue endpoints (#1173).

    State-changing orchestrator operations (lease, release, queue control) require
    authentication regardless of whether ``HUB_FLEET_TOKEN`` is configured:
      1. An operator principal (resolved from service token or session) is always accepted.
      2. If ``HUB_FLEET_TOKEN`` is configured and matches the presented bearer token
         (constant-time compare), it is accepted as a fleet peer.
      3. If ``DASHBOARD_LOOPBACK_AUTH=1`` and the request originates from loopback,
         it is accepted so a node's local Conductor agent functions without credentials.

    Unauthenticated remote callers (e.g. over the tailnet) are strictly rejected with 401.
    """
    principal = _resolve_principal_optional(request, header_token)
    if principal is not None:
        return f"principal:{principal.id}"

    hub_token = _hub_fleet_token()
    presented = _presented_bearer(header_token)
    if hub_token and presented and hmac.compare_digest(presented, hub_token):
        return "fleet-peer"

    if loopback_fallback_allowed(request):
        return "loopback-dev"

    raise HTTPException(status_code=401, detail="Authentication required")


def resolve_perimeter_principal(request: Request) -> Principal | None:
    """Resolve the calling principal for the structural auth perimeter (#924).

    This mirrors the credential resolution performed by :func:`require_principal`
    but is callable from ASGI middleware (where the route-dependency machinery is
    not yet available). It returns ``None`` instead of raising so the middleware
    can decide the response.

    Resolution order matches ``require_principal``:
      1. ``Authorization: Bearer <service-token>``.
      2. Session cookie (requires SessionMiddleware to have run first).
      3. Tailscale identity headers, only when ``DASHBOARD_TAILSCALE_AUTH=1``
         and the admission conditions in ``tailnet_identity.tailnet_principal``
         hold (delegated to via ``_resolve_principal_optional``).
      4. Loopback development admin, only when ``DASHBOARD_LOOPBACK_AUTH=1`` and
         the transport peer is a loopback address.
    """
    header_token = request.headers.get("Authorization")
    principal = _resolve_principal_optional(request, header_token)
    if principal is not None:
        return principal

    hub_token = _hub_fleet_token()
    presented = _presented_bearer(header_token)
    if hub_token and presented and hmac.compare_digest(presented, hub_token):
        return Principal(id="fleet-peer", type="bot", name="Fleet Peer", roles=["fleet-peer"])

    if loopback_fallback_allowed(request):
        return _loopback_principal()

    return None


def format_caller(principal: Principal) -> str:
    """Return a short identifier string for logging and requested_by fields."""
    if principal.id in (
        "fleet-peer",
        "__loopback__",
        "loopback-dev",
        "test-orchestrator",
        "test-peer",
    ):
        return principal.id
    return f"principal:{principal.id}"
