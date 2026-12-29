---
issue: 5595
summary: "Require overlapping local ref-create calls before crediting WIP receipt contention"
branch: "codex/5595-receipt-overlap"
---

Worker reports record monotonic nanoseconds around each create. A sequential or unreadable pair fails before reacquisition and still receives scoped cleanup. Live two-host acceptance remains open under #5113 and enforcement stays advisory.
