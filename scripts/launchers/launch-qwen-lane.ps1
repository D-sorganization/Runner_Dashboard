<#
launch-qwen-lane.ps1 - Launch a headless Qwen CLI (qwen3.8-flash) worker lane billed to
QWENCLOUD_TOKEN_PLAN_API_KEY. Never writes secrets to disk; pipes all output through
rd_session_redact.ps1. Tracked natively by fleet-cli-inventory.ps1.
#>
param(
    [Parameter(Mandatory = $true)][string]$Lane,
    [Parameter(Mandatory = $true)][string]$Focus,
    [string]$Model = "qwen3.8-flash",
    [ValidateSet("plan", "default", "auto-edit", "auto", "yolo")]
    [string]$ApprovalMode = "auto",
    [string]$WorkDir = "C:\Users\diete\Documents\GitHub\UpstreamDrift",
    [ValidateSet("tdd-implement", "exact-head-review", "pr-fix-rebase", "visual-qc-gate")]
    [string]$Role = "tdd-implement",
    [switch]$ValidateConfig
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\lane-exit-codes.ps1"

$RedactScript = 'C:\Users\diete\.agents\rd-session\rd_session_redact.ps1'
$FleetGh = Join-Path $env:USERPROFILE '.claude\fleet-gh\bin'

if ($ValidateConfig) {
    $cfgValid = $false
    Test-LaneLauncherConfig -LauncherName 'qwen' -FleetGhDir $FleetGh `
        -RedactScript $RedactScript -CliCommandName 'qwen.cmd' `
        -CliFallbackPath (Join-Path $env:APPDATA 'npm\qwen.cmd') `
        -WorkDir $WorkDir -Model $Model -Valid ([ref]$cfgValid)
    if ($cfgValid) { exit $LANE_EXIT_OK } else { exit $LANE_EXIT_CONFIG_INVALID }
}

. "$PSScriptRoot\lane-provider-state.ps1"
Stop-LaneIfProviderDown -Provider 'qwen'

$HostName = $env:COMPUTERNAME.ToLower()
$StateRoot = Join-Path $env:USERPROFILE '.rd-sessions'
if (-not (Test-Path $StateRoot)) { New-Item -ItemType Directory -Path $StateRoot -Force | Out-Null }

if (-not (Test-Path (Join-Path $FleetGh 'gh.cmd'))) { throw "Fleet gh wrapper missing at $FleetGh" }
if (-not (Test-Path $RedactScript)) { throw "Redactor missing at $RedactScript" }

$qwenExe = (Get-Command 'qwen.cmd' -ErrorAction SilentlyContinue).Source
if (-not $qwenExe) {
    $cand = Join-Path $env:APPDATA 'npm\qwen.cmd'
    if (Test-Path $cand) { $qwenExe = $cand } else { throw "qwen.cmd not found" }
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$rand = [Guid]::NewGuid().ToString('N').Substring(0, 4)
$sid = "qwen-cli-$HostName-$stamp-$rand"
$dir = Join-Path $StateRoot $sid
New-Item -ItemType Directory -Path $dir -Force | Out-Null

$promptLines = @(
    "You are an autonomous headless Qwen CLI worker lane ($Lane, model $Model) for D-sorganization.",
    "RULES:",
    "- Always use gh (fleet App wrapper; verify gh api user returns HTTP 403). Never use gh-personal or dieterolson.",
    "- Work ONLY in a clean git worktree created from origin/main inside $WorkDir (never touch main checkout or PRs/worktrees pr-10507/pr-10633).",
    "- Engineering: TDD (failing test first), Design by Contract, Law of Demeter, DRY. Run pytest/ruff/mypy on touched files before pushing.",
    "- Every commit message must end with the trailer lines `"Model: $Model`" and `"Agent-Id: qwen`"; RD exact-head review binds the author model from these trailers.",
    "- One issue -> one non-draft PR targeting main, <500 changed lines, zero human reviewer requests. Never self-approve your own head; leave independent review for another provider (e.g. Claude/Grok/DeepSeek).",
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
    "`$qKey = `$env:QWENCLOUD_TOKEN_PLAN_API_KEY",
    "if (-not `$qKey) { `$qKey = [Environment]::GetEnvironmentVariable('QWENCLOUD_TOKEN_PLAN_API_KEY','User') }",
    "if (-not `$qKey) { `$qKey = [Environment]::GetEnvironmentVariable('QWENCLOUD_TOKEN_PLAN_API_KEY','Machine') }",
    "if (-not `$qKey) { `$vf = Join-Path `$env:APPDATA 'OpenBot\agent-api-keys\.vault\agent-481d806a-1243-48f4-bb24-0294defa59d3\QWENCLOUD_TOKEN_PLAN_API_KEY'; if (Test-Path -LiteralPath `$vf) { `$qKey = (Get-Content -LiteralPath `$vf -Raw).Trim() } }",
    "if (-not `$qKey) { Set-Content -LiteralPath '$logFile' -Value ('QWENCLOUD_TOKEN_PLAN_API_KEY_MISSING at ' + (Get-Date -Format o)); exit $LANE_EXIT_CREDENTIAL_MISSING }",
    "`$env:OPENAI_BASE_URL = 'https://token-plan.maas.qwencloudapi.com/compatible-mode/v1'",
    "`$env:OPENAI_API_KEY = `$qKey",
    "`$env:FLEET_GH_APP = 'codex'",
    "`$env:FLEET_AGENT = 'qwen'",
    "`$env:FLEET_AGENT_SESSION = '1'",
    "`$env:GIT_AUTHOR_NAME = 'd-sorgcodexagent[bot]'",
    "`$env:GIT_COMMITTER_NAME = 'd-sorgcodexagent[bot]'",
    "`$env:GIT_AUTHOR_EMAIL = '289268460+d-sorgcodexagent[bot]@users.noreply.github.com'",
    "`$env:GIT_COMMITTER_EMAIL = '289268460+d-sorgcodexagent[bot]@users.noreply.github.com'",
    ". '$RedactScript'",
    "Set-Location -LiteralPath '$WorkDir'",
    "`$rc = 0",
    "try {",
    "    Get-Content -LiteralPath '$promptFile' -Raw | & '$qwenExe' --auth-type openai --approval-mode '$ApprovalMode' --exclude-tools 'cron_create,loop_wakeup,send_message' --output-format stream-json --model '$Model' --append-system-prompt 'No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.' -p 2>&1 | ForEach-Object { Protect-RdSecrets ([string]`$_) } | Out-File -LiteralPath '$logFile' -Append -Encoding utf8",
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
$createdUtc = (Get-Process -Id $pidVal -ErrorAction SilentlyContinue).StartTime.ToUniversalTime().ToString('o')

$meta = [ordered]@{
    session_id = $sid
    host = $HostName
    provider = 'qwen'
    model = $Model
    approval_mode = $ApprovalMode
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
Write-Output "STARTED session_id=$sid pid=$pidVal via=cim provider=qwen model=$Model lane=$Lane log=$logFile"
