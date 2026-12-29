"""Tests for panel_grounding size pre-check, no-retry on oversize, and external tar extraction (#5543)."""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

from staff import panel_grounding, panel_grounding_extract

_EXTRACTOR = str(Path(panel_grounding_extract.__file__).resolve())


def _git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(path: Path, files: dict[str, bytes]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _set_origin_main(repo: Path, branch: str, files: dict[str, bytes]) -> None:
    _git(repo, "checkout", "-q", "-b", branch)
    for rel, content in files.items():
        (repo / rel).write_bytes(content)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", branch)
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))
    _git(repo, "checkout", "-q", "main")


def _make_tar_bytes(info: tarfile.TarInfo, payload: bytes | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        if payload is not None:
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        else:
            tar.addfile(info)
    return buf.getvalue()


@pytest.mark.unit
def test_precheck_skips_extraction_when_tracked_size_exceeds_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "BigRepo", {"big.bin": b"x" * 2048})
    monkeypatch.setattr(panel_grounding, "MAX_SNAPSHOT_BYTES", 1024)
    popen_calls: list[Any] = []
    real_popen = subprocess.Popen
    monkeypatch.setattr(
        "staff.panel_grounding.subprocess.Popen",
        lambda *a, **k: (popen_calls.append(a), real_popen(*a, **k))[1],
    )

    assert panel_grounding.build_snapshot({"BigRepo": repo}) is None
    extracted = [c for c in popen_calls if c and ("archive" in c[0] or "panel_grounding_extract" in str(c[0]))]
    assert extracted == [], "size pre-check must skip git archive and extractor when oversized"


@pytest.mark.unit
@pytest.mark.parametrize("bypass_precheck", [False, True], ids=["precheck", "stream-cap"])
def test_build_snapshot_does_not_retry_main_when_origin_main_is_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bypass_precheck: bool
) -> None:
    repo = _init_repo(tmp_path / "UpstreamDrift", {"small.txt": b"tiny-main"})
    _set_origin_main(repo, "oversized-origin", {"huge.bin": b"y" * 4096})
    monkeypatch.setattr(panel_grounding, "MAX_SNAPSHOT_BYTES", 1024)
    if bypass_precheck:
        monkeypatch.setattr(panel_grounding, "_check_ref_size", lambda *_a, **_k: panel_grounding._ExtractOutcome.OK)

    checked_refs: list[str] = []
    real_extract = panel_grounding._extract_archive_outcome
    monkeypatch.setattr(
        panel_grounding,
        "_extract_archive_outcome",
        lambda root, ref, dest: (checked_refs.append(ref), real_extract(root, ref, dest))[1],
    )

    assert panel_grounding.build_snapshot({"UpstreamDrift": repo}) is None
    assert checked_refs == ["origin/main"]


@pytest.mark.unit
def test_tar_extraction_runs_in_external_subprocess_outside_main_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "Repo", {"src/mod.py": b"VALUE = 42\n"})
    monkeypatch.setattr(
        tarfile,
        "open",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("tarfile.open must not run in main process")),
    )

    snap = panel_grounding.build_snapshot({"Repo": repo})
    assert snap is not None
    try:
        assert (Path(snap) / "Repo" / "src" / "mod.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    finally:
        panel_grounding.remove_snapshot(snap)


def _tar_case(kind: str) -> tuple[tarfile.TarInfo, bytes | None, int]:
    if kind == "traversal":
        return tarfile.TarInfo("../escape.txt"), b"pwned", panel_grounding_extract.EXIT_EXTRACT_ERROR
    if kind == "absolute":
        return tarfile.TarInfo("/etc/passwd"), b"root:x:0:0", panel_grounding_extract.EXIT_EXTRACT_ERROR
    if kind == "symlink":
        info = tarfile.TarInfo("badlink")
        info.type, info.linkname = tarfile.SYMTYPE, "../../outside"
        return info, None, panel_grounding_extract.EXIT_EXTRACT_ERROR
    if kind == "fifo":
        info = tarfile.TarInfo("myfifo")
        info.type = tarfile.FIFOTYPE
        return info, None, panel_grounding_extract.EXIT_EXTRACT_ERROR
    return tarfile.TarInfo("big.bin"), b"a" * 2048, panel_grounding_extract.EXIT_OVERSIZED


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["traversal", "absolute", "symlink", "fifo", "oversized"])
def test_external_extractor_enforces_safety_and_size_guards(tmp_path: Path, kind: str) -> None:
    info, payload, expected_rc = _tar_case(kind)
    dest = tmp_path / f"dest-{kind}"
    res = subprocess.run(
        [sys.executable, _EXTRACTOR, "--dest", str(dest), "--max-bytes", "1024"],
        input=_make_tar_bytes(info, payload),
        capture_output=True,
        check=False,
    )
    assert res.returncode == expected_rc
    assert not (tmp_path / "escape.txt").exists()
    assert not (dest / "big.bin").exists()


@pytest.mark.unit
def test_parse_ls_tree_bytes_handles_submodules_and_weird_filenames() -> None:
    sample = (
        b"100644 blob deadbeef    100\tnormal.py\0"
        b"160000 commit cafebabe       -\tsubmodules/ext\0"
        b"100644 blob 12345678     50\tdir with spaces/a\tb\nc.txt\0"
        b"100644 blob 87654321      0\tempty.txt\0"
    )
    assert panel_grounding._parse_ls_tree_bytes(sample) == 150
