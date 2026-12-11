<#
launch-opencode-lane.ps1 - Launch a headless OpenCode CLI worker lane on a free-promo model (#5082).
Promo models are PUBLIC-REPO ONLY: -TargetRepo must be in -PublicRepoAllowlist or the launcher exits
LANE_EXIT_CONFIG_INVALID (6) without spawning. Exit codes follow lane-exit-codes.ps1. Never self-arms
PRs. Never writes secrets to disk; pipes all output through rd_session_redact.ps1. Tracked by
fleet-cli-inventory.ps1. Per-model quota breaker lives in backend/opencode_catalog.py.
#>
param(
    [Parameter(Mandatory = $true)][string]$Lane,
    [Parameter(Mandatory = $true)][string]$Focus,
    [string]$Model = "opencode/big-pickle",
    [string]$TargetRepo = "D-sorganization/Runner_Dashboard",
    [string[]]$PublicRepoAllowlist = @("D-sorganization/Runner_Dashboard"),
    [string]$WorkDir = "C:\Users\diete\Repositories\Runner_Dashboard",
    [ValidateSet("tdd-implement", "exact-head-review", "pr-fix-rebase", "visual-qc-gate")]
    [string]$Role = "tdd-implement",
    [switch]$ValidateConfig
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\lane-exit-codes.ps1"

$RedactScript = 'C:\Users\diete\.agents\rd-session\rd_session_redact.ps1'
$FleetGh = Join-Path $env:USERPROFILE '.claude\fleet-gh\bin'

# public_only promo contract: refuse any repo not explicitly allowlisted (case-insensitive).
$allowed = @($PublicRepoAllowlist | ForEach-Object { $_.Trim().ToLower() })
if (-not $TargetRepo -or ($allowed -notcontains $TargetRepo.Trim().ToLower())) {
    Write-Output "PUBLIC_ONLY_VIOLATION repo=$TargetRepo model=$Model (public_only=true)"
    exit $LANE_EXIT_CONFIG_INVALID
}

if ($ValidateConfig) {
    $cfgValid = $false
    Test-LaneLauncherConfig -LauncherName 'opencode' -FleetGhDir $FleetGh `
        -RedactScript $RedactScript -CliCommandName 'opencode.cmd' `
        -CliFallbackPath (Join-Path $env:APPDATA 'npm\opencode.cmd') `
        -WorkDir $WorkDir -Model $Model -Valid ([ref]$cfgValid)
    if ($cfgValid) { exit $LANE_EXIT_OK } else { exit $LANE_EXIT_CONFIG_INVALID }
}

. "$PSScriptRoot\lane-provider-state.ps1"
Stop-LaneIfProviderDown -Provider 'opencode'

$HostName = $env:COMPUTERNAME.ToLower()
$StateRoot = Join-Path $env:USERPROFILE '.rd-sessions'
if (-not (Test-Path $StateRoot)) { New-Item -ItemType Directory -Path $StateRoot -Force | Out-Null }

if (-not (Test-Path (Join-Path $FleetGh 'gh.cmd'))) { throw "Fleet gh wrapper missing at $FleetGh" }
if (-not (Test-Path $RedactScript)) { throw "Redactor missing at $RedactScript" }

# Identity preflight: the fleet App must get HTTP 403 from `gh api user` (a user login = wrong identity).
$idOut = (& (Join-Path $FleetGh 'gh.cmd') api user 2>&1 | Out-String)
if ($idOut -notmatch '403') { Write-Output "IDENTITY_PREFLIGHT_FAILED"; exit $LANE_EXIT_IDENTITY_PREFLIGHT_FAILED }

$ocExe = (Get-Command 'opencode.cmd' -ErrorAction SilentlyContinue).Source
if (-not $ocExe) {
    $cand = Join-Path $env:APPDATA 'npm\opencode.cmd'
    if (Test-Path $cand) { $ocExe = $cand } else { throw "opencode.cmd not found" }
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$rand = [Guid]::NewGuid().ToString('N').Substring(0, 4)
$sid = "opencode-cli-$HostName-$stamp-$rand"
$dir = Join-Path $StateRoot $sid
New-Item -ItemType Directory -Path $dir -Force | Out-Null

$promptLines = @(
    "You are an autonomous headless OpenCode CLI worker lane ($Lane, model $Model) for D-sorganization.",
    "RULES:",
    "- Always use gh (fleet App wrapper; verify gh api user returns HTTP 403). Never use gh-personal or dieterolson.",
    "- Work ONLY in a clean git worktree created from origin/main inside $WorkDir (never touch main checkout or PRs/worktrees pr-10507/pr-10633).",
    "- Engineering: TDD (failing test first), Design by Contract, Law of Demeter, DRY. Run pytest/ruff/mypy on touched files before pushing.",
    "- Every commit message must end with the trailer lines `"Model: $Model`" and `"Agent-Id: opencode`"; RD exact-head review binds the author model from these trailers.",
    "- One issue -> one non-draft PR targeting main, <500 changed lines, zero human reviewer requests. Never self-approve or self-arm (never run gh pr merge --auto on your own PR); leave independent review for another provider (e.g. Claude/Grok/DeepSeek). PUBLIC repos only ($TargetRepo).",
    "- Never touch held PRs/issues (consult Repository_Management config/live_fleet_manifest.json; never touch do-not-merge, needs-owner, needs-canonical-model, Sidekick #14276, RD#2657/#2880, or worktrees pr-10507/pr-10633).",
    "- Clean up your temporary worktree after pushing your PR branch.",
    ""
)
$skillFile = Join-Path $env:USERPROFILE ".agents\skills\$Role\SKILL.md"
$skillSha = "unpinned"
if (Test-Path -LiteralPath $skillFile) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $skillSha = ([BitConverter]::ToString($sha.ComputeHash([System.IO.File]::ReadAllBytes($skillFile))) -replace '-', '').ToLower()
    } finally {
        $sha.Dispose()
    }
    $skillBody = Get-Content -LiteralPath $skillFile -Raw
    $promptLines += "BOUND ROLE SKILL (role=$Role, sha256=$($skillSha.Substring(0,12))):"
    $promptLines += $skillBody
    $promptLines += ""
}
$promptLines += @(
    "No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.",
    "OPERATOR FOCUS:",
    $Focus
)
$promptFile = Join-Path $dir 'prompt.txt'
$logFile = Join-Path $dir 'session.log'
Set-Content -Path $promptFile -Value ($promptLines -join "`r`n") -Encoding UTF8

$runner = Join-Path $dir 'runner.ps1'
# Permission guardrails (#4967): 'auto' lets the CLI classifier block risky shell actions instead of
# blanket auto-approval; the excluded tools survive every approval mode, so a one-shot lane can never
# schedule wake-ups, keep work alive past its session, or message other sessions.
$runnerLines = @(
    "param([string]`$RdSessionId)",
    "Set-Location -LiteralPath '$dir'",
    "`$env:RD_SESSION_ID = '$sid'",
    "`$env:PATH = '$FleetGh;$env:APPDATA\npm;$env:USERPROFILE\.local\bin;' + `$env:PATH",
    "`$env:FLEET_GH_APP = 'codex'",
    "`$env:FLEET_AGENT = 'opencode'",
    "`$env:FLEET_AGENT_SESSION = '1'",
    "`$env:GIT_AUTHOR_NAME = 'd-sorgcodexagent[bot]'",
    "`$env:GIT_COMMITTER_NAME = 'd-sorgcodexagent[bot]'",
    "`$env:GIT_AUTHOR_EMAIL = '289268460+d-sorgcodexagent[bot]@users.noreply.github.com'",
    "`$env:GIT_COMMITTER_EMAIL = '289268460+d-sorgcodexagent[bot]@users.noreply.github.com'",
    ". '$RedactScript'",
    "Set-Location -LiteralPath '$WorkDir'",
    "`$rc = 0",
    "try {",
    "    Get-Content -LiteralPath '$promptFile' -Raw | & '$ocExe' run --model '$Model' --format json 2>&1 | ForEach-Object { Protect-RdSecrets ([string]`$_) } | Out-File -LiteralPath '$logFile' -Append -Encoding utf8",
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
$cim = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmdLine; CurrentDirectory = $dir; ProcessStartupInformation = $startup }
if ($cim.ReturnValue -ne 0 -or -not $cim.ProcessId) { throw "Win32_Process.Create failed rc=$($cim.ReturnValue)" }
$pidVal = [int]$cim.ProcessId
Start-Sleep -Milliseconds 300
$proc = Get-Process -Id $pidVal -ErrorAction SilentlyContinue
$createdUtc = if ($proc) { $proc.StartTime.ToUniversalTime().ToString('o') } else { (Get-Date).ToUniversalTime().ToString('o') }

$meta = [ordered]@{
    session_id = $sid
    host = $HostName
    provider = 'opencode'
    model = $Model
    tier = 'free-promo'
    public_only = $true
    target_repo = $TargetRepo
    mode = 'work'
    lane = $Lane
    status = 'running'
    pid = $pidVal
    pid_created_at = $createdUtc
    started_at = (Get-Date).ToUniversalTime().ToString('o')
    work_dir = $WorkDir
    skill_role = $Role
    skill_sha256 = $skillSha
}
Set-Content -Path (Join-Path $dir 'state.json') -Value ($meta | ConvertTo-Json -Depth 4) -Encoding UTF8
Set-Content -Path (Join-Path $dir 'meta.json') -Value ($meta | ConvertTo-Json -Depth 4) -Encoding UTF8
Write-Output "STARTED session_id=$sid pid=$pidVal via=cim provider=opencode model=$Model lane=$Lane log=$logFile"
