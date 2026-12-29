"""Fleet decision panel (#2511): model pass-through, read-only repo grounding and Barb turnover on completion."""

from __future__ import annotations

import asyncio
import io
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from staff.adapters import get_adapter
from staff.barb_continuity import BarbContinuityStore
from staff.chat_streaming import TurnStreamOutput
from staff.conversations import get_conversation_store, reset_conversation_store
from staff.panel import (
    PanelSpeaker,
    TurnOutcome,
    build_turn_prompt,
    panel_result,
    run_panel,
    start_panel_thread,
)
from staff.panel_models import PanelCreateRequest
from staff.thread_bus import reset_thread_bus

from staff import panel_grounding

SEATS = [
    {"name": "Argon", "perspective": "efficiency", "provider": "antigravity", "model": "gemini-4-argon-high"},
    {"name": "Astra", "perspective": "architecture", "provider": "codex", "model": "gpt-6-astra"},
    {"name": "Fable", "perspective": "skeptic", "provider": "claude", "model": "claude-fable-5-1"},
]


@pytest.fixture(autouse=True)
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "staff_runs.sqlite3"))
    monkeypatch.setenv("STAFF_KNOWLEDGE_DIR", str(tmp_path / "knowledge"))
    monkeypatch.setenv("BARB_CONTINUITY_DB", str(tmp_path / "barb_default.sqlite3"))
    reset_conversation_store()
    reset_thread_bus()
    yield
    reset_conversation_store()
    reset_thread_bus()


def _request(**overrides: Any) -> PanelCreateRequest:
    data: dict[str, Any] = {"topic": "Adopt a shared BuildKit cache?", "experts": SEATS, "rounds": 1}
    data.update(overrides)
    return PanelCreateRequest.model_validate(data)


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "core.autocrlf", "false")
    (path / "mod.py").write_bytes(b"VALUE = 1\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "init")
    (path / "untracked.txt").write_text("secret\n", encoding="utf-8")
    return path


class _Runner:
    async def __call__(self, speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str | None) -> TurnOutcome:
        if speaker.name == "Moderator":
            return TurnOutcome(ok=True, text="**Consensus:** yes.")
        return TurnOutcome(ok=True, text=f"{speaker.name} ok\nSTANCE: agree\nPOSITION: yes")


# ── model pass-through ──────────────────────────────────────────────────────
@pytest.mark.unit
@pytest.mark.parametrize("seat", SEATS, ids=lambda s: s["name"])
def test_each_seat_model_reaches_its_cli_argv(seat: dict[str, str]) -> None:
    argv = get_adapter(seat["provider"]).chat_argv(prompt="q", workdir="/tmp/w", model=seat["model"])
    assert argv[argv.index("--model") + 1] == seat["model"]


# ── grounding ───────────────────────────────────────────────────────────────
@pytest.mark.unit
def test_snapshot_holds_tracked_files_of_main_only(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "Repo")
    snap = panel_grounding.build_snapshot({"Repo": repo})
    assert snap is not None
    try:
        assert (Path(snap) / "Repo" / "mod.py").read_text(encoding="utf-8").strip() == "VALUE = 1"
        assert not (Path(snap) / "Repo" / "untracked.txt").exists()
        assert not (Path(snap) / "Repo" / ".git").exists()
    finally:
        panel_grounding.remove_snapshot(snap)
    assert not Path(snap).exists()


@pytest.mark.unit
def test_snapshot_of_a_non_repo_is_none(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    assert panel_grounding.build_snapshot({"plain": tmp_path / "plain"}) is None


@pytest.mark.asyncio
async def test_seats_run_in_the_snapshot_with_read_tools_only_and_it_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _git_repo(tmp_path / "Runner_Dashboard")
    monkeypatch.setattr("staff.workspace.find_repo_checkout", lambda name: repo)
    proc = MagicMock()
    proc.poll.return_value = 0
    spawned: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    prompts: list[str] = []

    async def fake_stream(**kw: Any) -> TurnStreamOutput:
        return TurnStreamOutput(
            stdout_lines=["ok\nSTANCE: agree\nPOSITION: p\n"], stderr_lines=[], returncode=0, json_lines=False
        )

    adapter = MagicMock()
    adapter.runtime_env.return_value = {}

    def chat_argv(**kw: Any) -> list[str]:
        calls.append(kw)
        prompts.append(kw["prompt"])
        return ["cli"]

    adapter.chat_argv.side_effect = chat_argv

    def spawn(**kw: Any) -> MagicMock:
        spawned.append(kw)
        return proc

    monkeypatch.setattr("staff.panel.get_adapter", lambda _p: adapter)
    monkeypatch.setattr("staff.panel.spawn_cli_process", spawn)
    monkeypatch.setattr("staff.panel.stream_turn_output", fake_stream)
    monkeypatch.setattr("staff.panel.record_panel_turnover", lambda *a, **k: None)

    request = _request(repos=["Runner_Dashboard"])
    thread = start_panel_thread(request, created_by="op", store=get_conversation_store())
    await run_panel(thread.id, request)

    seat_calls, moderator = calls[:3], calls[3]
    snapshot = seat_calls[0]["workdir"]
    assert all(c["workdir"] == snapshot for c in seat_calls)
    for c in seat_calls:
        assert set(c["read_only_tools"]) == {"view_file", "search_code", "list_files"}
    assert [s["cwd"] for s in spawned[:3]] == [snapshot] * 3
    assert moderator["workdir"] != snapshot and not moderator["read_only_tools"]
    assert "Runner_Dashboard" in prompts[0] and "read-only snapshots" in prompts[0]
    assert not Path(snapshot).exists()


@pytest.mark.unit
def test_without_repos_the_prompt_forbids_tools() -> None:
    prompt = build_turn_prompt(_request(), PanelSpeaker("Argon", "p", "claude"), 1, [])
    assert "Do not use tools" in prompt


# ── turnover ────────────────────────────────────────────────────────────────
@pytest.mark.unit
def test_completion_appends_a_barb_turnover_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = BarbContinuityStore(tmp_path / "barb.sqlite3")
    monkeypatch.setattr("staff.panel.get_barb_continuity_store", lambda: store)
    request = _request()
    thread = start_panel_thread(request, created_by="op", store=get_conversation_store())
    asyncio.run(run_panel(thread.id, request, runner=_Runner()))

    notes = store.list_turnover(scope="panel")
    assert len(notes) == 1
    assert "Adopt a shared BuildKit cache?" in notes[0]["summary"]
    assert "consensus reached" in notes[0]["summary"] and thread.id in notes[0]["summary"]


_Processes = list[tuple[list[str], subprocess.Popen[bytes]]]


@pytest.fixture
def processes(monkeypatch: pytest.MonkeyPatch) -> _Processes:
    """Observe real children and optionally substitute a test producer for git archive."""
    children: _Processes = []
    spawn = subprocess.Popen

    def record(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        child = spawn(argv, **kwargs)
        children.append((argv, child))
        return child

    monkeypatch.setattr(subprocess, "Popen", record)
    return children


@pytest.mark.unit
def test_oversized_remote_skips_archive_and_local_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, processes: _Processes
) -> None:
    repo = _git_repo(tmp_path / "Repo")
    _git(repo, "switch", "-c", "remote")
    (repo / "extra").write_bytes(b"x")
    _git(repo, "add", "extra")
    _git(repo, "commit", "-m", "one byte too many")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.setattr(panel_grounding, "MAX_SNAPSHOT_BYTES", (repo / "mod.py").stat().st_size)
    processes.clear()
    snapshot = panel_grounding.build_snapshot({"Repo": repo})
    try:
        assert not any("archive" in argv for argv, _ in processes)
        assert snapshot is None  # local main fits but must not be substituted
        assert not any("main^{commit}" in argv for argv, _ in processes)
    finally:
        panel_grounding.remove_snapshot(snapshot)


@pytest.mark.unit
def test_at_limit_snapshot_uses_external_extractor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, processes: _Processes
) -> None:
    repo = _git_repo(tmp_path / "Repo")
    monkeypatch.setattr(panel_grounding, "MAX_SNAPSHOT_BYTES", (repo / "mod.py").stat().st_size)
    snapshot = panel_grounding.build_snapshot({"Repo": repo})
    try:
        assert snapshot and (Path(snapshot) / "Repo" / "mod.py").is_file()
        assert any(argv[0] == sys.executable and child.returncode == 0 for argv, child in processes)
    finally:
        panel_grounding.remove_snapshot(snapshot)


@pytest.mark.unit
def test_expanded_archive_is_discarded_without_losing_other_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, processes: _Processes
) -> None:
    repo = _git_repo(tmp_path / "Repo")
    good = _git_repo(tmp_path / "Good")
    (repo / ".gitattributes").write_bytes(b"mod.py export-subst\n")
    (repo / "mod.py").write_bytes(b"$Format:%H$")
    _git(repo, "add", ".gitattributes", "mod.py")
    _git(repo, "commit", "-m", "expand commit id on export")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.setattr(panel_grounding, "MAX_SNAPSHOT_BYTES", 40)
    snapshot = panel_grounding.build_snapshot({"Repo": repo, "Good": good})
    try:
        assert snapshot and (Path(snapshot) / "Good" / "mod.py").is_file()
        assert not (Path(snapshot) / "Repo").exists()
        assert sum("archive" in argv and str(repo) in argv for argv, _ in processes) == 1
    finally:
        panel_grounding.remove_snapshot(snapshot)


def _replace_archive(monkeypatch: pytest.MonkeyPatch, command: list[str]) -> None:
    spawn = subprocess.Popen

    def replace(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        return spawn(command if "archive" in argv else argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", replace)


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["traversal", "link", "device", "overflow"])
def test_unsafe_archive_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    archive = tmp_path / "stream.tar"
    with tarfile.open(archive, "w") as stream:
        first = tarfile.TarInfo("first")
        first.size = 1
        stream.addfile(first, io.BytesIO(b"a"))
        entry = tarfile.TarInfo("../escape" if kind == "traversal" else "second")
        if kind == "link":
            entry.type, entry.linkname = tarfile.SYMTYPE, "../../escape"
        elif kind == "device":
            entry.type = tarfile.CHRTYPE
        else:
            entry.size = 1
        stream.addfile(entry, io.BytesIO(b"b"))
    monkeypatch.setattr(panel_grounding, "MAX_SNAPSHOT_BYTES", 1 if kind == "overflow" else 100)
    _replace_archive(
        monkeypatch,
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(open(sys.argv[1], 'rb').read())", str(archive)],
    )
    assert not panel_grounding._extract_archive(tmp_path, "a" * 40, tmp_path / "dest")
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / "dest" / "second").is_symlink()


@pytest.mark.unit
def test_a_stalled_archive_stream_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, processes: _Processes
) -> None:
    monkeypatch.setattr(panel_grounding, "ARCHIVE_TIMEOUT_SECONDS", 0.05)
    _replace_archive(monkeypatch, [sys.executable, "-c", "import time; time.sleep(10)"])
    started = time.monotonic()
    assert not panel_grounding._extract_archive(tmp_path, "a" * 40, tmp_path / "dest")
    assert time.monotonic() - started < 0.5
    assert len(processes) == 2
    assert all(child.returncode is not None and child.returncode != 0 for _, child in processes)


@pytest.mark.asyncio
async def test_cancelling_during_grounding_clears_active_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    from staff.panel import _ACTIVE_PANELS

    async def slow_prepare(_request: PanelCreateRequest) -> str | None:
        await asyncio.sleep(60)
        return None

    monkeypatch.setattr("staff.panel._prepare_grounding", slow_prepare)
    monkeypatch.setattr("staff.panel.record_panel_turnover", lambda *a, **k: None)
    request = _request()
    thread = start_panel_thread(request, created_by="op", store=get_conversation_store())
    task = asyncio.create_task(run_panel(thread.id, request, runner=_Runner()))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert thread.id not in _ACTIVE_PANELS


@pytest.mark.unit
def test_a_turnover_failure_never_fails_the_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> Any:
        raise RuntimeError("db locked")

    monkeypatch.setattr("staff.panel.get_barb_continuity_store", boom)
    request = _request()
    thread = start_panel_thread(request, created_by="op", store=get_conversation_store())
    asyncio.run(run_panel(thread.id, request, runner=_Runner()))
    result = panel_result(get_conversation_store(), thread.id)
    assert result is not None and result["status"] == "complete"
