<#
.SYNOPSIS
  Dry-run local worktree and branch pruner. Willie's daily routine invokes this file.

.DESCRIPTION
  Keeps main, the default branch, master, gh-pages, release/*, pr-10507, and pr-10633.
  Keeps dirty worktrees and worktrees whose path is in a live process command line.
  Brick is excluded. A branch is removable when it is merged or older than 14 days. # pragma: allowlist private-topology
  Pass -Apply only after reading the audit. Without -Apply nothing is removed.

.EXAMPLE
  pwsh -NoProfile -File scripts/prune_local_worktrees_and_branches.ps1 -RepoRoot C:\src\Tools -AuditPath prune-audit.json
#>
[CmdletBinding()]
param(
    [string]$FixturePath,
    [string]$AuditPath = "prune-local-audit.json",
    [switch]$Apply,
    [string[]]$RepoRoot
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Test-ProtectedPruneName {
    param(
        [string]$Name,
        [string]$PathValue,
        [string]$DefaultBranch
    )
    if ($Name -eq $DefaultBranch -or $Name -eq "main" -or $Name -eq "master" -or $Name -eq "gh-pages") {
        return $true
    }
    if ($Name.StartsWith("release/") -or $Name.StartsWith("releases/")) {
        return $true
    }
    $blob = "$Name $PathValue"
    if ($blob.Contains("pr-10507") -or $blob.Contains("pr-10633")) {
        return $true
    }
    return $false
}

function Get-LocalPruneDecision {
    param($Item)
    $name = [string]$Item.name
    $repo = [string]$Item.repo
    $pathValue = ""
    if ($Item.PSObject.Properties.Name -contains "path" -and $null -ne $Item.path) {
        $pathValue = [string]$Item.path
    }
    $dirty = $false
    if ($Item.PSObject.Properties.Name -contains "dirty") { $dirty = [bool]$Item.dirty }
    $pidAlive = $false
    if ($Item.PSObject.Properties.Name -contains "pid_alive") { $pidAlive = [bool]$Item.pid_alive }
    $merged = $false
    if ($Item.PSObject.Properties.Name -contains "merged") { $merged = [bool]$Item.merged }
    $age = 0
    if ($Item.PSObject.Properties.Name -contains "age_days") { $age = [int]$Item.age_days }
    $kind = "branch"
    if ($Item.PSObject.Properties.Name -contains "kind") { $kind = [string]$Item.kind }
    $reason = "young"
    $action = "keep"
    if ($repo -eq "Brick") { # pragma: allowlist private-topology
        $reason = "excluded"
    }
    elseif (Test-ProtectedPruneName -Name $name -PathValue $pathValue -DefaultBranch "main") {
        $reason = "protected"
    }
    elseif ($dirty) {
        $reason = "dirty"
    }
    elseif ($pidAlive) {
        $reason = "active_pid"
    }
    elseif ($merged) {
        $action = "delete"
        $reason = "merged"
    }
    elseif ($age -gt 14) {
        $action = "delete"
        $reason = "stale_unreferenced"
    }
    return [ordered]@{
        repo   = $repo
        name   = $name
        path   = $pathValue
        kind   = $kind
        action = $action
        reason = $reason
    }
}

function Test-PathHeldByProcess {
    param([string]$PathValue)
    if ([string]::IsNullOrWhiteSpace($PathValue)) { return $false }
    try {
        $procs = Get-CimInstance -ClassName Win32_Process -ErrorAction Stop
    }
    catch {
        return $true
    }
    foreach ($proc in @($procs)) {
        $command = [string]$proc.CommandLine
        if ($command -and $command.Contains($PathValue)) { return $true }
    }
    return $false
}

function Get-GitOutput {
    param([string]$RepoPath, [string[]]$GitArgs)
    $output = & git -C $RepoPath @GitArgs 2>$null
    if ($LASTEXITCODE -ne 0) { return "" }
    return (($output | Out-String).Trim())
}

function Get-LivePruneItems {
    param([string]$Root)
    $repo = Split-Path -Leaf $Root
    if ($repo -eq "Brick") { # pragma: allowlist private-topology
        return @([pscustomobject]@{ repo = "Brick"; name = "."; kind = "repo"; dirty = $false; pid_alive = $false; merged = $false; age_days = 0 }) # pragma: allowlist private-topology
    }
    $items = @()
    $checkedOut = @{}
    $porcelain = Get-GitOutput -RepoPath $Root -GitArgs @("worktree", "list", "--porcelain")
    $current = @{}
    foreach ($line in ($porcelain -split "`n")) {
        $trimmed = $line.Trim()
        if ($trimmed.StartsWith("worktree ")) {
            if ($current.Contains("path")) { $items += [pscustomobject]$current }
            $current = @{ repo = $repo; kind = "worktree"; path = $trimmed.Substring(9).Trim(); dirty = $false; pid_alive = $false; merged = $false; age_days = 0; name = "" }
        }
        elseif ($trimmed.StartsWith("branch refs/heads/")) {
            $current["name"] = $trimmed.Substring(18).Trim()
        }
    }
    if ($current.Contains("path")) { $items += [pscustomobject]$current }
    $built = @()
    foreach ($item in $items) {
        if ([string]::IsNullOrWhiteSpace([string]$item.name)) { continue }
        $checkedOut[[string]$item.name] = $true
        $status = Get-GitOutput -RepoPath ([string]$item.path) -GitArgs @("status", "--porcelain")
        $item.dirty = -not [string]::IsNullOrWhiteSpace($status)
        $item.pid_alive = Test-PathHeldByProcess -PathValue ([string]$item.path)
        $stamp = Get-GitOutput -RepoPath $Root -GitArgs @("log", "-1", "--format=%cI", [string]$item.name)
        if ($stamp) {
            $item.age_days = [int]([datetime]::UtcNow - [datetime]::Parse($stamp).ToUniversalTime()).TotalDays
        }
        $ancestor = Get-GitOutput -RepoPath $Root -GitArgs @("merge-base", "--is-ancestor", [string]$item.name, "main")
        $item.merged = ($LASTEXITCODE -eq 0 -and $ancestor -eq "")
        $built += $item
    }
    $refs = Get-GitOutput -RepoPath $Root -GitArgs @("for-each-ref", "--format=%(refname:short)", "refs/heads")
    foreach ($name in ($refs -split "`n")) {
        $branch = $name.Trim()
        if ([string]::IsNullOrWhiteSpace($branch) -or $checkedOut.ContainsKey($branch)) { continue }
        $stamp = Get-GitOutput -RepoPath $Root -GitArgs @("log", "-1", "--format=%cI", $branch)
        $age = 0
        if ($stamp) { $age = [int]([datetime]::UtcNow - [datetime]::Parse($stamp).ToUniversalTime()).TotalDays }
        & git -C $Root merge-base --is-ancestor $branch main 1>$null 2>$null
        $merged = ($LASTEXITCODE -eq 0)
        $built += [pscustomobject]@{
            repo      = $repo
            name      = $branch
            kind      = "branch"
            dirty     = $false
            pid_alive = $false
            merged    = $merged
            age_days  = $age
        }
    }
    return $built
}

function Invoke-LocalPruneRemoval {
    param($Decision, [string]$Root)
    if ($Decision.kind -eq "worktree") {
        if ([string]::IsNullOrWhiteSpace([string]$Decision.path)) { throw "worktree path missing for $($Decision.name)" }
        & git -C $Root worktree remove -- $Decision.path
        if ($LASTEXITCODE -ne 0) { throw "worktree remove failed for $($Decision.name)" }
        return
    }
    & git -C $Root branch -d -- $Decision.name
    if ($LASTEXITCODE -ne 0) { throw "branch delete failed for $($Decision.name)" }
}

$items = @()
if ($FixturePath) {
    $parsed = Get-Content -Raw -Path $FixturePath | ConvertFrom-Json
    $items = @($parsed)
}
else {
    foreach ($root in @($RepoRoot)) {
        if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root)) { continue }
        $items += @(Get-LivePruneItems -Root $root)
    }
}

$decisions = @()
$removed = @()
foreach ($item in $items) {
    $decision = Get-LocalPruneDecision -Item $item
    $decisions += $decision
    if ($Apply -and $decision.action -eq "delete") {
        if (-not $FixturePath) {
            $root = @($RepoRoot) | Where-Object { (Split-Path -Leaf $_) -eq $decision.repo } | Select-Object -First 1
            if ($root) { Invoke-LocalPruneRemoval -Decision $decision -Root $root }
        }
        $removed += [ordered]@{ repo = $decision.repo; name = $decision.name; kind = $decision.kind }
    }
}

$report = [ordered]@{
    dry_run   = (-not [bool]$Apply)
    removed   = @($removed)
    decisions = @($decisions)
}
function ConvertTo-FixedJson {
    param($Value)
    $count = @($Value).Count
    if ($count -eq 0) { return "[]" }
    $json = @($Value) | ConvertTo-Json -Depth 6 -Compress
    if ($count -eq 1) { return "[$json]" }
    return $json
}
$dry = "true"
if ($Apply) { $dry = "false" }
$json = '{"dry_run": ' + $dry + ', "removed": ' + (ConvertTo-FixedJson -Value $removed) + ', "decisions": ' + (ConvertTo-FixedJson -Value $decisions) + '}'
[System.IO.File]::WriteAllText($AuditPath, $json)
if (-not $FixturePath -and -not $RepoRoot) {
    Write-Output "skipped_no_roots"
}
Write-Output ("dry_run={0} removed={1}" -f $report.dry_run, @($removed).Count)
