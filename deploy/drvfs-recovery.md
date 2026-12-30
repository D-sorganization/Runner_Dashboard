# WSL Drive Recovery

Enable only on a WSL system unit where the service and watchdog share the
staff database and the watchdog runs in PID 1's mount namespace. Leave
`RD_DRVFS_RECOVERY` unset everywhere else. No host or WSL restart is needed.

1. Deploy the release containing the staff admission guard first. Confirm the
   watchdog has the dashboard's port, staff database settings and a
   `HUB_FLEET_TOKEN` with `staff.read`. Never put a token in the command line.
2. From the reviewed release, install the isolated helper with
   `sudo install -o root -g root -m 0755 deploy/drvfs_helper.py /usr/local/sbin/rd-drvfs`.
   Keep its parent directory root-owned and unwritable by the service.
3. With `visudo`, grant only these operations to the actual service account,
   substituting its name for `DASHBOARD_USER`.

   ```sudoers
   DASHBOARD_USER ALL=(root) NOPASSWD: /usr/local/sbin/rd-drvfs inspect, /usr/local/sbin/rd-drvfs repair, /usr/bin/systemctl restart runner-dashboard.service
   ```

4. Run `sudo -n /usr/local/sbin/rd-drvfs inspect` as the service user.
   Expect the MainPID and two zero errno values. Set `RD_DRVFS_RECOVERY=1`
   in the watchdog environment and refresh it with `deploy/install-node-self-heal.sh`.

The timer logs `alert:drvfs:deferred` for busy or unavailable activity and
marks the node degraded even when HTTP works. Only EIO permits repair.
If mounting fails after detachment, inspect and restore the C drive manually.
The watchdog allows up to three remounts and three restarts per incident.
Waiting for staff does not consume a restart. Both counters reset only when
both views are healthy. Check the new MainPID, both probe results and
`self-heal-status.json` before declaring recovery. To roll back, unset the
flag before removing the three grants and the helper.
