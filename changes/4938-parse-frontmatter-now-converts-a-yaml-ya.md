---
issue: 4938
summary: "_parse_frontmatter now converts a yaml.YAMLError into SkillValidationError, so one SKILL.md with malformed front matter is recorded as a per-file error instead of aborting indexing of every sibling skill."
dl_state: "in_review"
next_step: "Independent non-Qwen exact-head review, then arm via automerge_guard."
branch: "qwen-og-rd-4938/skill-pointer-yaml"
paths: "`backend/staff/skills/pointer.py`, `tests/unit/test_staff_skill_pointer.py`, `tests/unit/test_staff_skills_registry_index.py`"
---
