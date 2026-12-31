---
issue: 5624
summary: "Keep renewed agent bus registrations and tracked claims safe during stale-session cleanup. Check the scanned registration again before sending a release and condition each local update on the original principal and expiry. Preserve issue leases acquired or renewed while a remote release is in flight."
---
