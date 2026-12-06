"""Slice 4 (#4266 C-06, C-16): top-level RM skills and malformed SKILL.md isolation."""

from __future__ import annotations

from pathlib import Path

import pytest
from staff.skills.registry import clear_skills_cache, get_skill, list_skills, skill_validation_errors

pytestmark = pytest.mark.unit


@pytest.fixture
def skills_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    clear_skills_cache()
    root = tmp_path / "skills"
    monkeypatch.setenv("STAFF_SKILLS_DIR", str(root))
    yield root
    clear_skills_cache()


def test_indexes_top_level_skill_package(skills_env: Path) -> None:
    pkg = skills_env / "backlog-push"
    pkg.mkdir(parents=True)
    (pkg / "SKILL.md").write_text(
        """---
name: backlog-push
version: 1.0.0
description: push
roles:
  - backlog-push
repos:
  - "*"
task_types:
  - staff-dispatch
---
Push backlog.
""",
        encoding="utf-8",
    )
    names = {s.name for s in list_skills()}
    assert "backlog-push" in names
    detail = get_skill("backlog-push")
    assert detail is not None and "Push backlog" in detail.body


def test_malformed_skill_skipped_without_poisoning_cache(skills_env: Path, caplog: pytest.LogCaptureFixture) -> None:
    good = skills_env / "fleet" / "good-skill"
    good.mkdir(parents=True)
    (good / "SKILL.md").write_text(
        """---
name: good-skill
version: 1.0.0
description: ok
roles:
  - ad-hoc
repos:
  - "*"
task_types:
  - staff-dispatch
---
Good body.
""",
        encoding="utf-8",
    )
    bad = skills_env / "fleet" / "broken"
    bad.mkdir(parents=True)
    (bad / "SKILL.md").write_text("not yaml frontmatter\n", encoding="utf-8")
    assert get_skill("good-skill") is not None
    assert {s.name for s in list_skills()} == {"good-skill"}
    errors = skill_validation_errors()
    assert errors
    assert any("broken" in key for key in errors)


_GOOD_SKILL_MD = """---
name: good-skill
version: 1.0.0
description: ok
roles:
  - ad-hoc
repos:
  - "*"
task_types:
  - staff-dispatch
---
Good body.
"""

# Delimiters are present and closed, but the YAML inside them is not (unclosed flow sequence).
_INVALID_YAML_SKILL_MD = """---
name: broken-yaml
version: 1.0.0
description: ok
roles:
  - ad-hoc
repos:
  - "*"
task_types: [staff-dispatch
---
Broken body.
"""


@pytest.mark.parametrize("exc_type", [RuntimeError, OSError])
def test_unresolvable_skill_path_isolated_from_siblings(
    skills_env: Path, monkeypatch: pytest.MonkeyPatch, exc_type: type[Exception]
) -> None:
    """A SKILL.md whose path cannot be resolved (symlink loop) must not abort indexing (C-16)."""
    good = skills_env / "fleet" / "good-skill"
    good.mkdir(parents=True)
    (good / "SKILL.md").write_text(_GOOD_SKILL_MD, encoding="utf-8")
    looping = skills_env / "fleet" / "looping"
    looping.mkdir(parents=True)
    (looping / "SKILL.md").write_text(_GOOD_SKILL_MD.replace("good-skill", "looping"), encoding="utf-8")

    real_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if self.parent.name == "looping":
            raise exc_type(f"Symlink loop from {self}")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)

    assert {s.name for s in list_skills()} == {"good-skill"}
    errors = skill_validation_errors()
    assert [key for key in errors if "looping" in key], errors


def test_invalid_yaml_frontmatter_isolated_from_siblings(skills_env: Path) -> None:
    """#4938: a closed-but-malformed YAML block fails that file, not the whole index.

    Distinct from the missing-delimiter case above: this text does start with ``---``, so
    it reaches ``yaml.safe_load`` and used to raise a raw ``yaml.YAMLError`` out of
    ``staff.skills.pointer._parse_frontmatter``, which the registry's
    ``except (OSError, SkillValidationError)`` does not catch.
    """
    good = skills_env / "fleet" / "good-skill"
    good.mkdir(parents=True)
    (good / "SKILL.md").write_text(_GOOD_SKILL_MD, encoding="utf-8")
    broken = skills_env / "fleet" / "broken-yaml"
    broken.mkdir(parents=True)
    (broken / "SKILL.md").write_text(_INVALID_YAML_SKILL_MD, encoding="utf-8")

    assert {s.name for s in list_skills()} == {"good-skill"}
    errors = skill_validation_errors()
    assert [key for key in errors if "broken-yaml" in key], errors
