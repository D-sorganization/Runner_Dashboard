---
issue: 5654
summary: "Recover merge-shepherd cache rotation from zstd/gzip version-mismatched restores (#5654): a run that did not restore the newest slot deletes nothing and publishes a fresh unique key with a ::warning:: naming restored/preserved keys, except a total miss (restored empty, also how actions/cache reports a failed restore) which publishes nothing and returns an empty key so the save step skips and the good slots are never shadowed; zstd is installed after restore, gated like the rotate step, so a gzip runner carries the newest gzip history forward into its zstd save."
---
