---
issue: 5530
summary: "Bind Windows tailscale serve -> WSL2 whois verification in backend/tailnet_identity.py to the exact request loopback socket owned by Session-0 tailscaled.exe (failing closed on WSL2 NAT /init relays or any Linux-owned client socket) before querying tailscale.exe whois."
dl_state: "in_review"
next_step: "After merge, DeskComputer auto-deploy picks up main within ~10m; verify mirrored networking and that /api/auth/me over the DeskComputer tailnet HTTPS endpoint from peer nodes returns 200 with the configured tailscale principal and tailnet-approver."
branch: "agy/fix-5530-wsl-tailscale-whois"
---
