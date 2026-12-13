"""RM-8 context diet for Runner_Dashboard (#1870).

AGENTS.md is the single source of agent guidance; CLAUDE.md is a stub
that imports it with Claude Code's `@AGENTS.md` syntax. Long-form repository
guidance lives in `docs/agents/repository-guide.md`.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENTS_MD = REPO_ROOT / "AGENTS.md"
CLAUDE_MD = REPO_ROOT / "CLAUDE.md"
REPO_GUIDE = REPO_ROOT / "docs" / "agents" / "repository-guide.md"

TOKEN_BUDGET = 6000
BYTES_PER_TOKEN = 4

CLAUDE_IMPORT_LINE = "@AGENTS.md"
CLAUDE_STUB = (
    "# CLAUDE.md\n"
    "@AGENTS.md\n"
    "<!-- Claude Code reads CLAUDE.md; the line above imports AGENTS.md, "
    "the single source of agent guidance. Edit AGENTS.md (or its fleet-rules sources), "
    "not this file. -->\n"
)


def _heading_to_slug(heading: str) -> str:
    """GitHub-flavoured markdown heading slugifier."""
    text = heading.strip().lower()
    # Replace em-dashes and en-dashes with hyphens
    text = text.replace("—", "-").replace("–", "-")
    # Remove punctuation characters (except hyphens and spaces)
    text = re.sub(r"[^\w\s-]", "", text)
    # Replace whitespace sequences with hyphens
    text = re.sub(r"\s+", "-", text)
    return text


def test_agent_surfaces_under_token_budget() -> None:
    """AGENTS.md + CLAUDE.md must be under 6k tokens (bytes / 4)."""
    total_bytes = len(AGENTS_MD.read_bytes()) + len(CLAUDE_MD.read_bytes())
    token_count = total_bytes / BYTES_PER_TOKEN
    assert token_count < TOKEN_BUDGET, f"Token count {token_count:.1f} exceeds budget of {TOKEN_BUDGET} tokens"


AGENTS_MD_TOKEN_BUDGET = 4000


def test_agents_md_under_4000_tokens() -> None:
    """RM#3125 Lever 4 (#4830): AGENTS.md alone must fit the 4k-token budget."""
    text = AGENTS_MD.read_text(encoding="utf-8")
    token_count = (len(text) + 3) // 4
    assert token_count <= AGENTS_MD_TOKEN_BUDGET, (
        f"AGENTS.md is ~{token_count} tokens, over the {AGENTS_MD_TOKEN_BUDGET}-token budget (#4830)"
    )


def test_claude_md_is_exact_stub() -> None:
    """CLAUDE.md must be the exact import stub without fleet sections or notes."""
    content = CLAUDE_MD.read_text(encoding="utf-8")
    assert CLAUDE_IMPORT_LINE in [line.strip() for line in content.splitlines()]
    assert "<!-- BEGIN FLEET-MANAGED" not in content

    non_empty = [line.strip() for line in content.splitlines() if line.strip()]
    assert non_empty[0] == "# CLAUDE.md"
    assert non_empty[1] == CLAUDE_IMPORT_LINE
    assert non_empty[2].startswith("<!-- Claude Code reads CLAUDE.md")
    assert len(non_empty) == 3


def test_agents_md_opens_with_repo_quick_reference() -> None:
    """AGENTS.md must lead with the short repo quick reference."""
    text = AGENTS_MD.read_text(encoding="utf-8")
    first_section = text.split("\n## ", 2)[1]
    assert first_section.startswith("Quick Reference")

    required_snippets = [
        "start-dashboard.sh",
        "stop-dashboard.sh",
        "pytest tests/ -q",
        "ruff check backend/",
        "mypy backend/",
        "npm",
        "spec-exempt",
        "--head",
    ]
    for snippet in required_snippets:
        assert snippet in first_section, f"Missing {snippet!r} in Quick Reference"

    # Ensure Quick Reference precedes any fleet-managed block
    assert text.index("Quick Reference") < text.index("BEGIN FLEET-MANAGED")


def test_repository_guide_exists_and_contains_relocated_sections() -> None:
    """docs/agents/repository-guide.md holds all long-form guidance."""
    assert REPO_GUIDE.is_file(), "docs/agents/repository-guide.md not found"
    guide_text = REPO_GUIDE.read_text(encoding="utf-8")

    expected_sections = [
        "Sibling repos & boundaries",
        "Multi-Agent Coordination",
        "Issue Taxonomy and Dispatch",
        "Project Overview",
        "Architecture",
        "Dev Commands",
        "CI/CD",
        "Coding Conventions",
        "Engineering principles (mandatory)",
        "Safety & Security",
        "Detailed Python Coding Standards",
        "Detailed Web Development Standards",
        "C++ Coding Standards",
        "Closing issues",
    ]
    for section in expected_sections:
        assert section in guide_text, f"Missing {section!r} in repository guide"


def test_all_links_in_agents_md_resolve() -> None:
    """Every internal link in AGENTS.md must resolve to a valid file and anchor."""
    text = AGENTS_MD.read_text(encoding="utf-8")
    # Match markdown links: [label](target)
    links = re.findall(r"\[([^\]]+)\]\(([^)]+)\)", text)

    # Collect headings from repository guide for anchor validation
    guide_lines = REPO_GUIDE.read_text(encoding="utf-8").splitlines()
    guide_slugs = {_heading_to_slug(line.lstrip("#").strip()) for line in guide_lines if line.startswith("#")}

    for label, target in links:
        if target.startswith("http://") or target.startswith("https://"):
            continue  # external link

        file_part, _, anchor_part = target.partition("#")
        target_path = (REPO_ROOT / file_part).resolve()
        assert target_path.exists(), f"Link [{label}]({target}) in AGENTS.md points to missing file: {file_part}"

        if anchor_part and target_path == REPO_GUIDE.resolve():
            # Check anchor slug
            assert anchor_part in guide_slugs, (
                f"Anchor #{anchor_part} from link [{label}]({target}) not found in {REPO_GUIDE.name}"
            )


def test_claude_import_loads_agents_md() -> None:
    """Simulates Claude Code session loading AGENTS.md through @AGENTS.md import."""
    claude_text = CLAUDE_MD.read_text(encoding="utf-8")
    lines = [line.strip() for line in claude_text.splitlines()]

    import_lines = [line for line in lines if line.startswith("@")]
    assert import_lines == ["@AGENTS.md"]

    imported_file = REPO_ROOT / import_lines[0].lstrip("@")
    assert imported_file.is_file()
    imported_text = imported_file.read_text(encoding="utf-8")
    assert "Runner_Dashboard" in imported_text
    assert "Quick Reference" in imported_text
    assert "BEGIN FLEET-MANAGED: reasoning-engagement" in imported_text


def test_agents_md_aligned_with_fleet_standards_v1_2_0() -> None:
    """AGENTS.md fleet-managed blocks and quick reference must align with fleet-standards v1.2.0 (#3556)."""
    text = AGENTS_MD.read_text(encoding="utf-8")

    # 1. Agent identity: Fleet App bot identity only (retires personal-token approval)
    assert "Fleet App bot identity only; use the Windows `gh` wrapper." in text
    assert "`gho_`) are not agent identities." in text
    assert "never impersonate the owner." in text
    assert "The owner's personal token is an approved identity." not in text

    # 2. PR queue consolidation: disabled by owner
    assert "Disabled by owner (Dieter, 2026-10-26); never consolidate PRs." in text
    assert "consolidate eligible PRs into one branch and PR" not in text

    # 3. Merge queue & automerge_guard: no --strategy squash flag
    assert "--strategy squash" not in text
    assert "python scripts/automerge_guard.py D-sorganization/Runner_Dashboard <pr> --arm\n" in text
    assert "python scripts/automerge_guard.py <owner>/<repo> <pr> --arm`; never pass a merge-method flag" in text

    # 4. PR lifecycle & lane PRs updates
    assert "Open one non-draft PR targeting `main`; never stack PRs." in text
    assert "Include `Closes #<issue>` on its own line." in text
    assert "Cap: three ready PRs per agent/repo." in text

    # 5. No fleet-managed block may be emptied to a bare heading (PR 5155 review)
    blocks = re.findall(
        r"<!-- BEGIN FLEET-MANAGED: ([^\s]+) -->(.*?)<!-- END FLEET-MANAGED: \1 -->",
        text,
        re.DOTALL,
    )
    assert blocks, "Expected fleet-managed blocks in AGENTS.md"
    for tag, body in blocks:
        non_heading = [line.strip() for line in body.splitlines() if line.strip() and not line.strip().startswith("#")]
        assert non_heading, f"Fleet-managed block {tag!r} in AGENTS.md has an empty body"

    assert "`docs/development/DEVELOPMENT_LOG.md` is a state table:" in text
    assert "`tier:strong` is reserved for frontier agents" in text
    assert "Stay surgical: every changed line traces to the request." in text
