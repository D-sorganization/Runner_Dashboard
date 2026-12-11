<#
lane-exit-codes.ps1 — WP2 launcher exit-code contract + shared pre-flight (#5037).

Single source of truth for every host launcher under this directory. Launchers
dot-source this file and use the constants; no launcher assigns its own exit
meanings.

Exit-code contract (https://github.com/D-sorganization/Runner_Dashboard/issues/5037):
  0  LANE_EXIT_OK                      launched, or -ValidateConfig passed
  1  LANE_EXIT_LAUNCHER_ERROR          generic launcher failure (uncaught throw)
  2  LANE_EXIT_CAP_REACHED             MaxConcurrent cap hit, launch skipped
  3  LANE_EXIT_AGENT_TIMEOUT           AGENT-side timeout passthrough only
                                       (agy --print-timeout DEADLINE_EXCEEDED, #5024).
                                       Never used for launcher-side failures:
                                       exit 3 previously ALSO meant
                                       IDENTITY_PREFLIGHT_FAILED in the
                                       claude-api runner — that collision is why
                                       this contract exists.
  4  LANE_EXIT_IDENTITY_PREFLIGHT_FAILED  gh api user did not return HTTP 403
                                       (fleet App). Remapped from 3.
  5  LANE_EXIT_CREDENTIAL_MISSING      provider key absent
                                       (ANTHROPIC_API_KEY_MISSING,
                                       QWENCLOUD_TOKEN_PLAN_API_KEY_MISSING)
  6  LANE_EXIT_CONFIG_INVALID          -ValidateConfig found a bad config;
                                       no session was spawned.
  7  LANE_EXIT_PROVIDER_DOWN          provider has an active provider-down or
                                       rate-limited marker in shared RD state
                                       (#4564); the launcher prints
                                       PROVIDER_DOWN and spawns no session.

Usage (launcher head):
  . "$PSScriptRoot\lane-exit-codes.ps1"
  param(..., [switch]$ValidateConfig)
  # after resolving $FleetGh / $RedactScript / $<cli>Exe:
  if ($ValidateConfig) {
    $cfgOk = Test-LaneLauncherConfig -LauncherName 'x' -FleetGhDir $FleetGh `
      -RedactScript $RedactScript -CliCommandName 'foo.cmd' `
      -CliFallbackPath $fallback -WorkDir $WorkDir -Model $Model
    if ($cfgOk) { exit $LANE_EXIT_OK } else { exit $LANE_EXIT_CONFIG_INVALID }
  }
#>

$LANE_EXIT_OK = 0
$LANE_EXIT_LAUNCHER_ERROR = 1
$LANE_EXIT_CAP_REACHED = 2
$LANE_EXIT_AGENT_TIMEOUT = 3
$LANE_EXIT_IDENTITY_PREFLIGHT_FAILED = 4
$LANE_EXIT_CREDENTIAL_MISSING = 5
$LANE_EXIT_CONFIG_INVALID = 6
$LANE_EXIT_PROVIDER_DOWN = 7

function Test-LaneLauncherConfig {
  <#
  .SYNOPSIS
    Pre-flight (--validate-config): verify a launcher's config without spawning a session.
    The verdict goes to [ref]$Valid; the VALIDATE_CONFIG_* marker lines go to
    the success stream. Never assign this function's output to a variable —
    that captures the marker lines instead of printing them and makes a
    failed check look truthy.
  .OUTPUTS
    Marker lines only. Never throws; never creates a session directory or child process.
  #>
  param(
    [Parameter(Mandatory = $true)][string]$LauncherName,
    [string]$FleetGhDir = '',
    [string]$RedactScript = '',
    [Parameter(Mandatory = $true)][string]$CliCommandName,
    [string]$CliFallbackPath = '',
    [Parameter(Mandatory = $true)][string]$WorkDir,
    [string]$Model = '',
    [switch]$AllowEmptyModel,
    [Parameter(Mandatory = $true)][ref]$Valid
  )
  $errors = @()
  if ($FleetGhDir -and -not (Test-Path -LiteralPath (Join-Path $FleetGhDir 'gh.cmd'))) {
    $errors += "fleet gh wrapper missing at $FleetGhDir"
  }
  if ($RedactScript -and -not (Test-Path -LiteralPath $RedactScript)) {
    $errors += "redactor missing at $RedactScript"
  }
  $cli = (Get-Command $CliCommandName -ErrorAction SilentlyContinue)
  if (-not $cli -and $CliFallbackPath -and (Test-Path -LiteralPath $CliFallbackPath)) {
    $cli = $CliFallbackPath
  }
  if (-not $cli) { $errors += "$CliCommandName not found" }
  if (-not (Test-Path -LiteralPath $WorkDir -PathType Container)) {
    $errors += "WorkDir missing: $WorkDir"
  }
  if (-not $AllowEmptyModel -and [string]::IsNullOrWhiteSpace($Model)) {
    $errors += 'Model must not be empty'
  }
  if ($errors.Count -eq 0) {
    Write-Output "VALIDATE_CONFIG_OK launcher=$LauncherName"
    $Valid.Value = $true
  } else {
    foreach ($e in $errors) { Write-Output "VALIDATE_CONFIG_FAILED launcher=$LauncherName reason=$e" }
    $Valid.Value = $false
  }
}

function Write-LaneArtifactCheckpoint {
  <#
  .SYNOPSIS
    Durable artifact checkpoint for prepaid transports (SubQ via Codex CLI, #5037).
  .DESCRIPTION
    Writes artifact-checkpoint.json next to state.json when the agent exits so a
    prepaid run that dies mid-teardown still leaves a durable record beyond the
    volatile log tail. Best effort: never throws, never fails the runner.
  .OUTPUTS
    [bool] — $true when the checkpoint was written.
  #>
  param(
    [Parameter(Mandatory = $true)][string]$SessionDir,
    [Parameter(Mandatory = $true)][string]$SessionId,
    [Parameter(Mandatory = $true)][string]$Provider,
    [string]$Model = '',
    [Parameter(Mandatory = $true)][int]$ExitCode,
    [string]$LogFile = ''
  )
  try {
    $logBytes = 0
    if ($LogFile -and (Test-Path -LiteralPath $LogFile)) {
      $logBytes = (Get-Item -LiteralPath $LogFile).Length
    }
    $checkpoint = [ordered]@{
      session_id      = $SessionId
      provider        = $Provider
      model           = $Model
      exit_code       = $ExitCode
      log_bytes       = $logBytes
      checkpointed_at = (Get-Date).ToUniversalTime().ToString('o')
    }
    $path = Join-Path $SessionDir 'artifact-checkpoint.json'
    $checkpoint | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $path -Encoding UTF8
    return $true
  } catch {
    return $false
  }
}
