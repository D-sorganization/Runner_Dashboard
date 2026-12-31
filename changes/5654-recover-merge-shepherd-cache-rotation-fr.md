---
issue: 5654
summary: "Recover merge-shepherd cache rotation from zstd/gzip version-mismatched restores (#5654): a run that did not restore the newest slot deletes nothing and publishes a fresh unique key with a ::warning:: naming restored/preserved keys; zstd is installed after restore so a gzip runner carries the newest gzip history forward into its zstd save."
---
