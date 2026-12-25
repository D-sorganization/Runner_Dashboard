---
issue: 5278
summary: "claims release requires its lease token; token-less closes are hub force events"
---

`POST /api/coordination/claims/release` kept the pre-#5278 fallback where an omitted `lease_token` let
agent+session alone decide, so a stale lane could close an epoch it never held and the close left no
durable trace. A release now names the epoch it closes: a bot-principal (lane) release without the token
its claim minted is a 422 before any GitHub write, and a stale one stays a 409. The only token-less close
is the hub-side force release: an unrestricted caller (the Fleet Command operator path or the loopback
orchestrator peer) closes whatever epoch is current, and `ClaimStateStore.force_release` appends exactly
one `force_released` decision to the append-only claim log naming the acting principal and the abandoned
holder, so `verify_claim_lineage` recomputes the epoch verdict over force closes too — a forged accepted
force entry on an unminted epoch is reported, not trusted. The in-process hub paths (agent_bus reaper,
CR-5 child-lease cleanup) take the new explicit `force=True` instead of relying on the fallback, and the
job-board undo seam requires the epoch it minted. Holder-visible claim/release results are otherwise
unchanged; the endpoint request schema is unchanged, so no frontend or openapi regeneration. Remaining
for #5278 (named in the issue's earlier fragments): retiring the per-host `runner_lease` YAML store and
wiring the remaining claim stores behind this shared table.
