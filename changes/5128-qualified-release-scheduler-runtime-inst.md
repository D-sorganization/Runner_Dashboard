---
issue: 5128
summary: "Qualified-release scheduler runtime installs runner_target_contract.py and runner_scheduler_host_pressure.py beside runner-scheduler.py (and verifies them), so the unit no longer dies with ModuleNotFoundError on a release-managed host; artifact validation requires both modules and regression tests install and import the scheduler standalone."
---
