---
issue: 5386
summary: "Base-commit # noqa / # type: ignore suppression freeze: scripts/suppression_freeze.py compares PR head vs merge-base per file/directive following git renames (-M), fails on count increase or blanket widening, report-only by default with per-rule toggles; TDD tests incl. real-git rename fixture."
---
