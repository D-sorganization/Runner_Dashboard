"""Issue #5180: ICR-Operations was renamed to Work_ICR_Operations.

Regression coverage: no packaged config may name the old repository, the
project-steward repo configuration must rewrite a stale local entry to the
new name, and the GitHub App token-minting path must build its
``repositories`` payload with the new name (the old name made GitHub reject
the mint with HTTP 422).
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import github_app_auth
import pytest
from github_app_auth import canonical_repo_name, mint_installation_access_token
from projects import service

OLD_REPO = "ICR-Operations"
NEW_REPO = "Work_ICR_Operations"
_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_canonical_repo_name_rewrites_renamed_repo() -> None:
    assert canonical_repo_name(OLD_REPO) == NEW_REPO
    assert canonical_repo_name(f"D-sorganization/{OLD_REPO}") == f"D-sorganization/{NEW_REPO}"
    assert canonical_repo_name(NEW_REPO) == NEW_REPO
    assert canonical_repo_name("Tools") == "Tools"
    with pytest.raises(ValueError, match="repository name"):
        canonical_repo_name("  ")


def test_packaged_config_names_only_the_new_repo() -> None:
    for rel in ("config/projects.json", "config/fleet_merge_policy.json"):
        text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        assert OLD_REPO not in text, f"{rel} still names the renamed repository"
    projects = json.loads((_REPO_ROOT / "config" / "projects.json").read_text(encoding="utf-8"))
    assert NEW_REPO in projects["repos"]


def test_configured_repos_rewrites_stale_local_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "projects.json"
    config.write_text(json.dumps({"repos": [OLD_REPO, "Tools", NEW_REPO]}), encoding="utf-8")
    monkeypatch.setattr(service, "_CONFIG_PATH", config)
    assert service.configured_repos() == [NEW_REPO, "Tools"]


def test_mint_payload_uses_new_repo_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_APP_ID", "1")
    monkeypatch.setenv("GITHUB_APP_INSTALLATION_ID", "2")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "fake-key")  # pragma: allowlist secret

    class _Resp:
        status_code = 201

        @staticmethod
        def json() -> dict[str, str]:
            return {"token": "ghs_" + "x" * 40, "expires_at": "2030-01-01T00:00:00Z"}

    with (
        patch.object(github_app_auth, "github_app_private_key_configured", return_value=True),
        patch.object(github_app_auth, "build_app_jwt", return_value="jwt"),
        patch("httpx.Client") as client_cls,
    ):
        client = client_cls.return_value.__enter__.return_value
        client.post.return_value = _Resp()
        mint_installation_access_token(repositories=[OLD_REPO])
    payload = client.post.call_args.kwargs["json"]
    assert payload == {"repositories": [NEW_REPO]}
