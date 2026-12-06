# Obsidian RO-1: authority/provenance contract (#3506)

Parent epic: #3505 (conditional read-only Obsidian projection). This is slice 1
of 3: a characterization of **existing** authority/provenance/concurrency
behavior, with tests pinning each row (`tests/unit/test_memory_authority_provenance_contract.py`
plus the existing module tests it cross-references). No synchronization,
export, or production-state change happens in this slice — see
[fleet-deferred-validation.md](https://github.com/D-sorganization/Repository_Management/blob/main/docs/fleet-deferred-validation.md)
for the standard this follows on anything that would need a later, separately
authorized observation path (live deployed-topology/runtime evidence is
explicitly **unverified** by this document; it characterizes source code only).

## Matrix: canonical source, owner, scope, provenance

| Surface                                                                 | Canonical source                                                                                                                                                                                       | Owner module                                                      | Auth/scope                                                                                                                                                                                                                                                                  | Version/provenance                                                                                                      | CAS / tombstone?                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Manual + Playbooks (#3486-#3490)                                        | Directory of YAML files (`STAFF_PLAYBOOKS_DIR` override, else a sibling `Repository_Management/staff/playbooks` checkout)                                                                              | `backend/staff/playbooks/store.py`, `assignments.py`              | `require_fleet_peer` (read), role-eligibility check against `role_refs` (assign)                                                                                                                                                                                            | `schema_version`/`version` fields in YAML; render ETag is a content hash of the resolved playbook, not of the directory | No CAS, no DB at all — see [below](#correction-manual-playbooks-cache-has-no-database). Assignments are in-memory (`assignments.py`), not persisted.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| Role permissions                                                        | Directory of YAML files (mirrors playbooks resolution)                                                                                                                                                 | `backend/staff/roles.py` (`load_roles()`)                         | N/A at load time; consumers call `identity.require_scope()`/`principal_has_scope()` with domain-specific scope strings (e.g. `memory.write`, `memory.review`, `fleet.read`/`maintain`/`control`) — **no generic `staff.read`/`staff.write` pair exists; do not assume one** | Implicit in file content; no explicit version field inventoried here                                                    | No CAS; reload is cache-invalidated by `clear_roles_cache()`, same shape as playbooks                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| Memory entries: session_digest / decision / task / transcript (generic) | SQLite `memory_entries` table                                                                                                                                                                          | `backend/memory/store.py` (`AssistantMemoryStore.append`)         | `memory.write` scope via `backend/identity.py`                                                                                                                                                                                                                              | `created_at`, `supersedes_id`/`superseded_by` chain                                                                     | **Real CAS on supersession** — `append()` opens `BEGIN IMMEDIATE`, then `UPDATE ... WHERE id = ? AND superseded_by IS NULL`; `rowcount == 0` raises `stale_supersession_conflict` and the `ROLLBACK` discards the loser's insert, so a target has exactly one current successor. `backend/memory/service.py` maps it to HTTP 409 ("already superseded"). See `test_append_enforces_cas_on_concurrent_supersession`. _Corrected 2026-11-29: this row originally read "no real CAS / not atomic with the insert", which was true when written but #3546 closed the race and renamed the cited test; the stale wording is what `test_ro1_doc_only_cites_contract_tests_that_still_exist` now guards._  |
| Memory entries: session_digest idempotent append                        | SQLite `memory_entries` + `memory_idempotency`                                                                                                                                                         | `AssistantMemoryStore.append_idempotent`                          | `memory.write`                                                                                                                                                                                                                                                              | `idempotency_key` + `fingerprint` digest                                                                                | Real CAS: `BEGIN IMMEDIATE` transaction, same-key-same-fingerprint replays, same-key-different-fingerprint raises `idempotency_key_reused`. See `test_idempotent_append_is_a_real_digest_cas`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| Memory entries: lesson review lifecycle                                 | SQLite `memory_entries` + `run_stores` run-binding                                                                                                                                                     | `backend/staff/lesson_provenance.py`, `backend/memory/service.py` | `memory.write` to propose, `memory.review` (librarian) to accept/quarantine; `authenticated_lesson_run()` binds acceptance to the exact active run                                                                                                                          | `review_status` (`proposed`→`accepted`/`quarantined`/`retired`/`promoted`), `reviewed_by`, `accepted_at`                | Real CAS via `update_review()`'s `expected_review_status` match — already characterized by `tests/unit/test_memory_lessons.py::test_review_rejects_a_stale_racing_status_transition`; **not re-tested here** (`test_update_review_is_a_real_cas_unlike_append` still carries its pre-#3546 name; it now exercises the same contract on both paths through different mechanisms, so read it as a comparison, not as evidence that `append()` lacks a CAS). Lessons cannot be superseded through the generic `supersedes_id` path at all — already characterized by `tests/unit/test_memory_lessons.py` (the `"lessons cannot be superseded through generic append"` assertion); not duplicated here. |
| Holds / directives (#2657, #2658, #2880)                                | Out of scope for this slice — not characterized here. Preserved unchanged per standing fleet rule; any future slice touching them needs an explicit owner decision, not an inference from this matrix. | n/a                                                               | n/a                                                                                                                                                                                                                                                                         | n/a                                                                                                                     | n/a                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| Turnovers / shift logs                                                  | Out of scope for this slice — no single canonical module was characterized with contract tests here; flagged as an open gap for slice 2/3 scoping, not assumed absent.                                 | n/a                                                               | n/a                                                                                                                                                                                                                                                                         | n/a                                                                                                                     | n/a                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |

### Correction: manual/playbooks cache has no database

#3505's tracking language calls the playbooks/manual store a "DB-cache."
Reading `backend/staff/playbooks/store.py` and confirming with
`test_playbooks_store_has_no_database_only_an_mtime_cache`: there is **no
database** — it is a pure in-process cache keyed by `(directory, per-file
mtime)`, rebuilt by re-reading YAML straight off disk whenever any watched
file's mtime changes (even with unchanged content). Any later slice that
assumes a persisted/rebuildable DB table for playbooks should re-verify that
assumption rather than relying on #3505's wording.

### Read authority: API scope, lease epoch and authority epoch are three different gates

RO-1 has to state this explicitly, because a read-only projection is only honest if it never
mistakes one kind of "allowed" for another. All three boundaries are characterized from source
(`backend/identity.py`, `backend/routers/memory_v1.py`, `backend/staff/barb_lease_fence.py`,
`backend/staff/barb_fence.py`), not inferred from deployment.

- **API scope is the read gate.** `GET /api/v1/memory` and `GET /api/v1/memory/context-pack`
  both depend on `require_scope("memory.read")`, and `require_scope`'s checker raises 403 with
  `required_scope` in the detail when the principal lacks it. A role's
  `permissions.code_read_only` flag, a client launched with read-only argv, or `curl` run
  directly on the hub host all restrict what _that local process_ may touch — none of them is a
  scope. `principal_has_scope()` reads `Principal.scopes` only, so `code_read_only` sitting in a
  principal's scope list grants nothing. The 403 boundary is already covered by
  `test_session_digest_requires_dedicated_summarize_scope` and
  `test_summarize_scope_does_not_authorize_general_memory_writes` in `tests/api/test_memory_api.py`;
  not re-tested here.
- **Lease epoch** (`x-barb-lease-epoch`, paired with `x-barb-scope`) is a per-request claim that
  the caller holds a Barb lease for one scope _right now_. `claim_for_write` +
  `barb_write_fence` refuse a stale claim with `stale_barb_lease`, and a half-filled claim is 422
  (`barb_claim_incomplete`) rather than an implicit pass. Covered by
  `tests/api/test_barb_lease_epoch_fence.py`.
- **Authority epoch** (`BARB_AUTHORITY_EPOCH`) is node-level Barb authority, fenced by a
  monotonic persisted high-water mark that is _never learned from a request_, so a misconfigured
  sender cannot fence the real authority (`check_fence`/`advance_fence` →
  `stale_authority_epoch`, 409). Covered by `tests/unit/test_barb_epoch_fence.py`.
- The two epochs live in separate modules and neither re-exports the other's primitive, so a
  lease renewal cannot promote a node's authority and an authority bump cannot keep a dead lease
  writable. Pinned by `test_ro1_doc_states_the_read_authority_boundaries`.

### Inventory: export/redaction/audit helpers (scoped down)

Per this slice's own dependency note ("exit... slice 2 depends on this
issue's accepted schema/evidence gate"), a full inventory of every
export/redaction/audit helper with per-helper test-coverage mapping is
deferred to slice 2 (#3507), where it is actually needed to design the bounded
exporter. What is confirmed to exist and should be reused rather than
duplicated: `backend/memory/redact.py` (`contains_secret`, `redact_memory_text`,
applied inline at append time in `memory/service.py`), `backend/staff/redaction.py`
(`redact_sensitive_content`, `redact_value`), and `backend/staff/audit.py`
(`export_audit_csv`/`export_audit_ndjson`). **Gap, stated explicitly per the
issue's "identify unknowns" requirement:** no single allowlisted export
schema module exists yet across these — slice 2 is where that schema gets
designed, not retrofitted here.

## Go/no-go checklist for slice 2 (#3507)

- [x] Generic append/supersedes_id semantics characterized: supersession is a real
      CAS, evidenced by the concurrent-supersession race in
      `test_append_enforces_cas_on_concurrent_supersession` (8 concurrent writers, exactly
      1 winner, 7 conflicts, losing rows rolled back); no tombstone — a superseded row
      stays readable.
- [x] Digest-idempotency CAS (`append_idempotent`) characterized. Both it and generic
      `append()` are CAS, but by different mechanisms (`BEGIN IMMEDIATE` + key table with
      fingerprint replay, versus rowcount on a guarded update), so neither guarantee
      transfers to the other.
- [x] Read authority separated into three gates — API scope, Barb lease epoch and Barb
      authority epoch — with `code_read_only` shown not to be a scope. See
      [Read authority](#read-authority-api-scope-lease-epoch-and-authority-epoch-are-three-different-gates).
- [x] Lesson review CAS and the lesson-supersession boundary confirmed
      already covered by existing tests (cross-referenced, not duplicated).
- [x] Manual/playbooks store confirmed directory/YAML-sourced with an
      in-memory mtime cache — the "DB-cache" assumption in #3505 is corrected.
- [x] Role/permission scope-string taxonomy confirmed domain-specific
      (`memory.*`, `fleet.*`); no generic `staff.read`/`staff.write` pair exists.
- [ ] **No-go as written for holds/directives and turnovers**: out of scope
      here, not characterized — slice 2 must not assume contract coverage for
      these surfaces from this document.
- [ ] **No-go on a finished export schema**: helpers to reuse are identified,
      but the "minimal allowlisted export schema" itself is explicitly deferred
      to slice 2's own design work, not produced here.
- All evidence above is source-code-level (unit tests against synthetic
  fixtures); no live/deployed-topology runtime evidence was collected or is
  claimed by this document.
