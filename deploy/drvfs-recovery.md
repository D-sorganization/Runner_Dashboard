# WSL Drive Recovery

Leave `RD_DRVFS_RECOVERY` unset except on WSL system units where the watchdog runs in PID 1's mount namespace and shares the service's staff database.

1. Deploy the staff admission guard. Check the watchdog's port, staff database settings and `HUB_FLEET_TOKEN` with `staff.read`. Keep tokens off the command line.
2. From the reviewed release, run `sudo install -o root -g root -m 0755 deploy/drvfs_helper.py /usr/local/sbin/rd-drvfs`. Keep the directory root-owned and unwritable by the service.
3. Use `visudo` to grant only these operations. Replace `DASHBOARD_USER` with the service account.

   ```sudoers
   DASHBOARD_USER ALL=(root) NOPASSWD: /usr/local/sbin/rd-drvfs inspect, /usr/local/sbin/rd-drvfs repair, /usr/bin/systemctl restart runner-dashboard.service
   ```

4. As that account, run `sudo -n /usr/local/sbin/rd-drvfs inspect`. Expect MainPID and two zero errno values. Set `RD_DRVFS_RECOVERY=1` in the watchdog environment and run `deploy/install-node-self-heal.sh`.

Credential sync times out after 30 seconds so the drive check can run. Concurrent checks, busy or unknown staff, or changes to the PID or fault during drain produce `alert:drvfs:deferred` even with healthy HTTP.

With no dashboard PID, the watchdog probes only the root drive and allows normal startup once it is healthy. Only EIO permits repair. Restore the drive manually if remounting fails. Invalid counters block recovery. Each incident allows three remounts and three restarts. Deferrals spend no restart. Healthy views reset both counters.

Verify the new MainPID, both probes and `self-heal-status.json`. Unset the flag before removing the grants and helper. No host or WSL restart is needed.
