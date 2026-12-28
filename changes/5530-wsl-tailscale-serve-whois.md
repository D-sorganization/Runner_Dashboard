---
issue: 5530
summary: "Fix Windows tailscale serve -> WSL2 whois verification in backend/tailnet_identity.py using fail-closed WSL2 procfs + Windows Session-0 tailscaled.exe TCP socket corroboration before querying tailscale.exe whois on the verified tailnet peer."
dl_state: "in_review"
next_step: "After merge, DeskComputer auto-deploy picks up main within ~10m; verify curl -sk https://deskcomputer.tail2bbcc7.ts.net/api/auth/me from Brick/OGLaptop/ControlTower returns 200 with tailscale:dieterolson@gmail.com and tailnet-approver."
branch: "agy/fix-5530-wsl-tailscale-whois"
---
