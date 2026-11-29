---
issue: 4771
summary: "Per-host scheduling disk floor: the 250 GB data-volume host (owner-approved #4771) now inhibits below 10 GiB instead of the 30 GiB fleet default; fail-closed behavior and explicit/env floors preserved for all other hosts."
---

The owner approved (2026-11-29) a per-host scheduling disk floor so the 250 GB
data-volume host keeps its standing 10 GiB inhibit floor while DeskComputer,
ControlTower and OGLaptop keep the 30 GiB default. `backend/host_volume.py`
gains `HOST_VOLUME_MIN_FREE_GB_BY_HOST` plus `host_volume_min_free_gb()`: when
no explicit `min_free_gb` argument is passed, `evaluate_host_volume_alarm` and
the probe's failure path resolve the floor as per-host override > env knob >
fleet default, matched on the machine tokens from `local_runner_machine_names()`
(including FQDN leading labels and aliases). Zero-capacity still fails closed
(critical + inhibited) and unknown-probe semantics are unchanged.

TDD red-first: eleven cases in `tests/test_host_volume.py` (override host at
15 GiB allowed / 9.5 GiB inhibited, other host at 15 GiB still inhibited, FQDN
and alias matching, explicit and env precedence, probe end-to-end, preserved
fail-closed) failed against main and pass now; ruff, ruff format and mypy are
clean on both touched files.
