"""Tests for panel_grounding size pre-check and external tar extraction (#5543)."""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

from staff import panel_grounding

_WORKER = str(Path(panel_grounding.__file__).resolve().with_name("panel_archive_worker.py"))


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
    extracted = [c for c in popen_calls if c and ("archive" in c[0] or "panel_archive_worker" in str(c[0]))]
    assert extracted == [], "size pre-check must skip git archive and extractor when oversized"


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


def _tar_case(kind: str) -> tuple[tarfile.TarInfo, bytes | None]:
    if kind == "traversal":
        return tarfile.TarInfo("../escape.txt"), b"pwned"
    if kind == "absolute":
        return tarfile.TarInfo("/etc/passwd"), b"root:x:0:0"
    if kind == "symlink":
        info = tarfile.TarInfo("badlink")
        info.type, info.linkname = tarfile.SYMTYPE, "../../outside"
        return info, None
    if kind == "fifo":
        info = tarfile.TarInfo("myfifo")
        info.type = tarfile.FIFOTYPE
        return info, None
    return tarfile.TarInfo("big.bin"), b"a" * 2048


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["traversal", "absolute", "symlink", "fifo", "oversized"])
def test_external_extractor_enforces_safety_and_size_guards(tmp_path: Path, kind: str) -> None:
    info, payload = _tar_case(kind)
    dest = tmp_path / f"dest-{kind}"
    res = subprocess.run(
        [sys.executable, "-I", "-S", _WORKER, str(dest), "1024"],
        input=_make_tar_bytes(info, payload),
        capture_output=True,
        check=False,
    )
    assert res.returncode == 1
    assert not (tmp_path / "escape.txt").exists()
    assert not (dest / "big.bin").exists()
