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

Busy or unknown activity, a changed PID or a changed fault after the idle
check yields `alert:drvfs:deferred` and degraded status even with healthy HTTP.
Only EIO permits repair. Restore the drive manually if remounting fails.
Each incident allows three remounts and three restarts. Deferrals cost no
restart. Invalid counters block recovery and raise an alert. Both counters
reset when both views are healthy. Verify the new
MainPID, probes and `self-heal-status.json`. To roll back, unset the flag
before removing the grants and helper.
