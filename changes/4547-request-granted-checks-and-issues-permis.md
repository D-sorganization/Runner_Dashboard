---
issue: 4547
summary: "Request granted checks and issues permissions for private-repository merge shepherd reads; omit ungranted statuses permission"
---

Live verification on 2026-12-01: the general-agent App (3916322) installation
selects all repositories and grants `checks: read` and `issues: write`, but
does not grant `statuses`. An installation token requesting only contents write,
pull requests write and actions read reproduced `FORBIDDEN` at
`commits.nodes.commit.statusCheckRollup` in the exact shepherd `OPEN_PRS_QUERY`
on Repository_Management, Gasification_Model and Tools_Private. Adding checks
read and issues write minted successfully and the same query returned no
GraphQL errors on all three repositories. Both comparison tokens were revoked.

The node fleet-gh wrapper replaces inherited tokens and mints without a
permissions restriction; the workflow's explicitly narrowed token needs the
checks grant even when no local wrapper intercepts gh. Do not restore the
ungranted statuses request that broke token minting in PR 4824 (reverted by 4826).
