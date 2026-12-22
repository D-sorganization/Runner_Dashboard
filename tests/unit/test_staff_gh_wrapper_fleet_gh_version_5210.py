"""The staff gh wrapper names fleet-gh version skew instead of a bare ImportError (#5210)."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

_WRAPPER = Path(__file__).resolve().parents[2] / "backend" / "staff" / "wrappers" / "gh"

# An older generation of the shared install: none of the names the wrapper imports.
_OLD_GENERATION_LIB = '''"""Old-generation fleet-gh credential helper."""


def main() -> int:
    return 0
'''


def _load_wrapper(name: str) -> ModuleType:
    loader = SourceFileLoader(name, str(_WRAPPER))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture
def isolated_gh_app_credential() -> Iterator[None]:
    """Hide any cached gh_app_credential and restore the exact prior state afterwards."""
    original = sys.modules.pop("gh_app_credential", None)
    try:
        yield
    finally:
        sys.modules.pop("gh_app_credential", None)
        if original is not None:
            sys.modules["gh_app_credential"] = original


def test_old_generation_lib_reports_named_error_not_import_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    isolated_gh_app_credential: None,
) -> None:
    stub_lib = tmp_path / "fleet-gh"
    stub_lib.mkdir()
    (stub_lib / "gh_app_credential.py").write_text(_OLD_GENERATION_LIB, encoding="utf-8")

    monkeypatch.setenv("FLEET_GH_LIB", str(stub_lib))
    monkeypatch.setenv("STAFF_REAL_GH", "/bin/true")
    # Let the wrapper mutate a copy of sys.path so the stub directory never leaks out.
    monkeypatch.setattr(sys, "path", list(sys.path))

    wrapper = _load_wrapper("staff_wrappers_gh_5210")

    ran: list[list[str]] = []

    def _record_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        ran.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(wrapper.subprocess, "run", _record_run)
    monkeypatch.setattr(sys, "argv", ["gh", "pr", "create", "-t", "feat: x"])

    code = wrapper.main()

    captured = capsys.readouterr()
    assert code == 2
    assert ran == []
    assert "fleet-gh lib too old" in captured.err
    assert "expected apply_fleet_app_token" in captured.err
    assert "FLEET_GH_LIB" in captured.err
    assert "ImportError" not in captured.err
    assert "Traceback" not in captured.err
