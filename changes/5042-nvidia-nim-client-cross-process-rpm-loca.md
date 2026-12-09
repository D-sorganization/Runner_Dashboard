---
issue: 5042
summary: "feat(staff): NVIDIA NIM client behind an explicit enable flag, a cross-process 20 RPM budget (flock/msvcrt shared JSON state), and a local-only Ollama embedder that refuses public endpoints and :cloud model tags"
dl_state: "in_review"
next_step: "Independent exact-head review; NIM dispatch wiring and the provider-registry row stay with the WP1/WP4 slices"
branch: "qwen-og-rd5042-nim-wp6"
paths: "backend/staff/nvidia_nim_client.py,backend/staff/cross_process_rate_limit.py,backend/library/embeddings.py,docs/staff-hub.md,tests/unit/test_cross_process_rate_limit_5042.py,tests/unit/test_nvidia_nim_client_5042.py,tests/library/test_private_embeddings_5042.py"
---
