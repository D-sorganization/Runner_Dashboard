# Muse Code CLI lane (#5033)

Permanent version-controlled support for the Muse Code CLI (`muse exec`) as a
headless fleet worker lane, alongside the Claude/Codex/Qwen/Grok/agy launchers.

## Launcher

`scripts/launchers/launch-muse-lane.ps1` starts a detached lane and prints
`STARTED session_id=muse-cli-<host>-<stamp>-<rand> pid=<n> ...`.

```powershell
scripts\launchers\launch-muse-lane.ps1 -Lane <lane> -Focus "<task>" `
    -Model muse-ember-1.1 -ReasoningEffort high -MaxWallTimeSec 900
```

- Binary resolution order: `%LOCALAPPDATA%\Programs\muse`, `~/.local/bin`,
  `PATH` (`Get-Command muse`), then OpenBot `provider-runtimes\muse`.
- The runner verifies the fleet `gh` App identity first (`gh api user` must
  return HTTP 403 "Resource not accessible by integration"); a personal login
  aborts with `IDENTITY_PREFLIGHT_FAILED` before any work starts.
- All lane output is piped through `rd_session_redact.ps1`; the session log
  ends with `RD_SESSION_EXIT code=<n> at <utc>`.
- A watchdog (`watchdog.ps1` in the session dir) stops this lane's `muse*`
  processes after `-MaxWallTimeSec` seconds.

## Auth and billing prerequisite (per host)

Each host must hold Muse auth before a lane can run; the launcher fails
closed with `MUSE_AUTH_MISSING` in `session.log` when neither path is present.
`META_API_KEY` always takes priority over the account login.

| Path        | Setup                                                                                         | Billed to                                                          |
| ----------- | --------------------------------------------------------------------------------------------- | ------------------------------------------------------------------ |
| OAuth login | `muse login` (device-code flow in a browser); credential stored at `~/.config/muse/auth.json` | The signed-in Meta account's subscription allowance (`muse usage`) |
| API key     | `META_API_KEY` in the host environment (process, User, or Machine scope)                      | The key owner's Meta API account                                   |

Per-host auth status is **not** in git (private topology). Check a host with:

```powershell
# On the host: exit 0 = authenticated (either path)
if ($env:META_API_KEY -or (Test-Path "$env:USERPROFILE\.config\muse\auth.json")) { 'auth-ok' } else { 'auth-missing' }
muse --version
muse model-profile show
```

Record the result (host label, `auth-ok`/`auth-missing`, `muse --version`) in
the operator's host notes when onboarding a node. Binary presence alone does
not prove auth: the dashboard provider probe reports `muse_cli` installed
when the `muse` binary is on PATH, but only the launcher's preflight proves
a usable credential.

Verified models (`muse model-profile show`): `muse-ember-1.1`,
`muse-ember-1.0`, `muse-spark-1.3`, `muse-spark-1.3-contributor`,
`muse-wonder-1.0`. The registry row (`muse_cli` in
`backend/agent_remediation/provider_registry.py`) carries the same list; it
ships `enabled=False` (inert for dispatch, like `grok_cli`) until a dashboard
dispatch adapter lands — the launcher lane below is live today.

## Inventory tracking

- `scripts/fleet-cli-inventory.ps1` probes `muse` in its default CLI set
  (kept in lock-step with the registry `availability_probe` set).
- `scripts/fleet-cli-session-inventory.ps1` includes `muse*` processes in its
  CIM filter and resolves `muse-cli-*` session ids to provider `muse`, so
  launcher lanes appear in the live lane inventory with their `state.json`
  model/effort and log age.
- Session state (`~/.rd-sessions/muse-cli-*/state.json`) carries
  `provider='muse'`, `model`, `effort`, `pid`, `pid_created_at`,
  `started_at`, and on exit `status='exited'`, `exit_code`, `stopped_at`.
  It never records the API key.
