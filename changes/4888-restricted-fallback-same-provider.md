---
issue: 4888
summary: "Restricted-repo reviewer fallback now flags a Claude-author default as same-provider and downgrades to the alternate model."
dl_state: "in_review"
next_step: "Independent exact-head review of the fallback routing fix."
owner: "deepseek-flash"
branch: "deepseek/rd4888-restricted-fallback-same-provider"
paths: "`backend/staff/review.py`, `tests/unit/test_review_restricted_fallback_4888.py`"
---

`select_reviewer_provider` previously short-circuited to
`ReviewSelection(provider="claude", model=None, same_provider=False)` whenever the
candidate list was empty after fail-closed antigravity filtering. On a Gemini-restricted
repo that is exactly the case where only antigravity was healthy, so a Claude-authored PR
received a Claude review that reported as independent and omitted
`[review:same-provider]` from the dispatch prompt.

The fallback now assigns `providers = ["claude"]` and falls through to the existing
family comparison, so a Claude author is marked `same_provider=True` with the
`haiku` alternate model, while codex/unknown authors keep the prior independent
selection. Repo filtering is unchanged: the failover chain is already filtered by
`resolve_failover_chain`, so antigravity cannot be reintroduced.
