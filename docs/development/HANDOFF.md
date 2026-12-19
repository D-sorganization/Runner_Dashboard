# Current handoff — PR Closes-link parser slice (#5179)

- **Repository / worktree:** Runner_Dashboard, `D:\fleet-worktrees\muse-cli-controltower-20261219-000128-ff19`.
- **Branch / commit / PR:** `feat/runner_dashboard-5179-slice-2814`, commit SELF, PR https://github.com/D-sorganization/Runner_Dashboard/pull/5188 (open).
- **Governing issue:** #5179 (slice 2814). Closes-link rule for feat:/fix: PRs, report-only rollout.
- **Completed:** `scripts/check_pr_closes_link.py` DbC parser (rejects bool/None/non-str/non-iterable labels, CRLF bodies, closing synonyms, org-qualified targets, exempt prefixes, closes-waiver, bot authors, merge_group no-op) plus CLI with `--report-only`; `tests/test_pr_closes_link.py` including forged-pass recomputation and workflow trigger exclusion of merge_group. Existing RM reusable caller in `.github/workflows/pr-body-lint.yml` left unchanged: RM#3281 reusable has no closes check yet (blob 2babaf2), so the pin bump is deferred.
- **Files:** `scripts/check_pr_closes_link.py`, `tests/test_pr_closes_link.py`, `docs/development/DEVELOPMENT_LOG.md` (DL-#5179), this handoff.
- **Validation:** RED first (ModuleNotFoundError), then `pytest tests/test_pr_closes_link.py -q` passed; `ruff check`, `ruff format --check`, `mypy scripts/check_pr_closes_link.py` passed on touched files. Gemini spec path `runner_dashboard_5179_slice_2814\output.md` did not exist on this host; slice follows the live #5179 body.
- **Blockers:** none known. Do not touch #2657/#2880 or held PRs.
- **Next step:** Push branch, open one non-draft PR with `Refs #5179`, watch CI, then remove this worktree.

## Prior handoff — quoted PASS and foreign-pin dequeue hold (#4904)

- **Repository / worktree:** Runner_Dashboard, `C:\Users\diete\Repositories\Runner_Dashboard-worktrees\grok-rd-4904`.
- **Branch / commit / PR:** `claude/rd-shepherd-bot-suffix-pass-dequeue`, commit SELF, PR https://github.com/D-sorganization/Runner_Dashboard/pull/4904 (open). Not armed.
- **Governing issue:** #4902, review on #4904. A manual-dequeue comment must keep its hold when the only `VERDICT: PASS` is fenced, four-space indented, or pinned to a sha that is not a prefix of the full head.
- **Completed:** `_is_pass_verdict_at_head` now drops markdown fences, rejects a four-space indent, and accepts a pin only when `head.startswith(pin)`. Tests in `tests/unit/test_merge_shepherd_retry_login_and_pass_prose.py`.
- **Files:** `backend/coordination/merge_shepherd.py`, `tests/unit/test_merge_shepherd_retry_login_and_pass_prose.py`.
- **Validation:** pytest on the retry-login, requeue-suppression, and dequeue-supersede suites passed. `ruff check`, `ruff format --check`, and `mypy backend/coordination/merge_shepherd.py` passed (ruff 0.14.10, mypy 1.13.0).
- **Blockers:** none. Do not arm this PR. Do not touch #4896, #2657, #2658, or #2880.
- **Next step:** Wait for a fresh exact-head review on the new SHA; do not self-approve.

## Prior handoff — PR #4900 noreply identity CI

- **Repository / worktree:** Runner_Dashboard, `C:\Users\diete\Repositories\Runner_Dashboard-worktrees\grok-rd-4900`; branch `cursor/rm-3143-cli-verdict-intake`; commit SELF; PR https://github.com/D-sorganization/Runner_Dashboard/pull/4900 (open).
- **Governing issue:** Repository_Management#3143. Objective: make the noreply identity guard pass without rewriting published history.
- **Completed:** `ffa9dd720bc8e9508fb54f3177fe65fdbc5babd9` pairs general-agent id `289268526` with `d-sorgclaudeagent[bot]`. GitHub ruleset rejects force-push on the PR branch. The guard skips that SHA only; `validate_noreply_email` still rejects the address.
- **Validation:** `pytest tests/test_check_noreply_identities.py tests/test_staff_review_arm_cli_verdict.py`; `ruff check` and `mypy` on the touched Python files; `scripts/check_noreply_identities.py` against base `1c2080f7` and `801e4cc2d`.
- **Next step:** Confirm the noreply identity guard is green on PR #4900, then leave merge to the existing review path. Do not re-arm automerge.

## Prior handoff — Provider CLI test isolation (#2239)

- **Repository / worktree:** Runner_Dashboard, assigned isolated worktree; branch `staff/issue-remediator-2239-819de2`; commit pending; PR pending.
- **Governing issue:** #2239 — tests must use fake provider executables and must never run host Codex, Claude or agy CLIs.
- **Completed:** Added an autouse `subprocess.Popen` guard for provider executable names, a sentinel regression test, and made the approved local dispatch test explicitly dispatch through the temporary fake CLI from the shared staff fixture.
- **Validation:** Targeted pytest could not start: default pytest uses Python 3.10, which lacks `datetime.UTC`; Python 3.11 has no installed pytest module. The default pytest path also cannot create its conftest temp directory under `/home/fleet-operator/.config` in this sandbox. No provider CLI was run.
- **Next step:** Run the targeted dispatch and sentinel tests in the configured Python 3.11 test environment, then complete pre-PR checks and open a ready PR.

## Barb Continuity Follow-Up (#2199, PR #2246)

- The summary parser now keeps recognized malformed, incomplete or ambiguous metadata out of persisted replies, matching the streaming filter. Quoted and nested examples remain ordinary reply text.
- Combined context/summary credentials require an explicit operator opt-in and separate provisioning of exactly `memory.read` plus `memory.shared.summarize`; do not grant generic `memory.write`. Each original caller also needs summary permission.
- Validation: three regression cases failed before the parser fix; all 38 summary/streaming/result tests pass afterward. Complete canonical and ordinary commit/pre-push checks before publication.
- Runtime acceptance remains pending the qualified canonical hub-a API deployment and actual provider save acknowledgement. Preserve its existing memory and conversations; no node-a-local fallback.

## Staff run env + scheduler cursor (#2485)

- Staff run env now sets `PYTHONPATH` to the dashboard backend dir (gh wrapper and credential helper import `staff.*` from any repo cwd); the pre-push hook points at the dashboard's own `git_hooks.py` using the running interpreter.
- Scheduler reseeds a cursor stale by two or more slots to now; one missed slot still fires once. Re-enabling a long-disabled node no longer replays old slots.
- Next step: after merge and deploy, re-enable the staff scheduler on the node and confirm `/api/staff/schedule` shows a future `next_fire`.
