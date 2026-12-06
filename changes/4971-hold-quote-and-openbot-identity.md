---
issue: 4971
summary: "Quote the exact comment or review ID behind a FIX-NEEDED hold reason and admit the canonical OpenBot app identity to the noreply guard"
---

The five legacy veto tests in `tests/unit/test_fix_needed_veto_4778.py`,
`tests/unit/test_fix_needed_veto_ordering_4782.py` and
`tests/unit/test_verdict_supersession_4954.py` compared the hold reason to the
old plain sentence with exact equality; they now assert the veto prefix and one
reason per hold, matching the quoted-source format the guard emits.
