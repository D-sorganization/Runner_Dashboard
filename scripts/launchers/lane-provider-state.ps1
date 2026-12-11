<#
lane-provider-state.ps1 - Shared provider-down marker gate for host launchers (#4564).

The hub persists provider-down / rate-limited markers in RD state
(backend/coordination/provider_down_markers.py). A launcher must not spawn a
session on a provider that is currently marked down: the lane would burn its
startup on a dead provider. This helper reads the same store with the same
precedence as the Python module and fails open on every unreadable path.

Usage (launcher head, after lane-exit-codes.ps1 is dot-sourced):
  . "$PSScriptRoot\lane-provider-state.ps1"
  Stop-LaneIfProviderDown -Provider 'qwen'

The gate prints one machine-readable line before exiting:
  PROVIDER_DOWN provider=qwen kind=provider_down until=2026-12-11T23:00:00.0000000+00:00
#>

function Get-LaneProviderMarkerStatePath {
  if ($env:RUNNER_DASHBOARD_STATE_DIR) {
    return Join-Path $env:RUNNER_DASHBOARD_STATE_DIR 'provider-down-markers.json'
  }
  if ($env:RUNNER_DASHBOARD_CONFIG_DIR) {
    return Join-Path $env:RUNNER_DASHBOARD_CONFIG_DIR 'provider-down-markers.json'
  }
  return Join-Path $HOME '.config/runner-dashboard/provider-down-markers.json'
}

function Get-LaneProviderMarker {
  <#
  .SYNOPSIS
    The active marker for one provider, or $null.
  .DESCRIPTION
    Fail open: a missing, unreadable or corrupt store returns $null so a
    coordination glitch never blocks a launch. Matching is case-insensitive on
    the provider id the launcher records in its session meta.
  #>
  param(
    [Parameter(Mandatory = $true)][string]$Provider,
    [datetimeoffset]$Now = [datetimeoffset]::UtcNow
  )
  $want = $Provider.Trim().ToLowerInvariant()
  if (-not $want) { return $null }
  $path = Get-LaneProviderMarkerStatePath
  if (-not (Test-Path -LiteralPath $path)) { return $null }
  try {
    $payload = Get-Content -LiteralPath $path -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
  } catch {
    return $null
  }
  if ($null -eq $payload -or $null -eq $payload.markers) { return $null }
  $nowUnix = $Now.ToUnixTimeSeconds()
  foreach ($marker in @($payload.markers)) {
    if ($null -eq $marker) { continue }
    $markerProvider = ([string]$marker.provider).Trim().ToLowerInvariant()
    if ($markerProvider -ne $want) { continue }
    try {
      $until = [double]$marker.until
    } catch {
      continue
    }
    if ($until -le $nowUnix) { continue }
    return $marker
  }
  return $null
}

function Stop-LaneIfProviderDown {
  <#
  .SYNOPSIS
    Exit with LANE_EXIT_PROVIDER_DOWN (7) when the provider has an active marker.
  .DESCRIPTION
    Prints PROVIDER_DOWN before exiting so the dispatcher log says why no
    session was spawned. Returns silently when no marker is active.
  #>
  param(
    [Parameter(Mandatory = $true)][string]$Provider,
    [datetimeoffset]$Now = [datetimeoffset]::UtcNow
  )
  $marker = Get-LaneProviderMarker -Provider $Provider -Now $Now
  if ($null -eq $marker) { return }
  $until = [datetimeoffset]::FromUnixTimeSeconds([long][math]::Floor([double]$marker.until)).ToString('o')
  Write-Output ("PROVIDER_DOWN provider={0} kind={1} until={2}" -f $marker.provider, $marker.kind, $until)
  $code = 7
  $contract = Get-Variable -Name 'LANE_EXIT_PROVIDER_DOWN' -ValueOnly -ErrorAction SilentlyContinue
  if ($null -ne $contract) { $code = [int]$contract }
  exit $code
}
