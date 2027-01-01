<#
launch-claude-sub-lane.ps1 - Launch a headless Claude CLI lane on the hub host using
subscription-plan OAuth (claude.ai) — explicitly clears ANTHROPIC_API_KEY so it never
bills exhausted API credits. Tracked natively by fleet-cli-inventory.ps1.
#>
param(
    [Parameter(Mandatory = $true)][string]$Lane,
    [Parameter(Mandatory = $true)][string]$Focus,
    [string]$Model = "claude-sonnet-5-5",
    [string]$WorkDir = "C:\Users\diete\dev\UpstreamDrift",
    [ValidateSet("low", "medium", "high", "xhigh", "max")][string]$Effort = "medium",
    [int]$MaxConcurrent = 0,
    [switch]$ValidateConfig
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\lane-exit-codes.ps1"

$RedactScript = 'C:\Users\diete\.agents\rd-session\rd_session_redact.ps1'
$FleetGh = Join-Path $env:USERPROFILE '.claude\fleet-gh\bin'

if ($ValidateConfig) {
    $cfgValid = $false
    Test-LaneLauncherConfig -LauncherName 'claude-sub' -FleetGhDir $FleetGh `
        -RedactScript $RedactScript -CliCommandName 'claude.cmd' `
        -CliFallbackPath (Join-Path $env:APPDATA 'npm\claude.cmd') `
        -WorkDir $WorkDir -Model $Model -Valid ([ref]$cfgValid)
    if ($cfgValid) { exit $LANE_EXIT_OK } else { exit $LANE_EXIT_CONFIG_INVALID }
}

. "$PSScriptRoot\lane-provider-state.ps1"
Stop-LaneIfProviderDown -Provider 'claude'

$StateRoot = Join-Path $env:USERPROFILE '.rd-sessions'
if (-not (Test-Path $StateRoot)) { New-Item -ItemType Directory -Path $StateRoot -Force | Out-Null }

# Decision 3A (2026-11-28): Cap concurrent claude-sub lanes on this host to prevent burst rate_limit exits.
# Verify real process ownership (CommandLine or CreationDate match) and skip exited sessions so recycled PIDs never false-trip CAP_REACHED.
$activeSub = 0
$liveProcs = @{}
foreach ($p in (Get-CimInstance Win32_Process | Select-Object ProcessId, CreationDate, CommandLine)) {
    $liveProcs[[int]$p.ProcessId] = $p
}
$hostLower = ($env:COMPUTERNAME).ToLowerInvariant()
foreach ($d in Get-ChildItem -Path $StateRoot -Directory -Filter "claude-sub-$hostLower-*" -ErrorAction SilentlyContinue) {
    $sf = Join-Path $d.FullName 'state.json'
    if (-not (Test-Path $sf)) { $sf = Join-Path $d.FullName 'meta.json' }
    if (-not (Test-Path $sf)) { continue }
    try {
        $m = Get-Content -LiteralPath $sf -Raw | ConvertFrom-Json
        if ($m.stopped_at -and [string]$m.reconciled_by -ne 'fleet-cli-inventory') { continue }
        if ([string]$m.status -eq 'exited' -and [string]$m.reconciled_by -ne 'fleet-cli-inventory') { continue }
        $pidInt = 0
        if ($m.pid) { [void][int]::TryParse([string]$m.pid, [ref]$pidInt) }
        if ($pidInt -gt 0 -and $liveProcs.ContainsKey($pidInt)) {
            $pr = $liveProcs[$pidInt]
            $msid = [string]$m.session_id
            $cmdMatch = ($pr.CommandLine -and $msid -and ($pr.CommandLine -like "*$msid*"))
            $dtMatch = $false
            if ($m.pid_created_at -and $pr.CreationDate) {
                try {
                    $stUtc = [DateTime]::Parse([string]$m.pid_created_at, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AdjustToUniversal)
                    $prUtc = ([DateTime]$pr.CreationDate).ToUniversalTime()
                    if ([Math]::Abs(($prUtc - $stUtc).TotalSeconds) -le 2.5) { $dtMatch = $true }
                } catch {}
            }
            if ($cmdMatch -or $dtMatch) { $activeSub++ }
        }
    } catch {}
}
if ($MaxConcurrent -gt 0 -and $activeSub -ge $MaxConcurrent) {
    throw "CAP_REACHED: $activeSub/$MaxConcurrent $hostLower claude-sub lanes already active. Use Qwen/DeepSeek/Codex/Grok slots instead."
}

if (-not (Test-Path (Join-Path $FleetGh 'gh.cmd'))) { throw "Fleet gh wrapper missing at $FleetGh" }
if (-not (Test-Path $RedactScript)) { throw "Redactor missing at $RedactScript" }

$claudeExe = (Get-Command 'claude.cmd' -ErrorAction SilentlyContinue).Source
if (-not $claudeExe) {
    $cand = Join-Path $env:APPDATA 'npm\claude.cmd'
    if (Test-Path $cand) { $claudeExe = $cand } else { throw "claude.cmd not found" }
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$rand = [Guid]::NewGuid().ToString('N').Substring(0, 4)
$sid = "claude-sub-$hostLower-$stamp-$rand"
$dir = Join-Path $StateRoot $sid
New-Item -ItemType Directory -Path $dir -Force | Out-Null

$promptLines = @(
    "You are an autonomous headless Claude subscription-plan worker lane ($Lane, model $Model) for D-sorganization.",
    "RULES:",
    "- Always use gh (fleet App wrapper; verify gh api user returns HTTP 403). Never use gh-personal or dieterolson.",
    "- Work ONLY in a clean git worktree created from origin/main inside $WorkDir (never touch main checkout or PRs/worktrees pr-10507/pr-10633).",
    "- Engineering: TDD (failing test first), Design by Contract, Law of Demeter, DRY. Run pytest/ruff/mypy on touched files before pushing.",
    "- Every commit message must end with the trailer lines `"Model: $Model`" and `"Agent-Id: claude`"; RD exact-head review binds the author model from these trailers.",
    "- One issue -> one non-draft PR targeting main, <500 changed lines, zero human reviewer requests. Never self-approve your own head.",
    "- In the pull request body write exactly: Next step: independent exact-head review. Do not write Do not arm (this head). Real owner holds still stay: do not merge, leave unarmed, deliberately unarmed, intentionally unarmed, needs-owner.",
    "- Never touch held PRs/issues (do-not-merge, needs-owner, needs-canonical-model, Sidekick #14276, UD#15585, UD#15592, UD#15609).",
    "- Clean up your temporary worktree after pushing your PR branch.",
    "",
    "OPERATOR FOCUS:",
    $Focus
)
$promptFile = Join-Path $dir 'prompt.txt'
$logFile = Join-Path $dir 'session.log'
Set-Content -Path $promptFile -Value ($promptLines -join "`r`n") -Encoding ASCII

$runner = Join-Path $dir 'runner.ps1'
$runnerLines = @(
    "param([string]`$RdSessionId)",
    "Set-Location -LiteralPath '$dir'",
    "`$env:RD_SESSION_ID = '$sid'",
    "`$env:PATH = '$FleetGh;$env:APPDATA\npm;$env:USERPROFILE\.local\bin;' + `$env:PATH",
    "Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue",
    "Remove-Item Env:RD_ANTHROPIC_API_KEY -ErrorAction SilentlyContinue",
    "`$env:FLEET_GH_APP = 'claude'",
    "`$env:FLEET_AGENT = 'claude'",
    "`$env:FLEET_AGENT_SESSION = '1'",
    "`$env:GIT_AUTHOR_NAME = 'd-sorgclaudeagent[bot]'",
    "`$env:GIT_COMMITTER_NAME = 'd-sorgclaudeagent[bot]'",
    "`$env:GIT_AUTHOR_EMAIL = '289268093+d-sorgclaudeagent[bot]@users.noreply.github.com'",
    "`$env:GIT_COMMITTER_EMAIL = '289268093+d-sorgclaudeagent[bot]@users.noreply.github.com'",
    ". '$RedactScript'",
    "Set-Location -LiteralPath '$WorkDir'",
    "`$rc = 0",
    "try {",
    "    Get-Content -LiteralPath '$promptFile' -Raw | & '$claudeExe' -p --model '$Model' --effort '$Effort' --append-system-prompt 'No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.' --output-format stream-json --verbose --dangerously-skip-permissions 2>&1 | ForEach-Object { Protect-RdSecrets ([string]`$_) } | Out-File -LiteralPath '$logFile' -Append -Encoding utf8",
    "    `$rc = `$LASTEXITCODE",
    "} catch {",
    "    Add-Content -LiteralPath '$logFile' -Value ('RD_SESSION_EXCEPTION ' + (Protect-RdSecrets `$_.Exception.Message))",
    "    `$rc = 1",
    "} finally {",
    "    `$stoppedUtc = (Get-Date).ToUniversalTime().ToString('o')",
    "    Add-Content -LiteralPath '$logFile' -Value ('RD_SESSION_EXIT code=' + `$rc + ' at ' + `$stoppedUtc)",
    "    foreach (`$jf in @('state.json', 'meta.json')) {",
    "        `$jp = Join-Path '$dir' `$jf",
    "        if (Test-Path -LiteralPath `$jp) {",
    "            try {",
    "                `$obj = Get-Content -LiteralPath `$jp -Raw | ConvertFrom-Json",
    "                `$obj | Add-Member -NotePropertyName status -NotePropertyValue 'exited' -Force",
    "                `$obj | Add-Member -NotePropertyName exit_code -NotePropertyValue `$rc -Force",
    "                `$obj | Add-Member -NotePropertyName stopped_at -NotePropertyValue `$stoppedUtc -Force",
    "                Set-Content -LiteralPath `$jp -Value (`$obj | ConvertTo-Json -Depth 4) -Encoding UTF8",
    "            } catch {}",
    "        }",
    "    }",
    "}"
)
Set-Content -Path $runner -Value ($runnerLines -join "`r`n") -Encoding UTF8

$pwsh = (Get-Command 'powershell.exe').Source
$cmdLine = "`"$pwsh`" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$runner`" -RdSessionId `"$sid`""
$startup = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = [uint16]0 } -ClientOnly
$res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmdLine; CurrentDirectory = $dir; ProcessStartupInformation = $startup }
if ($res.ReturnValue -ne 0 -or -not $res.ProcessId) { throw "Win32_Process.Create failed rv=$($res.ReturnValue)" }
$childPid = [int]$res.ProcessId
Start-Sleep -Milliseconds 300
$p = Get-Process -Id $childPid -ErrorAction SilentlyContinue
$createdUtc = if ($p) { $p.StartTime.ToUniversalTime().ToString('o') } else { (Get-Date).ToUniversalTime().ToString('o') }

$meta = [ordered]@{
    session_id = $sid
    host = $hostLower
    provider = 'claude'
    model = $Model
    effort = $Effort
    reasoning_effort = $Effort
    mode = 'work'
    lane = $Lane
    status = 'running'
    pid = $childPid
    pid_created_at = $createdUtc
    started_at = (Get-Date).ToUniversalTime().ToString('o')
    work_dir = $WorkDir
}
Set-Content -Path (Join-Path $dir 'state.json') -Value ($meta | ConvertTo-Json -Depth 4) -Encoding UTF8
Set-Content -Path (Join-Path $dir 'meta.json') -Value ($meta | ConvertTo-Json -Depth 4) -Encoding UTF8
Write-Output "STARTED session_id=$sid pid=$childPid via=cim provider=claude(sub) model=$Model lane=$Lane log=$logFile"
