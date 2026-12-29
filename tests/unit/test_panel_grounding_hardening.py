"""Hardening tests for panel grounding and isolated archive extraction (#5556)."""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import pytest

from staff import panel_archive_worker, panel_grounding

_VALID_SHA = "a" * 40


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def _git_repo(path: Path, files: dict[str, bytes] | None = None) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    for rel, content in (files or {"mod.py": b"VALUE = 1\n"}).items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _tar_bytes(entries: list[tuple[tarfile.TarInfo, bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for info, payload in entries:
            archive.addfile(info, io.BytesIO(payload) if payload or info.isfile() else None)
    return buf.getvalue()


def _extract(monkeypatch: pytest.MonkeyPatch, dest: Path, data: bytes, limit: Any, **kw: Any) -> bool:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    return panel_archive_worker.extract(dest, limit, **kw)


@pytest.mark.unit
@pytest.mark.parametrize("bad_ref", ["-q", "--upload-pack=id", "--exec=id", "", "  ", "main\n--all", "bad\x00ref"])
def test_option_prefixed_ref_rejected_in_snapshot_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_ref: str
) -> None:
    def fail_if_called(argv: list[str], **_kw: Any) -> Any:
        raise AssertionError(f"subprocess.run should not be called: {argv}")

    monkeypatch.setattr(panel_grounding, "GROUNDING_REFS", (bad_ref,))
    monkeypatch.setattr(subprocess, "run", fail_if_called)
    with pytest.raises(ValueError):
        panel_grounding._snapshot_commit(tmp_path)
    assert panel_grounding.build_snapshot({"Repo": tmp_path}) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_sha", ["-x", "--exec=id", "--format=zip", "main", "origin/main", "", "a" * 39, "a" * 41, "g" * 40, "A" * 40]
)
def test_extract_archive_rejects_non_sha_and_option_prefixed_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_sha: str
) -> None:
    def fail_if_spawned(argv: list[str], **_kw: Any) -> Any:
        raise AssertionError(f"subprocess.Popen should not be called: {argv}")

    monkeypatch.setattr(subprocess, "Popen", fail_if_spawned)
    with pytest.raises(ValueError):
        panel_grounding._extract_archive(tmp_path, bad_sha, tmp_path / "dest")


@pytest.mark.unit
def test_git_commands_pass_option_terminators(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path / "Repo")
    run_argvs: list[list[str]] = []
    popen_argvs: list[list[str]] = []
    real_run, real_popen = subprocess.run, subprocess.Popen

    def spy_run(argv: list[str], *a: Any, **kw: Any) -> Any:
        run_argvs.append(list(argv))
        return real_run(argv, *a, **kw)

    def spy_popen(argv: list[str], *a: Any, **kw: Any) -> Any:
        popen_argvs.append(list(argv))
        return real_popen(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "run", spy_run)
    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    snap = panel_grounding.build_snapshot({"Repo": repo})
    try:
        assert snap is not None
        rev_parse = [a for a in run_argvs if "rev-parse" in a]
        ls_tree = [a for a in run_argvs if "ls-tree" in a]
        archive = [a for a in popen_argvs if "archive" in a]
        assert rev_parse and ls_tree and archive
        assert all(cmd.index("--end-of-options") == len(cmd) - 2 for cmd in rev_parse)
        assert all(cmd.index("--") == len(cmd) - 2 for cmd in ls_tree)
        assert all(cmd.index("--") == len(cmd) - 2 for cmd in archive)
    finally:
        panel_grounding.remove_snapshot(snap)


@pytest.mark.unit
@pytest.mark.parametrize("bad_limit", [True, False, -1, -100, "10", 1.5, None])
def test_extract_rejects_bool_and_negative_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_limit: Any
) -> None:
    entry = tarfile.TarInfo("ok.txt")
    entry.size = 1
    data = _tar_bytes([(entry, b"a")])
    with pytest.raises(ValueError):
        _extract(monkeypatch, tmp_path / "dest", data, bad_limit)
    with pytest.raises(ValueError):
        _extract(monkeypatch, tmp_path / "dest", data, 1024, max_members=bad_limit)


@pytest.mark.unit
@pytest.mark.parametrize("bad_limit", [True, False, -1, "100", None])
def test_snapshot_commit_rejects_bool_and_negative_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_limit: Any
) -> None:
    monkeypatch.setattr(panel_grounding, "MAX_SNAPSHOT_BYTES", bad_limit)
    with pytest.raises(ValueError):
        panel_grounding._snapshot_commit(tmp_path)


@pytest.mark.unit
def test_extract_rejects_zero_byte_member_bomb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert type(panel_archive_worker.MAX_ARCHIVE_MEMBERS) is int and panel_archive_worker.MAX_ARCHIVE_MEMBERS > 0
    entries = [(tarfile.TarInfo(f"empty_{i}.txt"), b"") for i in range(8)]
    dest = tmp_path / "dest"
    dest.mkdir()
    assert not _extract(monkeypatch, dest, _tar_bytes(entries), 1024, max_members=5)
    assert len(list(dest.iterdir())) <= 5


@pytest.mark.unit
def test_snapshot_commit_skips_repo_exceeding_member_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path / "Repo", {f"f{i}.txt": b"" for i in range(5)})
    monkeypatch.setattr(panel_grounding, "MAX_ARCHIVE_MEMBERS", 3)
    spawned: list[list[str]] = []
    real_popen = subprocess.Popen

    def spy_popen(argv: list[str], *a: Any, **kw: Any) -> Any:
        spawned.append(list(argv))
        return real_popen(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    assert panel_grounding._snapshot_commit(repo) is None
    assert panel_grounding.build_snapshot({"Repo": repo}) is None
    assert not any("archive" in argv for argv in spawned)


@pytest.mark.unit
def test_shared_deadline_fast_fails_without_spawning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expired = time.monotonic() - 1.0
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("must not spawn subprocess.run"))
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: pytest.fail("must not spawn subprocess.Popen"))
    assert panel_grounding._snapshot_commit(tmp_path, deadline=expired) is None
    assert panel_grounding._extract_archive(tmp_path, _VALID_SHA, tmp_path / "dest", deadline=expired) is False


@pytest.mark.unit
@pytest.mark.parametrize("expire_after", ["rev-parse", "ls-tree"])
def test_shared_deadline_stops_later_stages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expire_after: str) -> None:
    repo = _git_repo(tmp_path / "Repo")
    now = [100.0]
    real_run, real_popen = subprocess.run, subprocess.Popen

    def fake_run(argv: list[str], *a: Any, **kw: Any) -> Any:
        if expire_after == "rev-parse" and "ls-tree" in argv:
            raise AssertionError("ls-tree must not spawn after deadline expired")
        result = real_run(argv, *a, **kw)
        if expire_after in argv and result.returncode == 0:
            now[0] += panel_grounding.ARCHIVE_TIMEOUT_SECONDS + 1.0
        return result

    def fake_popen(argv: list[str], *a: Any, **kw: Any) -> Any:
        if "archive" in argv:
            raise AssertionError("archive must not spawn after deadline expired")
        return real_popen(argv, *a, **kw)

    monkeypatch.setattr(panel_grounding.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    assert panel_grounding.build_snapshot({"Repo": repo}) is None


@pytest.mark.unit
def test_extract_archive_redirects_worker_stderr_and_closes_producer_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _git_repo(tmp_path / "Repo")
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    observed: list[tuple[list[str], dict[str, Any], subprocess.Popen[bytes]]] = []
    real_popen = subprocess.Popen

    def spy_popen(argv: list[str], *a: Any, **kw: Any) -> Any:
        proc = real_popen(argv, *a, **kw)
        observed.append((list(argv), dict(kw), proc))
        return proc

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    dest = tmp_path / "dest"
    assert panel_grounding._extract_archive(repo, sha, dest) is True
    assert (dest / "mod.py").is_file()
    producers = [proc for argv, _kw, proc in observed if "archive" in argv]
    workers = [kw for argv, kw, _proc in observed if argv and argv[0] == sys.executable]
    assert len(producers) == 1 and len(workers) == 1
    assert workers[0].get("stderr") == subprocess.DEVNULL
    assert producers[0].stdout is not None and producers[0].stdout.closed


@pytest.mark.unit
def test_extract_rejects_intree_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tarfile.TarInfo("target.txt")
    target.size = 2
    link = tarfile.TarInfo("in_tree_link.txt")
    link.type, link.linkname = tarfile.SYMTYPE, "target.txt"
    dest = tmp_path / "dest"
    dest.mkdir()
    assert not _extract(monkeypatch, dest, _tar_bytes([(target, b"ok"), (link, b"")]), 1024)
    assert not (dest / "in_tree_link.txt").exists() and not (dest / "in_tree_link.txt").is_symlink()


@pytest.mark.unit
@pytest.mark.parametrize(
    "unsafe_name",
    [
        "/abs.txt",
        "\\leading_backslash.txt",
        "\\\\server\\share\\file.txt",
        "C:relative_drive.txt",
        "C:/abs_drive.txt",
        "C:\\win_drive.txt",
        "./C:nested_drive.txt",
        "sub\\..\\escape.txt",
    ],
)
def test_extract_rejects_unsafe_member_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsafe_name: str) -> None:
    entry = tarfile.TarInfo(unsafe_name)
    entry.size = 1
    dest = tmp_path / "dest"
    dest.mkdir()
    assert not _extract(monkeypatch, dest, _tar_bytes([(entry, b"x")]), 1024)


@pytest.mark.unit
def test_is_safe_member_name_rejects_empty_and_nul() -> None:
    assert not panel_archive_worker._is_safe_member_name("")
    assert not panel_archive_worker._is_safe_member_name("a\x00b.txt")
    assert panel_archive_worker._is_safe_member_name("backend/staff/panel_grounding.py")


@pytest.mark.unit
@pytest.mark.parametrize("ref", ["main", "origin/main"])
def test_snapshot_pins_the_branch_even_when_a_tag_shares_its_name(tmp_path: Path, ref: str) -> None:
    repo = _git_repo(tmp_path / "Repo")
    _git(repo, "tag", ref)
    (repo / "mod.py").write_text("branch tip\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "advance")
    if ref == "origin/main":
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    expected = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    assert panel_grounding._snapshot_commit(repo) == expected


@pytest.mark.unit
@pytest.mark.parametrize("ref", ["main~1", "main^", "main@{0}", "main:subdir", "refs/tags/main", "HEAD"])
def test_snapshot_does_not_accept_revision_expressions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ref: str
) -> None:
    monkeypatch.setattr(panel_grounding, "GROUNDING_REFS", (ref,))
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("unexpected git invocation"))
    with pytest.raises(ValueError):
        panel_grounding._snapshot_commit(tmp_path)


@pytest.mark.unit
def test_tree_sizing_cannot_return_a_commit_after_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path / "Repo")
    now = [1.0]
    run = subprocess.run

    def finish_late(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        result = run(argv, **kwargs)
        if "ls-tree" in argv:
            now[0] = 2.0
        return result

    monkeypatch.setattr(panel_grounding.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(subprocess, "run", finish_late)
    assert panel_grounding._snapshot_commit(repo, deadline=2.0) is None


@pytest.mark.unit
@pytest.mark.parametrize("late_stage", ["worker_start", "producer_exit"])
def test_deadline_accounts_for_startup_and_final_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_stage: str
) -> None:
    from unittest.mock import MagicMock

    now = [1.0]
    producer, worker = MagicMock(), MagicMock()
    producer.__enter__.return_value = producer
    worker.wait.return_value = 0

    def spawn(argv: list[str], **_kwargs: Any) -> Any:
        if "archive" in argv:
            return producer
        if late_stage == "worker_start":
            now[0] = 2.0
        return worker

    def finish(**_kwargs: Any) -> int:
        now[0] = 2.0
        return 0

    producer.wait.side_effect = finish
    monkeypatch.setattr(panel_grounding.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(subprocess, "Popen", spawn)
    assert not panel_grounding._extract_archive(tmp_path, _VALID_SHA, tmp_path / "dest", deadline=2.0)
    if late_stage == "worker_start":
        worker.wait.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("name", ["a/./file", "a//file", "a\\file", "dir/file:stream", "file.", "dir/NUL.txt"])
def test_archive_refuses_nonportable_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    assert not _extract(monkeypatch, tmp_path, _tar_bytes([(tarfile.TarInfo(name), b"")]), 0)


@pytest.mark.unit
@pytest.mark.parametrize("kind", [tarfile.CONTTYPE, tarfile.DIRTYPE])
def test_archive_refuses_special_files_and_directory_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: bytes
) -> None:
    entry = tarfile.TarInfo("item")
    entry.type, entry.size = kind, 1
    assert not _extract(monkeypatch, tmp_path, _tar_bytes([(entry, b"x")]), 1)
    assert not (tmp_path / "item").exists()


@pytest.mark.unit
def test_archive_cannot_overwrite_an_earlier_member(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = tarfile.TarInfo("mod.py")
    entry.size = 1
    assert not _extract(monkeypatch, tmp_path, _tar_bytes([(entry, b"a"), (entry, b"b")]), 2)
    assert (tmp_path / "mod.py").read_bytes() == b"a"


@pytest.mark.unit
@pytest.mark.parametrize("deadline", [float("inf"), float("nan"), True, "60"])
def test_invalid_deadline_cannot_launch_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deadline: Any) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("unexpected git invocation"))
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: pytest.fail("unexpected archive invocation"))
    assert panel_grounding._snapshot_commit(tmp_path, deadline=deadline) is None
    assert not panel_grounding._extract_archive(tmp_path, _VALID_SHA, tmp_path / "dest", deadline=deadline)


@pytest.mark.unit
@pytest.mark.parametrize(
    "tail", [b"", bytes(512), b"broken".ljust(512, b"!") + bytes(1024)], ids=["missing", "one-block", "bad-header"]
)
def test_archive_requires_a_complete_end_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: bytes) -> None:
    data = _tar_bytes([(tarfile.TarInfo("first"), b"")])
    assert not _extract(monkeypatch, tmp_path, data[:512] + tail, 0)


@pytest.mark.unit
def test_worker_accepts_an_ordinary_nested_git_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tarfile.TarInfo("src/")
    directory.type = tarfile.DIRTYPE
    file = tarfile.TarInfo("src/point.py")
    file.size = 2
    assert _extract(monkeypatch, tmp_path, _tar_bytes([(directory, b""), (file, b"ok")]), 2, max_members=2)
    assert (tmp_path / "src/point.py").read_bytes() == b"ok"


@pytest.mark.unit
def test_damaged_header_when_reader_bypasses_frombuf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Newer tarfile readers parse members without calling the public frombuf hook."""
    monkeypatch.setattr(panel_archive_worker._GitMember, "frombuf", tarfile.TarInfo.frombuf)
    header = tarfile.TarInfo("first").tobuf()
    assert not _extract(monkeypatch, tmp_path, header + b"!" * 512 + bytes(1024), 0)
    assert _extract(monkeypatch, tmp_path, header + bytes(1024), 0)
