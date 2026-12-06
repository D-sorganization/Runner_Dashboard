# lane-exit-notify.ps1 — best-effort lane-exit POST for host launchers (#4917).
#
# Dot-source from launch-grok-lane.ps1 and launch-claude-sub-lane.ps1, then call
# Send-LaneExitNotify from the wrapper finally block. Timeout is 3 seconds and
# there are zero retries: a Runner Dashboard outage must not block lane teardown.
#
#   . "$PSScriptRoot\lane-exit-notify.ps1"
#   finally {
#     Send-LaneExitNotify -LaneId $LaneId -ExitCode $code -ElapsedSeconds $elapsed
#   }
#
# Requires LANE_EXIT_URL and LANE_EXIT_TOKEN. Optional: LANE_EXIT_PROVIDER,
# LANE_EXIT_RUN_ID. The bearer token is never written to the log.

function Send-LaneExitNotify {
  param(
    [Parameter(Mandatory)][string]$LaneId,
    [Parameter(Mandatory)][int]$ExitCode,
    [Parameter(Mandatory)][double]$ElapsedSeconds,
    [string]$RunId,
    [string]$Provider,
    [string]$HostName,
    [string]$Url,
    [string]$Token
  )
  if (-not $Url) { $Url = $env:LANE_EXIT_URL }
  if (-not $Token) { $Token = $env:LANE_EXIT_TOKEN }
  if (-not $RunId) { $RunId = $env:LANE_EXIT_RUN_ID }
  if (-not $Provider) { $Provider = $env:LANE_EXIT_PROVIDER }
  if (-not $HostName) { $HostName = $env:COMPUTERNAME }
  if (-not $Url -or -not $Token -or -not $RunId -or -not $Provider -or -not $HostName) { return }
  $payload = @{
    host = $HostName
    lane_id = $LaneId
    provider = $Provider
    run_id = $RunId
    exit_code = $ExitCode
    elapsed_s = $ElapsedSeconds
  }
  $body = $payload | ConvertTo-Json -Compress
  try {
    Invoke-WebRequest -Uri $Url -Method Post -Body $body -ContentType 'application/json' -Headers @{ Authorization = "Bearer $Token" } -TimeoutSec 3 -UseBasicParsing | Out-Null
  } catch {
    # Best effort only. Do not retry and do not surface the token.
  }
}
