---
issue: 5369
summary: "One canonical owner-hold phrase vocabulary in merge_shepherd_holds, read by the auto-arm body check and the requeue suppression; ambiguous owner hold language fails closed; a plain un-negated hold/holding in directive position fails closed in owner comments while descriptions keep the strict rule; pull-request bodies are read without markdown code spans, so a description tabulating the vocabulary is not a hold (#5108); canonical hold/release phrases documented."
dl_state: "in_review"
next_step: "Independent exact-head review of PR"
title: "Merge-shepherd owner-hold vocabulary, fail closed on ambiguous holds"
owner: "e2e-ollama-cloud"
branch: "e2e/5369-hold-vocabulary"
paths: "backend/coordination/merge_shepherd_holds.py,backend/coordination/merge_shepherd_requeue.py,backend/auto_arm_contract.py,docs/development/merge-shepherd-hold-vocabulary.md,tests/unit/test_fc028_owner_hold_vocabulary_5369.py"
---
