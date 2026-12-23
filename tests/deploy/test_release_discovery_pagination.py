"""RD #5292 failing-first suite: discovery must reach builds past position 15.

The node updater probed only ``/releases?per_page=15`` (page 1), so a published
build at position 16 read as "awaiting release". These tests pin the bounded
paginated walk: typed outcomes only, deterministic ranking, and rejection of
bool/NaN/Inf/overflow/cyclic input before any provider I/O.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "deploy"))

from node_auto_deploy.artifact import pick_release_assets  # noqa: E402
from node_auto_deploy.release_discovery import (  # noqa: E402
    BuildFound,
    CyclicInputError,
    InvalidComparisonKeyError,
    InvalidPageCapError,
    InvalidPageNumberError,
    InvalidPageSizeError,
    NoBuildMatched,
    PageCapExceeded,
    collect_releases,
    discover_build,
    validate_comparison_key,
    validate_release_entry,
)

_SHA = "a" * 40


class _Provider:
    """Serves canned pages and records every (page, page_size) call."""

    def __init__(self, pages: dict[int, Any]) -> None:
        self.pages = pages
        self.calls: list[tuple[int, int]] = []

    def fetch(self, page: int, page_size: int) -> Any:
        self.calls.append((page, page_size))
        return self.pages.get(page, [])


def _release(tag: str, *, ts: Any = 1700000000, sha: str = _SHA, release_id: int = 1) -> dict:
    return {
        "tag_name": tag,
        "id": release_id,
        "published_at": ts,
        "target_commitish": sha,
        "draft": False,
        "assets": [],
    }


def _filler(count: int, *, start: int = 0) -> list[dict]:
    return [_release(f"filler-{start + i}", ts=1600000000 + start + i) for i in range(count)]


def _matches_v(release: Any) -> bool:
    return isinstance(release, dict) and str(release.get("tag_name", "")).startswith("v")


# --- Core pagination ---------------------------------------------------------


def test_discover_match_on_page_1() -> None:
    b1 = _release("v9.9.9", ts=1700010000)
    provider = _Provider({1: _filler(14) + [b1], 2: []})
    result = discover_build(provider.fetch, _matches_v, page_size=15, max_pages=5)
    assert isinstance(result, BuildFound)
    assert result.build.entry is b1
    assert result.pages_walked in (1, 2)
    assert result.skipped_entries == ()


def test_discover_match_on_page_3() -> None:
    b3 = _release("v3.0.0")
    provider = _Provider({1: _filler(15), 2: _filler(15, start=15), 3: _filler(14, start=30) + [b3], 4: []})
    result = discover_build(provider.fetch, _matches_v, page_size=15, max_pages=5)
    assert isinstance(result, BuildFound)
    assert result.build.entry is b3
    assert result.pages_walked >= 3


def test_discover_no_match_returns_typed_result() -> None:
    provider = _Provider({1: _filler(15), 2: _filler(15, start=15), 3: _filler(10, start=30)})
    result = discover_build(provider.fetch, _matches_v, page_size=15, max_pages=5)
    assert isinstance(result, NoBuildMatched)
    assert not isinstance(result, (BuildFound, PageCapExceeded))
    assert result.pages_walked == 3
    assert provider.calls == [(1, 15), (2, 15), (3, 15)]


def test_discover_page_cap_exceeded() -> None:
    b4 = _release("v4.0.0")
    provider = _Provider({n: _filler(15, start=(n - 1) * 15) for n in range(1, 6)})
    provider.pages[4] = provider.pages[4][:14] + [b4]
    result = discover_build(provider.fetch, _matches_v, page_size=15, max_pages=3)
    assert isinstance(result, PageCapExceeded)
    assert result.pages_walked == 3
    assert result.max_pages == 3
    assert result.partial_matches == ()
    assert [page for page, _ in provider.calls] == [1, 2, 3]


def test_discover_duplicate_release_tags() -> None:
    first = _release("v2.1.0", ts=1700000000)
    shifted = dict(first)
    second = _release("v2.0.0", ts=1700000000)
    provider = _Provider({1: _filler(14) + [first], 2: [shifted, second]})
    result = discover_build(provider.fetch, _matches_v, page_size=15, max_pages=5)
    assert isinstance(result, BuildFound)
    assert result.build.tag == "v2.1.0"
    dupes = [s for s in result.skipped_entries if s.reason_code == "DUPLICATE_TAG"]
    assert len(dupes) == 1
    assert dupes[0].identifier == "v2.1.0"
    assert (dupes[0].page, dupes[0].index) == (2, 0)


def test_discover_skips_malformed_entry_and_continues() -> None:
    b3 = _release("v3.3.3")
    provider = _Provider({1: _filler(15), 2: _filler(4) + [None] + _filler(10, start=4), 3: [b3]})
    result = discover_build(provider.fetch, _matches_v, page_size=15, max_pages=5)
    assert isinstance(result, BuildFound)
    assert result.build.entry is b3
    malformed = [s for s in result.skipped_entries if s.reason_code == "MALFORMED_ENTRY"]
    assert len(malformed) == 1
    assert (malformed[0].page, malformed[0].index) == (2, 4)


def test_discover_tie_breaking_same_timestamp() -> None:
    alpha = _release("v1.0.0-alpha", ts=1700000000)
    beta = _release("v1.0.0-beta", ts=1700000000)
    winners = set()
    for ordering in ([alpha, beta], [beta, alpha]):
        result = discover_build(_Provider({1: ordering}).fetch, _matches_v, page_size=15, max_pages=5)
        assert isinstance(result, BuildFound)
        winners.add(result.build.tag)
    assert winners == {"v1.0.0-alpha"}


# --- Mandatory input validation ----------------------------------------------


def test_reject_bool_page_size_and_cap() -> None:
    provider = _Provider({1: []})
    for bad in (True, False):
        with pytest.raises(InvalidPageSizeError):
            discover_build(provider.fetch, _matches_v, page_size=bad)
        with pytest.raises(InvalidPageCapError):
            discover_build(provider.fetch, _matches_v, max_pages=bad)
        with pytest.raises(InvalidPageNumberError):
            discover_build(provider.fetch, _matches_v, start_page=bad)
    assert provider.calls == []


def test_reject_string_page_numbers() -> None:
    provider = _Provider({1: []})
    for bad in ("1", "3", "", " 2 "):
        with pytest.raises(InvalidPageNumberError):
            discover_build(provider.fetch, _matches_v, start_page=bad)
    string_token = _Provider({1: {"entries": [], "next_page": "2"}})
    with pytest.raises(InvalidPageNumberError):
        discover_build(string_token.fetch, _matches_v, page_size=15, max_pages=5)


def test_reject_zero_and_negative_limits() -> None:
    provider = _Provider({1: []})
    for bad in (0, -1, -15):
        with pytest.raises(InvalidPageSizeError):
            discover_build(provider.fetch, _matches_v, page_size=bad)
    for bad in (0, -1, -10):
        with pytest.raises(InvalidPageCapError):
            discover_build(provider.fetch, _matches_v, max_pages=bad)
    with pytest.raises(InvalidPageNumberError):
        discover_build(provider.fetch, _matches_v, start_page=0)
    assert provider.calls == []


def test_reject_nan_inf_overflow() -> None:
    provider = _Provider({1: []})
    for bad in (float("nan"), float("inf"), float("-inf"), 2**63):
        with pytest.raises(InvalidPageSizeError):
            discover_build(provider.fetch, _matches_v, page_size=bad)
        with pytest.raises(InvalidPageCapError):
            discover_build(provider.fetch, _matches_v, max_pages=bad)
    for bad in (float("nan"), float("inf"), float("-inf"), 1e309, 10**400, True):
        with pytest.raises(InvalidComparisonKeyError):
            validate_comparison_key(bad)
    b_ok = _release("v1.2.3")
    bad_page = [
        _release("vnan", ts=float("nan")),
        _release("vinf", ts=float("inf")),
        _release("vhuge", ts=10**400),
        b_ok,
    ]
    result = discover_build(_Provider({1: bad_page}).fetch, _matches_v, page_size=15, max_pages=5)
    assert isinstance(result, BuildFound)
    assert result.build.entry is b_ok
    invalid = [s for s in result.skipped_entries if s.reason_code == "INVALID_COMPARISON_KEY"]
    assert len(invalid) == 3


class _SelfRef:
    def __init__(self) -> None:
        self.self_ref = self


def test_cyclic_release_object_handled() -> None:
    cyclic_dict: dict[str, Any] = {"tag_name": "vcyclic"}
    cyclic_dict["self"] = cyclic_dict
    b_ok = _release("v1.0.0-ok")
    provider = _Provider({1: _filler(13) + [_SelfRef(), cyclic_dict], 2: [b_ok]})
    result = discover_build(provider.fetch, _matches_v, page_size=15, max_pages=5)
    assert isinstance(result, BuildFound)
    assert result.build.entry is b_ok
    cyclic = [s for s in result.skipped_entries if s.reason_code == "CYCLIC_REFERENCE"]
    assert len(cyclic) == 2
    for entry in (_SelfRef(), cyclic_dict):
        with pytest.raises(CyclicInputError):
            validate_release_entry(entry)


# --- Continuation-indicator rules ---------------------------------------------


def test_explicit_continuation_overrides_short_page() -> None:
    b = _release("v5.0.0")
    provider = _Provider(
        {
            1: {"entries": _filler(3), "has_next": True},
            2: {"entries": [b], "has_next": False},
        }
    )
    result = discover_build(provider.fetch, _matches_v, page_size=15, max_pages=5)
    assert isinstance(result, BuildFound)
    assert result.build.entry is b
    assert result.pages_walked == 2
    assert provider.calls == [(1, 15), (2, 15)]


def test_collect_releases_paginates_and_dedupes() -> None:
    dup = _release("v2.1.0", ts=1700000000)
    provider = _Provider({1: _filler(14) + [dup], 2: [dict(dup), _release("v1.0.0", ts=1690000000)]})
    collected = collect_releases(provider.fetch, page_size=15, max_pages=5)
    tags = [str(r["tag_name"]) for r in collected]
    assert tags[:2] == ["v2.1.0", "v1.0.0"]
    assert tags.count("v2.1.0") == 1


def test_collect_releases_returns_partial_on_cap() -> None:
    provider = _Provider({n: _filler(15, start=(n - 1) * 15) for n in range(1, 4)})
    collected = collect_releases(provider.fetch, page_size=15, max_pages=2)
    assert len(collected) == 30
    assert [page for page, _ in provider.calls] == [1, 2]


def test_newer_draft_sharing_a_published_tag_cannot_hide_the_published_build() -> None:
    """A draft ranks on ``created_at``; tag dedupe must not let it evict the published build."""
    target = "66f71b6" + "0" * 33
    published = {
        "tag_name": "v2026.12.22-66f71b6",
        "id": 99,
        "published_at": "2026-12-22T00:00:00Z",
        "target_commitish": target,
        "draft": False,
        "assets": [
            {"name": "dashboard-2026.12.22-66f71b6.tar.gz", "url": "https://api.example/tar"},
            {"name": "dashboard-2026.12.22-66f71b6.tar.gz.sha256", "url": "https://api.example/sum"},
        ],
    }
    draft = {
        "tag_name": "v2026.12.22-66f71b6",
        "id": 100,
        "published_at": None,
        "created_at": "2026-12-23T00:00:00Z",
        "target_commitish": target,
        "draft": True,
        "assets": [],
    }
    provider = _Provider({1: [draft, published]})

    collected = collect_releases(provider.fetch, page_size=15, max_pages=5)

    assert [release["id"] for release in collected] == [99]
    assert pick_release_assets(collected, target) == {
        "version": "2026.12.22-66f71b6",
        "tarball_url": "https://api.example/tar",
        "checksum_url": "https://api.example/sum",
    }


# --- Reproduce the issue #5292 gap through the real entrypoint -----------------


def _load_entrypoint() -> Any:
    path = REPO / "deploy" / "node-auto-deploy.py"
    spec = importlib.util.spec_from_file_location("node_auto_deploy_entrypoint_5292", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_list_releases_discovers_the_position_16_build() -> None:
    target = "66f71b6" + "0" * 33
    published = {
        "tag_name": "v2026.12.22-66f71b6",
        "id": 99,
        "published_at": "2026-12-22T00:00:00Z",
        "target_commitish": target,
        "draft": False,
        "assets": [
            {"name": "dashboard-2026.12.22-66f71b6.tar.gz", "url": "https://api.example/tar"},
            {"name": "dashboard-2026.12.22-66f71b6.tar.gz.sha256", "url": "https://api.example/sum"},
        ],
    }
    served = {1: _filler(15), 2: [published]}
    seen: list[str] = []

    def fake_get(path: str, token: str) -> Any:
        seen.append(path)
        page = int(path.split("page=")[1].split("&")[0]) if "page=" in path else 1
        return served.get(page, [])

    module = _load_entrypoint()
    module.github_get = fake_get
    releases = module.build_release_list("owner/repo", "tok")
    assert "per_page=15" in seen[0]
    assert len(releases) >= 16
    picked = pick_release_assets(releases, target)
    assert picked is not None
    assert picked["version"] == "2026.12.22-66f71b6"


def test_main_hands_the_page_2_release_to_pick_release_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#5292's defect lived in the entrypoint's ``list_releases``; drive ``main()`` itself."""
    import node_auto_deploy.artifact as artifact

    target = "66f71b6" + "0" * 33
    published = {
        "tag_name": "v2026.12.22-66f71b6",
        "id": 99,
        "published_at": "2026-12-22T00:00:00Z",
        "target_commitish": target,
        "draft": False,
        "assets": [
            {"name": "dashboard-2026.12.22-66f71b6.tar.gz", "url": "https://api.example/tar"},
            {"name": "dashboard-2026.12.22-66f71b6.tar.gz.sha256", "url": "https://api.example/sum"},
        ],
    }
    served = {1: _filler(15), 2: [published]}
    release_paths: list[str] = []

    def fake_get(path: str, token: str) -> Any:
        if "/releases" not in path:
            return {"sha": target}
        release_paths.append(path)
        page = int(path.split("page=")[1].split("&")[0]) if "page=" in path else 1
        return served.get(page, [])

    handed: list[list[dict[str, Any]]] = []
    real_pick = artifact.pick_release_assets

    def spy(releases: list[dict[str, Any]], sha: str) -> dict[str, str] | None:
        handed.append(releases)
        return real_pick(releases, sha)

    module = _load_entrypoint()
    live_dir = tmp_path / "dashboard"
    (live_dir / "backend").mkdir(parents=True)
    monkeypatch.setattr(module, "auto_deploy_disabled", lambda: False)
    monkeypatch.setattr(module, "load_token_from_env_file", lambda _path: "local-staff-token")
    monkeypatch.setattr(module, "default_state_path", lambda: tmp_path / "state.json")
    monkeypatch.setattr(module, "_resolve_role", lambda _backend: "node")
    monkeypatch.setattr(module, "github_get", fake_get)
    monkeypatch.setattr(module, "evaluate_cycle", lambda _config, _deps: ("ready", "msg", target))
    monkeypatch.setattr(module, "fetch_staff_activity", lambda *_args: 0)
    monkeypatch.setattr(artifact, "pick_release_assets", spy)
    monkeypatch.delenv("HUB_URL", raising=False)
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)

    code = module.main(["--deploy-dir", str(live_dir), "--env-file", str(tmp_path / "env"), "--dry-run"])

    assert any("page=2" in path for path in release_paths), release_paths
    assert handed, "main() never called pick_release_assets"
    assert "v2026.12.22-66f71b6" in [r.get("tag_name") for r in handed[0]]
    assert code == 0
    assert "2026.12.22-66f71b6" in capsys.readouterr().out
