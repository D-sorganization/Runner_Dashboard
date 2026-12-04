---
issue: 4853
summary: "Defuse three test date time bombs against the 72h exact-head TTL: 4853 admission _T0 follows the real clock; 4831 hygiene-dequeue and 4884 parser-alignment replays evaluate at an injected receipt-time now; production TTL unchanged."
---

Test-only. Proven red under a faked wall clock (2026-12-05, 2026-12-06, 2027-03-01)
and green at the real clock and all three faked dates:

- `test_merge_shepherd_admission_4853.py`: synthetic passes, so `_T0` follows `datetime.now(UTC)`.
- `test_merge_shepherd_hygiene_dequeue_4831.py`: `_plan` passes `now=RECEIPT_NOW`
  (2026-12-01T20:00Z, just after the newest receipt) to `plan_repo_pass`.
- `test_exact_head_parser_alignment_4884.py`: `test_backend_and_signal5_agree_on_ad5933`
  passes the module's receipt-time `_NOW` to `pass_at_head`, like `_shepherd_ok` already did.
