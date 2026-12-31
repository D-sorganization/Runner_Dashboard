# Windows Serve to WSL NAT

Use this optional path when the Windows localhost relay changes the client
port and the dashboard rejects the translated socket. The ordinary loopback
listener keeps its existing checks. Neither component starts by default.

## Trust boundary

Use a dedicated **HTTPS Serve** route with Funnel disabled. Never point a TCP
forwarder, raw Serve port or another proxy at the bridge. It relies on
[Serve replacing the forwarded IP and login](https://github.com/tailscale/tailscale/blob/main/ipn/ipnlocal/serve.go)
and on the operator controlling the Serve configuration. Confirm those
properties for the installed version before enabling it.

Windows checks the loopback connection against the Tailscale service PID and
both socket endpoints. It forwards the byte stream over mutual TLS. WSL checks
each request against the login allow-list and Windows WhoIs before passing it
to the running dashboard. Every request incurs a Windows CLI lookup.

## Setup

1. Save the existing HTTPS route. Verify that Windows can reach WSL loopback
   through localhost forwarding. Reserve loopback ports 8322 on Windows and
   8323 in WSL. Keep the existing dashboard on 8321.
2. Generate two independent self-signed certificates with OpenSSL in private
   directories outside the checkout. Copy [the peer profile](../../deploy/windows_serve_bridge.cnf)
   into each private directory. It defines the loopback address and a single
   non-CA constraint, independent of the system OpenSSL request defaults.
   Run once in each directory, replacing NAME with `windows` or `wsl`.

   ```text
   openssl req -x509 -newkey rsa:3072 -nodes -days 90 -subj "/CN=NAME" -config windows_serve_bridge.cnf -keyout NAME.key -out NAME.crt
   ```

   Restrict each directory to its service account. Exchange only the public
   .crt files over a trusted path and verify fingerprints. Each side needs
   both certificates and only its own key. Rotate before expiry.

3. In WSL keep the dashboard bound to loopback. Set `DASHBOARD_TAILSCALE_AUTH=1`,
   `DASHBOARD_TAILSCALE_WSL_WHOIS=1`, the existing `DASHBOARD_TAILSCALE_LOGINS`
   and `DASHBOARD_TAILSCALE_SELF_IPS`, and the absolute `DASHBOARD_WSL_BRIDGE_DIR`.
   Restart the dashboard. Invalid credentials or an occupied WSL port 8323
   can prevent the entire dashboard from starting. Use the rollback steps
   below to restore the ordinary listener.
4. On Windows use Python 3.11+ with the repository's pinned psutil. Run
   `python deploy/windows_serve_bridge.py PATH_TO_PRIVATE_DIRECTORY` under
   the account that can read the service PID and TCP table. Check that a
   direct request to port 8322 closes without a response.
5. Only after those checks, change the existing HTTPS Serve backend to
   `http://127.0.0.1:8322`. Verify the expected principal and approval role
   at `/api/auth/me` from each authorized device. Confirm denial from a
   disallowed identity. Keep #5530 open until the live checks pass.

## Troubleshooting

The Windows helper warns when it cannot verify a socket. Expect that warning
during the direct connection check. For an HTTPS Serve request, check the
service PID and permission to read the TCP table. If certificate verification
fails, check expiry and compare the WSL public certificate on both sides.
For other connection errors, check the WSL listener and localhost forwarding.

## Rollback

Restore the saved Serve route, stop the Windows helper, unset
`DASHBOARD_WSL_BRIDGE_DIR` and restart the dashboard. Confirm both additional
listeners have closed. An active stream can add up to two seconds to graceful
shutdown. The original NAT sign-in limitation will return.
