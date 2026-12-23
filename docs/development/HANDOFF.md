# Current handoff — PR #5293 capacity-evidence fix round (#5272)

- **Repository / worktree:** Runner_Dashboard, `D:\fleet-worktrees\muse-cli-controltower-20261223-093929-0396`.
- **Branch / commit / PR:** `e2e-5272-low-lane`, commit SELF, PR https://github.com/D-sorganization/Runner_Dashboard/pull/5293 (open). Not armed by this lane.
- **Governing issue:** #5272 (Refs, not Closes — remaining clauses stay open). Spec: SPEC.md; change record `changes/5272-require-capacity-evidence-before-wait-re.md`.
- **Completed:** Evidence-free runner records (`{}`, unknown keys, non-string status) no longer count as capacity evidence in `build_wait_reason_classification`; regression assertions added to `test_build_wait_reason_classification_requires_capacity_evidence`.
- **Validation:** Targeted test failed before the fix (RED) and passes after; related bridge/diagnostic suites, ruff, and mypy run on touched files. Model: muse/muse-ember-1.1
- **Next step:** Fresh exact-head independent review (not by the commit author identity); do not merge main in unless DIRTY/BEHIND-blocked.

# Prior handoff — PR #5255 conflict sync with main (#5238)

- **Repository / worktree:** Runner_Dashboard, `D:\fleet-worktrees\muse-cli-controltower-20261222-185835-6fc1`.
- **Branch / commit / PR:** `codex/5238-rams-stat`, commit SELF, PR https://github.com/D-sorganization/Runner_Dashboard/pull/5255 (open, was DIRTY). Not armed by this lane.
- **Governing issue:** #5238 (Refs #5232). Spec: changes/5238-rams-stat.md.
- **Completed:** Merged `origin/main` to resolve the dirty state. Only conflict was `frontend/src/pages/Fleet/Mobile.tsx`: kept main's #5246 telemetry strip and added this PR's `MobileSignals` inside it, so paused/attention/stale signals render alongside the strip.
- **Validation:** `vitest Mobile.test.tsx` 13 passed; Fleet+primitives+rams suites 190 passed; `npm run typecheck` passed. Model: muse/muse-ember-1.1
- **Next step:** Fresh exact-head independent review at the new head; do not merge main again unless DIRTY/BEHIND-blocked.

# Prior handoff — quoted PASS and foreign-pin dequeue hold (#4904)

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
