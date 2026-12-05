"""The hook bridge re-execs under the dashboard venv when fastapi is missing (#4914)."""

from __future__ import annotations

import builtins
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = ROOT / "scripts" / "agent-bus-hook-bridge.py"


def _load_bridge() -> object:
    spec = importlib.util.spec_from_file_location("agent_bus_hook_bridge_4914", BRIDGE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["agent_bus_hook_bridge_4914"] = module
    spec.loader.exec_module(module)
    return module


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return path


def _block_backend_import(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def _import(name: str, globals=None, locals=None, fromlist=(), level: int = 0):  # noqa: ANN001
        if name == "agent_bus" or name.startswith("agent_bus."):
            raise ImportError("No module named 'fastapi'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _import)


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["session-start", "pre-push"])
def test_bridge_reexecs_under_venv_python_when_fastapi_import_fails(
    mode: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bridge = _load_bridge()
    root = tmp_path / "dashboard"
    exe = _touch(root / ".venv" / "bin" / "python")
    monkeypatch.setattr(bridge, "_paths", lambda: root)
    monkeypatch.delenv(bridge.VENV_REEXEC_ENV_VAR, raising=False)
    monkeypatch.setattr(sys, "argv", [str(BRIDGE), mode])
    _block_backend_import(monkeypatch)
    exec_called: dict[str, object] = {}

    def fake_execve(file: str, args: list[str], env: dict[str, str]) -> None:
        exec_called["file"] = file
        exec_called["args"] = args
        exec_called["guard"] = env.get(bridge.VENV_REEXEC_ENV_VAR)

    monkeypatch.setattr(bridge.os, "execve", fake_execve)

    assert bridge.main() == 0

    assert exec_called["file"] == str(exe)
    assert exec_called["args"] == [str(exe), str(BRIDGE), mode]
    assert exec_called["guard"] == "1"
    assert capsys.readouterr().err == ""


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["session-start", "pre-push"])
def test_bridge_fails_open_one_line_when_no_venv_exists(
    mode: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bridge = _load_bridge()
    root = tmp_path / "dashboard"
    root.mkdir()
    monkeypatch.setattr(bridge, "_paths", lambda: root)
    monkeypatch.delenv(bridge.VENV_REEXEC_ENV_VAR, raising=False)
    monkeypatch.setattr(sys, "argv", [str(BRIDGE), mode])
    _block_backend_import(monkeypatch)
    monkeypatch.setattr(bridge.os, "execve", lambda *_args, **_kwargs: pytest.fail("execve"))

    assert bridge.main() == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count("\n") == 1
    assert "failing open" in captured.err
    assert "fastapi" in captured.err


@pytest.mark.unit
def test_bridge_fails_open_one_line_when_venv_reexec_guard_is_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bridge = _load_bridge()
    root = tmp_path / "dashboard"
    _touch(root / ".venv" / "bin" / "python")
    monkeypatch.setattr(bridge, "_paths", lambda: root)
    monkeypatch.setenv(bridge.VENV_REEXEC_ENV_VAR, "1")
    monkeypatch.setattr(sys, "argv", [str(BRIDGE), "session-start"])
    _block_backend_import(monkeypatch)
    monkeypatch.setattr(bridge.os, "execve", lambda *_args, **_kwargs: pytest.fail("execve"))

    assert bridge.main() == 0

    captured = capsys.readouterr()
    assert captured.err.count("\n") == 1
    assert "failing open" in captured.err


@pytest.mark.unit
@pytest.mark.parametrize("release_name", ["current", "live"])
def test_bridge_reexecs_parent_venv_when_root_is_release_dir(
    release_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    deploy = tmp_path / "deploy"
    root = deploy / release_name
    root.mkdir(parents=True)
    exe = _touch(deploy / ".venv" / "bin" / "python")
    monkeypatch.setattr(bridge, "_paths", lambda: root)
    monkeypatch.delenv(bridge.VENV_REEXEC_ENV_VAR, raising=False)
    monkeypatch.setattr(sys, "argv", [str(BRIDGE), "session-start"])
    _block_backend_import(monkeypatch)
    exec_called: dict[str, object] = {}

    def fake_execve(file: str, args: list[str], env: dict[str, str]) -> None:
        exec_called["file"] = file
        exec_called["guard"] = env.get(bridge.VENV_REEXEC_ENV_VAR)

    monkeypatch.setattr(bridge.os, "execve", fake_execve)

    assert bridge.main() == 0
    assert exec_called["file"] == str(exe)
    assert exec_called["guard"] == "1"


@pytest.mark.unit
def test_bridge_reexecs_windows_venv_python_when_unix_path_is_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _load_bridge()
    root = tmp_path / "dashboard"
    exe = _touch(root / ".venv" / "Scripts" / "python.exe")
    monkeypatch.setattr(bridge, "_paths", lambda: root)
    monkeypatch.delenv(bridge.VENV_REEXEC_ENV_VAR, raising=False)
    monkeypatch.setattr(sys, "argv", [str(BRIDGE), "session-start"])
    _block_backend_import(monkeypatch)
    exec_called: dict[str, object] = {}

    def fake_execve(file: str, args: list[str], env: dict[str, str]) -> None:
        exec_called["file"] = file

    monkeypatch.setattr(bridge.os, "execve", fake_execve)

    assert bridge.main() == 0
    assert exec_called["file"] == str(exe)


@pytest.mark.unit
def test_bridge_fails_open_when_already_running_venv_interpreter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bridge = _load_bridge()
    root = tmp_path / "dashboard"
    exe = _touch(root / ".venv" / "bin" / "python")
    monkeypatch.setattr(bridge, "_paths", lambda: root)
    monkeypatch.delenv(bridge.VENV_REEXEC_ENV_VAR, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "argv", [str(BRIDGE), "session-start"])
    _block_backend_import(monkeypatch)
    monkeypatch.setattr(bridge.os, "execve", lambda *_args, **_kwargs: pytest.fail("execve"))

    assert bridge.main() == 0
    assert capsys.readouterr().err.count("\n") == 1
