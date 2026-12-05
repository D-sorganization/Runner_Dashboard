# Root cleanup 2026-12-05: provenance

Sanitation Engineer pass. These files were moved here with `git mv` (history
kept) from the repo-root `output/` directory, which held committed PR
verification screenshots and no source, config or build input.

| Archived path                                  | Original path                     | Added by                                                                                          | Why archived                                                                                                         |
| ---------------------------------------------- | --------------------------------- | ------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `playwright-screenshots/2651-*.png` (4 files)  | `output/playwright/2651-*.png`    | `4db296a99` (#3132, keep project starters visible in active conversations)                        | Before/after desktop and phone screenshots for PR review. Nothing in the repo references them (checked with `rg`, not counting SPEC.md). |
| `playwright-screenshots/2652-*.png` (4 files)  | `output/playwright/2652-*.png`    | `6138bdc4a` (#3130, synchronize Barb thread selection across surfaces)                            | Same as above.                                                                                                       |

`.gitignore` now lists `output/playwright/` so new local screenshot runs stay
out of the repository root. The fleet rule is to attach UI screenshots to the PR.

Not touched: `vendor/rm-sync-4315/`, because `tests/test_exact_head_model_tokens.py`
and `tests/unit/test_exact_head_parser_alignment_4884.py` still load it.
