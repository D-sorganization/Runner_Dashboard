---
issue: 4884
summary: "Merge Shepherd and automerge_guard accept one exact-head verdict rule: an explicit, authenticated, independent marker PASS pinned to the reviewed commit (spaced model names such as Gemini 4 Neon High included); a plain GitHub APPROVED binds neither, and standing vetoes still hold (AD#5933, UD#16154, RD#4805)"
dl_state: "in_review"
next_step: "independent non-Qwen, non-Claude exact-head review, then arm"
branch: "qwen/rd-4884-parser-alignment"
paths: "backend/coordination/merge_shepherd_exact_head.py,shared_scripts/independent_exact_head_review.py,vendor/rm-sync-4315/shared_scripts/independent_exact_head_review.py,scripts/automerge_guard.py,backend/staff/review_arm/armer.py,tests/unit/test_exact_head_parser_alignment_4884.py"
---
