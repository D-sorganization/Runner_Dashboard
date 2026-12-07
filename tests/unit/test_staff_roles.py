"""Unit tests for staff role registry, schema validation, and mtime caching (#1300)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from staff import roles as roles_mod
from staff.rm_sync import source_status
from staff.runner import RunRequest, StaffRunner
from staff.store import RunStore


@pytest.fixture(autouse=True)
def _reset_cache() -> Iterator[None]:
    roles_mod.clear_roles_cache()
    yield
    roles_mod.clear_roles_cache()


_VALID_ROLE_DICT: dict[str, Any] = {
    "name": "cartographer",
    "title": "Cartographer - Fleet Map & Dependency Auditor",
    "summary": "Maintains the architecture maps, cross-repository dependency graphs, and contract seams.",
    "playbook": "docs/fleet-cartographer.md",
    "prompt_template": "docs/templates/cartographer-report.md",
    "instructions": "Audit fleet dependencies and enforce architecture map freshness.",
    "providers": ["claude", "antigravity"],
    "model": "default",
    "schedule": "0 2 * * 1",
    "window": {"start": "01:00", "end": "05:00"},
    "repos": ["Runner_Dashboard", "Repository_Management"],
    "scope": {
        "audits": ["architecture-maps", "contract-seams"],
        "owns": ["docs/architecture/"],
    },
    "budget": {"usd_per_run": 2.0, "usd_per_day": 10.0},
    "permissions": {
        "lease": True,
        "push_branch": True,
        "open_pr": True,
        "merge": False,
        "host_shell": False,
        "notify_user": False,
    },
    "reports_to": "orchestrator",
    "holds": ["no manual architecture doc drift"],
    "surface": "dashboard",
    "persona": "Detail-oriented mapmaker and systems architect.",
    "group": "Architecture",
    "chat": {
        "providers": ["claude"],
        "read_only_tools": ["view_file", "search_code"],
    },
}


@pytest.mark.unit
def test_indexed_code_search_is_supported_but_unknown_tools_still_fail() -> None:
    from staff.validator import validate_role_data

    role = {**_VALID_ROLE_DICT, "chat": {"tools": ["search_code"]}}
    assert not validate_role_data(role)
    role["chat"] = {"tools": ["invented_search_tool"]}
    assert any("unsupported tool" in error for error in validate_role_data(role))


@pytest.mark.unit
def test_parse_role_loads_full_schema_and_chat_fields() -> None:
    spec = roles_mod.parse_role(_VALID_ROLE_DICT, source_path="/path/cartographer.yml")
    assert spec.name == "cartographer"
    assert spec.title == "Cartographer - Fleet Map & Dependency Auditor"
    assert spec.prompt_template == "docs/templates/cartographer-report.md"
    assert spec.scope == {
        "audits": ["architecture-maps", "contract-seams"],
        "owns": ["docs/architecture/"],
    }
    assert spec.persona == "Detail-oriented mapmaker and systems architect."
    assert spec.group == "Architecture"
    assert spec.chat == {
        "providers": ["claude"],
        "read_only_tools": ["view_file", "search_code"],
    }
    assert spec.valid is True
    assert spec.errors == ()
    assert spec.dispatchable is True

    d = spec.to_dict()
    assert d["prompt_template"] == "docs/templates/cartographer-report.md"
    assert d["scope"] == spec.scope
    assert d["persona"] == spec.persona
    assert d["group"] == "Architecture"
    assert d["chat"] == spec.chat
    assert d["valid"] is True
    assert d["errors"] == []
    assert d["error"] is None


@pytest.mark.unit
def test_valid_role_file_passes_schema_validation(tmp_path: Path) -> None:
    roles_dir = tmp_path / "roles"
    roles_dir.mkdir()
    role_file = roles_dir / "cartographer.yml"
    role_file.write_text(yaml.dump(_VALID_ROLE_DICT), encoding="utf-8")

    roles = roles_mod.load_roles(roles_dir)
    assert "cartographer" in roles
    spec = roles["cartographer"]
    assert spec.valid is True
    assert spec.errors == ()
    assert spec.dispatchable is True


@pytest.mark.unit
def test_role_file_with_schema_error_surfaced_as_invalid(tmp_path: Path) -> None:
    roles_dir = tmp_path / "roles"
    roles_dir.mkdir()
    # Missing required 'instructions', bad schedule cron, negative budget
    bad_role = dict(_VALID_ROLE_DICT)
    bad_role["name"] = "bad-role"
    del bad_role["instructions"]
    bad_role["schedule"] = "not a valid cron"
    bad_role["budget"] = {"usd_per_run": -5.0, "usd_per_day": 10.0}

    (roles_dir / "bad-role.yml").write_text(yaml.dump(bad_role), encoding="utf-8")

    roles = roles_mod.load_roles(roles_dir)
    assert "bad-role" in roles
    spec = roles["bad-role"]
    assert spec.valid is False
    assert len(spec.errors) > 0
    # Error message should mention missing instructions or invalid schedule
    combined = " ".join(spec.errors)
    assert "instructions" in combined or "schedule" in combined or "budget" in combined


@pytest.mark.unit
def test_corrupt_yaml_file_surfaced_as_invalid(tmp_path: Path) -> None:
    roles_dir = tmp_path / "roles"
    roles_dir.mkdir()
    (roles_dir / "broken.yml").write_text("- not\n- a\n- mapping\n", encoding="utf-8")
    (roles_dir / "syntax_err.yml").write_text("name: [unclosed bracket", encoding="utf-8")

    roles = roles_mod.load_roles(roles_dir)
    assert "broken" in roles
    assert roles["broken"].valid is False
    assert roles["broken"].dispatchable is False
    assert any("mapping" in err.lower() for err in roles["broken"].errors)

    assert "syntax_err" in roles
    assert roles["syntax_err"].valid is False
    assert roles["syntax_err"].dispatchable is False
    assert len(roles["syntax_err"].errors) > 0


@pytest.mark.unit
def test_mtime_cache_reads_once_per_change(tmp_path: Path) -> None:
    roles_dir = tmp_path / "roles"
    roles_dir.mkdir()
    f1 = roles_dir / "cartographer.yml"
    f1.write_text(yaml.dump(_VALID_ROLE_DICT), encoding="utf-8")

    # Initial load reads files
    roles1 = roles_mod.load_roles(roles_dir)
    assert "cartographer" in roles1

    # Second load: without modifying file, read_text should NOT be called
    with patch.object(Path, "read_text", side_effect=AssertionError("Should not read unchanged file")):
        roles2 = roles_mod.load_roles(roles_dir)
        assert roles2["cartographer"].name == "cartographer"

    # Modify file: update mtime to future
    new_mtime = f1.stat().st_mtime_ns + 10_000_000_000
    mod_data = dict(_VALID_ROLE_DICT)
    mod_data["title"] = "Updated Cartographer"
    f1.write_text(yaml.dump(mod_data), encoding="utf-8")
    import os

    os.utime(f1, ns=(new_mtime, new_mtime))

    roles3 = roles_mod.load_roles(roles_dir)
    assert roles3["cartographer"].title == "Updated Cartographer"


@pytest.mark.unit
def test_role_validation_errors_and_source_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roles_dir = tmp_path / "roles"
    roles_dir.mkdir()
    (roles_dir / "cartographer.yml").write_text(yaml.dump(_VALID_ROLE_DICT), encoding="utf-8")
    (roles_dir / "broken.yml").write_text("- not\n- a\n- mapping\n", encoding="utf-8")

    monkeypatch.setenv("STAFF_ROLES_DIR", str(roles_dir))
    monkeypatch.setenv("STAFF_RM_ROOT", str(tmp_path))

    errors = roles_mod.role_validation_errors(roles_dir)
    assert "broken.yml" in errors
    assert "cartographer.yml" not in errors

    status = source_status(tmp_path, state_path=tmp_path / "state.json")
    assert "validation_errors" in status
    assert "broken.yml" in status["validation_errors"]


@pytest.mark.unit
def test_invalid_role_cannot_be_dispatched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roles_dir = tmp_path / "roles"
    roles_dir.mkdir()
    (roles_dir / "broken.yml").write_text("- not\n- a\n- mapping\n", encoding="utf-8")

    monkeypatch.setenv("STAFF_ROLES_DIR", str(roles_dir))
    store = RunStore(tmp_path / "runs.sqlite3")
    runner = StaffRunner(store=store, roles_loader=lambda: roles_mod.load_roles(roles_dir))

    req = RunRequest(role="broken", prompt="test")
    with pytest.raises(ValueError, match="not dispatchable"):
        runner.plan(req)


@pytest.mark.unit
def test_parse_role_with_fleet_actions_and_approvals() -> None:
    role_dict = dict(_VALID_ROLE_DICT)
    role_dict["permissions"] = dict(_VALID_ROLE_DICT["permissions"])
    role_dict["permissions"]["fleet_actions"] = ["runner.start", "runner.stop"]
    role_dict["permissions"]["approvals"] = {"runner.start": "confirm", "runner.stop": "owner"}

    spec = roles_mod.parse_role(role_dict, source_path="/path/test.yml")
    assert spec.fleet_actions == ("runner.start", "runner.stop")
    assert spec.approvals == {"runner.start": "confirm", "runner.stop": "owner"}

    d = spec.to_dict()
    assert d["fleet_actions"] == ["runner.start", "runner.stop"]
    assert d["approvals"] == {"runner.start": "confirm", "runner.stop": "owner"}


@pytest.mark.unit
def test_role_without_library_read_gets_no_library_scope() -> None:
    """#2623: default-off; nothing turns this on implicitly."""
    from staff.role_spec import RoleSpec

    assert RoleSpec(name="r", title="R").library_read is False
    assert RoleSpec(name="r", title="R", permissions={"code_read_only": True}).library_read is False


@pytest.mark.unit
def test_library_read_requires_literal_true() -> None:
    """#2623: only the literal ``True`` enables the capability; default-deny otherwise."""
    from staff.role_spec import RoleSpec

    assert RoleSpec(name="r", title="R", permissions={"library_read": "yes"}).library_read is False
    assert RoleSpec(name="r", title="R", permissions={"library_read": 1}).library_read is False
    assert RoleSpec(name="r", title="R", permissions={"library_read": False}).library_read is False
    assert RoleSpec(name="r", title="R", permissions={"library_read": True}).library_read is True


@pytest.mark.unit
def test_parse_role_does_not_retain_top_level_scopes_for_run_tokens() -> None:
    """RM#2393: arbitrary top-level ``scopes`` in role YAML are not part of RoleSpec or run-token minting."""
    role_dict = dict(_VALID_ROLE_DICT)
    role_dict["scopes"] = ["admin", "owner", "proposals.write"]
    role_dict["permissions"] = dict(_VALID_ROLE_DICT["permissions"])
    role_dict["permissions"]["library_read"] = True
    spec = roles_mod.parse_role(role_dict, source_path="/path/scout.yml")
    dumped = spec.to_dict()
    assert "scopes" not in dumped
    assert spec.library_read is True


@pytest.mark.unit
@pytest.mark.parametrize(("level", "ok"), [("owner", True), ("confirm", False), ("auto", False)])
def test_vhdx_compaction_default_approval_is_owner(level: str, ok: bool) -> None:
    """#1332: a role may not approve a disk-compaction request below owner level."""
    from staff.validator import DEFAULT_ACTION_APPROVALS, validate_role_data

    assert DEFAULT_ACTION_APPROVALS["host.vhdx_compact"] == "owner"
    role_dict = dict(_VALID_ROLE_DICT)
    role_dict["permissions"] = dict(_VALID_ROLE_DICT["permissions"])
    role_dict["permissions"]["fleet_actions"] = ["host.vhdx_compact"]
    role_dict["permissions"]["approvals"] = {"host.vhdx_compact": level}
    problems = validate_role_data(role_dict)
    assert (problems == []) is ok
    if not ok:
        assert any("cannot loosen default policy" in p for p in problems)


@pytest.mark.unit
def test_validate_role_fleet_actions_and_approvals(tmp_path: Path) -> None:
    from staff.validator import validate_role_data

    role_dict = dict(_VALID_ROLE_DICT)
    role_dict["permissions"] = dict(_VALID_ROLE_DICT["permissions"])
    role_dict["permissions"]["fleet_actions"] = ["queue.diagnose", "runner.start"]
    role_dict["permissions"]["approvals"] = {
        "queue.diagnose": "auto",
        "runner.start": "confirm",
    }
    assert validate_role_data(role_dict) == []

    # Unknown action fails
    bad_action = dict(role_dict)
    bad_action["permissions"] = dict(role_dict["permissions"])
    bad_action["permissions"]["fleet_actions"] = ["runner.burn_down"]
    problems = validate_role_data(bad_action)
    assert any("unknown fleet action" in p for p in problems)

    # Loosening default approval fails (e.g. runner.stop default confirm -> auto)
    loosen = dict(role_dict)
    loosen["permissions"] = dict(role_dict["permissions"])
    loosen["permissions"]["fleet_actions"] = ["runner.stop"]
    loosen["permissions"]["approvals"] = {"runner.stop": "auto"}
    problems_loosen = validate_role_data(loosen)
    assert any("cannot loosen default policy" in p for p in problems_loosen)

    # Approvals without fleet actions fails
    no_actions = dict(role_dict)
    no_actions["permissions"] = dict(role_dict["permissions"])
    no_actions["permissions"].pop("fleet_actions", None)
    no_actions["permissions"]["approvals"] = {"runner.start": "confirm"}
    problems_no_actions = validate_role_data(no_actions)
    assert any("approvals declared without fleet_actions" in p for p in problems_no_actions)


@pytest.mark.unit
def test_validator_accepts_tool_and_scope_grants() -> None:
    """RM roles with ``tools``/``scopes`` (RM#1732) must not be marked invalid."""
    from staff.validator import validate_role_data

    role_dict = dict(_VALID_ROLE_DICT, tools=["submit_proposal"], scopes=["proposals.write"])
    assert validate_role_data(role_dict) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("tools", "submit_proposal"),
        ("tools", ["submit_proposal", "submit_proposal"]),
        ("scopes", [""]),
        ("scopes", {"proposals.write": True}),
    ],
)
def test_validator_rejects_malformed_tool_and_scope_grants(key: str, value: object) -> None:
    from staff.validator import validate_role_data

    problems = validate_role_data(dict(_VALID_ROLE_DICT, **{key: value}))
    assert any(key in p for p in problems), problems


@pytest.mark.unit
def test_validator_accepts_avatar_field() -> None:
    """RM roles may carry an optional ``avatar`` string (#2680, #3092)."""
    from staff.validator import validate_role_data

    role_dict = dict(_VALID_ROLE_DICT, avatar="barb.webp")
    assert validate_role_data(role_dict) == []


@pytest.mark.unit
def test_parse_role_carries_avatar_through_to_dict() -> None:
    """RoleSpec and to_dict round-trip the optional ``avatar`` field (#3092)."""
    spec = roles_mod.parse_role(dict(_VALID_ROLE_DICT, avatar="barb.webp"), source_path="/path/barb.yml")
    assert spec.avatar == "barb.webp"
    assert spec.to_dict()["avatar"] == "barb.webp"

    spec_no_avatar = roles_mod.parse_role(_VALID_ROLE_DICT, source_path="/path/cartographer.yml")
    assert spec_no_avatar.avatar is None
    assert spec_no_avatar.to_dict()["avatar"] is None


@pytest.mark.unit
def test_every_schema_property_is_known_to_the_validator() -> None:
    """The schema and the hand-written validator must name the same top-level fields."""
    import json

    from staff import validator

    schema = json.loads((Path(validator.__file__).parent / "schema.json").read_text("utf-8"))
    known = set(validator.REQUIRED_FIELDS) | set(validator.OPTIONAL_FIELDS)
    assert set(schema["properties"]) == known


_MOCK_OVERLAY = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "overlay" / "mock-overlay.json"


def _write_overlay(tmp_path: Path, roles_dir_name: str = "roles") -> Path:
    import json

    data = json.loads(_MOCK_OVERLAY.read_text(encoding="utf-8"))
    data["roles_dir"] = roles_dir_name
    overlay_path = tmp_path / "overlay" / "overlay.json"
    overlay_path.parent.mkdir(parents=True, exist_ok=True)
    overlay_path.write_text(json.dumps(data), encoding="utf-8")
    return overlay_path


@pytest.mark.unit
def test_overlay_roles_dir_is_used_when_no_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#3082 category 3: an overlay-declared roles_dir is used with no STAFF_ROLES_DIR set."""
    monkeypatch.delenv(roles_mod.ROLES_DIR_ENV, raising=False)
    overlay_path = _write_overlay(tmp_path)
    overlay_roles_dir = overlay_path.parent / "roles"
    overlay_roles_dir.mkdir()
    monkeypatch.setenv("RD_OVERLAY_PATH", str(overlay_path))

    assert roles_mod.roles_dir() == overlay_roles_dir


@pytest.mark.unit
def test_env_override_wins_over_overlay_roles_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit STAFF_ROLES_DIR still wins over an overlay-declared roles_dir."""
    overlay_path = _write_overlay(tmp_path)
    (overlay_path.parent / "roles").mkdir()
    monkeypatch.setenv("RD_OVERLAY_PATH", str(overlay_path))

    env_roles_dir = tmp_path / "env-roles"
    env_roles_dir.mkdir()
    monkeypatch.setenv(roles_mod.ROLES_DIR_ENV, str(env_roles_dir))

    assert roles_mod.roles_dir() == env_roles_dir


@pytest.mark.unit
def test_missing_overlay_roles_dir_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An overlay-declared roles_dir that doesn't exist on disk degrades gracefully, not a hard failure."""
    monkeypatch.delenv(roles_mod.ROLES_DIR_ENV, raising=False)
    overlay_path = _write_overlay(tmp_path, roles_dir_name="does-not-exist")
    monkeypatch.setenv("RD_OVERLAY_PATH", str(overlay_path))

    # No sibling checkout present either in this sandbox: falls all the way through to None,
    # proving the overlay miss didn't raise (it just didn't supply a directory). The sibling
    # scan is rooted at the module's own location, so an operator-host Repository_Management
    # checkout must be anchored out of it too, not just Path.home (#4977).
    monkeypatch.setattr(roles_mod, "__file__", str(tmp_path / "a" / "b" / "c" / "roles.py"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "no-such-home")
    assert roles_mod.roles_dir() is None


@pytest.mark.unit
def test_no_overlay_configured_leaves_roles_dir_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset RD_OVERLAY_PATH: behaviour is unchanged (overlay_contract's backward-compat contract)."""
    monkeypatch.delenv("RD_OVERLAY_PATH", raising=False)
    monkeypatch.delenv(roles_mod.ROLES_DIR_ENV, raising=False)
    monkeypatch.setattr(roles_mod, "__file__", str(tmp_path / "a" / "b" / "c" / "roles.py"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "no-such-home")

    assert roles_mod.roles_dir() is None
