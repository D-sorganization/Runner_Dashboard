---
issue: 5068
summary: "WIP gate (Board O2/O5): the staff gh shim refuses a non-draft `gh pr create` or `gh pr ready` over the 10-fleet/4-repo active cap or with unknown identity (fail-closed; drafts stay free). `python -m coordination.wip_gate_report` computes opened_while_over_cap by opening identity from GitHub, counting draft-to-ready promotions (Tools#6307) at ready time, and lists backstop holds."
---
