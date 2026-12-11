<#
launch-ollama-cloud-lane.ps1 - Launch a headless Ollama Cloud CLI worker lane through
qwen.cmd's OpenAI-compatible transport (OPENAI_BASE_URL=https://ollama.com/v1) billed to
OLLAMA_API_KEY. Never writes secrets to disk; pipes all output through
rd_session_redact.ps1. State lands in ~/.rd-sessions so fleet-cli-session-inventory.ps1
tracks the lane natively (#5027).
#>
param(
    [Parameter(Mandatory = $true)][string]$Lane,
    [Parameter(Mandatory = $true)][string]$Focus,
    [string]$Model = "mimo-v2.6-flash",
    [ValidateSet("plan", "default", "auto-edit", "auto", "yolo")]
    [string]$ApprovalMode = "yolo",
    [string]$WorkDir = "C:\Users\diete\Repositories\Runner_Dashboard",
    [string]$MaxWallTime = "60m",
    [int]$MaxSessionTurns = 160,
    [int]$InactivityGuardSec = 1200
)

# #5098: watchdog wall seconds derived from $MaxWallTime (60m default).
$wallSecs = 3600
if ($MaxWallTime -match '^(\d+)([smh])?$') {
    $val = [int]$Matches[1]
    $unit = if ($Matches[2]) { $Matches[2] } else { 's' }
    $wallSecs = switch ($unit) { 'h' { $val * 3600 } 'm' { $val * 60 } default { $val } }
}
$ErrorActionPreference = 'Stop'

. "$PSScriptRoot\lane-provider-state.ps1"
Stop-LaneIfProviderDown -Provider 'ollama-cloud'

# Cost guardrail: block expensive Ollama Cloud models (Dec 8 17:44 PT directive)
if ($Model -in @('kimi-k2.7-code', 'mimo-v2.6-pro')) {
    throw "BLOCKED: Expensive Ollama Cloud model '$Model' is disabled; use mimo-v2.6-flash, glm-5.3-flash, or deepseek-v4.1-flash."
}

# Fleet cap guardrail: max 2 active Ollama Cloud lanes across the fleet
$activeOllama = @{}
$invSnapshot = if ($env:FLEET_CLI_INVENTORY_SNAPSHOT) { $env:FLEET_CLI_INVENTORY_SNAPSHOT } else { Join-Path $env:USERPROFILE 'OpenBot\Shared\fleet-cli-inventory-last.json' }
if (Test-Path -LiteralPath $invSnapshot) {
    try {
        $snap = Get-Content -LiteralPath $invSnapshot -Raw | ConvertFrom-Json
        foreach ($row in @($snap.active)) {
            if ($row.provider -eq 'ollama-cloud' -and $row.session_id) {
                $activeOllama[[string]$row.session_id] = $true
            }
        }
    } catch {}
}
$localRoot = Join-Path $env:USERPROFILE '.rd-sessions'
if (Test-Path -LiteralPath $localRoot) {
    Get-ChildItem -LiteralPath $localRoot -Directory -ErrorAction SilentlyContinue | ForEach-Object {
        $sf = Join-Path $_.FullName 'state.json'
        if (Test-Path -LiteralPath $sf) {
            try {
                $st = Get-Content -LiteralPath $sf -Raw | ConvertFrom-Json
                if ($st.provider -eq 'ollama-cloud' -and $st.status -eq 'running' -and $st.pid) {
                    if (Get-Process -Id ([int]$st.pid) -ErrorAction SilentlyContinue) {
                        $activeOllama[[string]$st.session_id] = $true
                    }
                }
            } catch {}
        }
    }
}
if ($activeOllama.Count -ge 2) {
    throw "CAP_REACHED: Ollama Cloud fleet cap (2 active lanes max) reached ($($activeOllama.Count) active)."
}

$HostName = $env:COMPUTERNAME.ToLower()
$StateRoot = Join-Path $env:USERPROFILE '.rd-sessions'
if (-not (Test-Path $StateRoot)) { New-Item -ItemType Directory -Path $StateRoot -Force | Out-Null }

$RedactScript = 'C:\Users\diete\.agents\rd-session\rd_session_redact.ps1'
$FleetGh = Join-Path $env:USERPROFILE '.claude\fleet-gh\bin'
if (-not (Test-Path (Join-Path $FleetGh 'gh.cmd'))) { throw "Fleet gh wrapper missing at $FleetGh" }
if (-not (Test-Path $RedactScript)) { throw "Redactor missing at $RedactScript" }

$qwenExe = (Get-Command 'qwen.cmd' -ErrorAction SilentlyContinue).Source
if (-not $qwenExe) {
    $cand = Join-Path $env:APPDATA 'npm\qwen.cmd'
    if (Test-Path $cand) { $qwenExe = $cand } else { throw "qwen.cmd not found" }
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$rand = [Guid]::NewGuid().ToString('N').Substring(0, 4)
$sid = "ollama-cloud-cli-$HostName-$stamp-$rand"
$dir = Join-Path $StateRoot $sid
New-Item -ItemType Directory -Path $dir -Force | Out-Null

$promptLines = @(
    "You are an autonomous headless Ollama Cloud CLI worker lane ($Lane, model $Model) for D-sorganization.",
    "RULES:",
    "- Always use gh (fleet App wrapper; verify gh api user returns HTTP 403). Never use gh-personal or dieterolson.",
    "- Work ONLY in a clean git worktree created from origin/main inside $WorkDir (never touch the main checkout or another session's PRs/worktrees).",
    "- Engineering: TDD (failing test first), Design by Contract, Law of Demeter, DRY. Run pytest/ruff/mypy on touched files before pushing.",
    "- One issue -> one non-draft PR targeting main, zero human reviewer requests. Never self-approve or self-arm a head you changed.",
    "- Never touch held PRs/issues (do-not-merge, needs-owner, needs-canonical-model, Sidekick #14276, RD#2657/#2880, or another session's worktree).",
    "- Clean up your temporary worktree after pushing your PR branch.",
    "- Every commit message must end with the trailer lines `"Model: $Model`" and `"Agent-Id: qwen-ollama-cloud`"; RD exact-head review binds the author model from these trailers.",
    ""
)
$promptLines += @(
    "OPERATOR FOCUS:",
    $Focus
)
$promptFile = Join-Path $dir 'prompt.txt'
$logFile = Join-Path $dir 'session.log'
Set-Content -Path $promptFile -Value ($promptLines -join "`r`n") -Encoding UTF8

$runner = Join-Path $dir 'runner.ps1'
# #5098 inactivity watchdog: poll log growth + tree CPU; on 20m idle or the
# 60m wall cap, taskkill /T the runner's child tree so no orphan holds stdout.
$watchdogFile = Join-Path $dir 'watchdog.ps1'
$watchdogLines = @(
    'param([int]$Seconds, [string]$Sid, [int]$ParentPid, [string]$LogFile, [int]$InactivitySec)',
    '$deadline = (Get-Date).AddSeconds($Seconds)',
    '$lastSize = -1; $lastCpu = -1.0; $idleSince = Get-Date',
    'while ((Get-Date) -lt $deadline) {',
    '    Start-Sleep -Seconds 30',
    '    $size = 0',
    '    if (Test-Path -LiteralPath $LogFile) { $size = (Get-Item -LiteralPath $LogFile).Length }',
    '    $cpu = 0.0',
    '    $ids = @($ParentPid) + @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $ParentPid" -ErrorAction SilentlyContinue | Where-Object { $_.ProcessId -ne $PID } | ForEach-Object { [int]$_.ProcessId })',
    '    foreach ($id in $ids) { $pr = Get-Process -Id $id -ErrorAction SilentlyContinue; if ($pr -and $pr.CPU) { $cpu += $pr.CPU } }',
    '    if ($size -ne $lastSize -or $cpu -ne $lastCpu) { $lastSize = $size; $lastCpu = $cpu; $idleSince = Get-Date }',
    '    elseif ($InactivitySec -gt 0 -and ((Get-Date) - $idleSince).TotalSeconds -ge $InactivitySec) { break }',
    '}',
    "`$targets = Get-CimInstance Win32_Process -Filter `"ParentProcessId = `$ParentPid`" -ErrorAction SilentlyContinue | Where-Object { `$_.ProcessId -ne `$PID }",
    "foreach (`$proc in `$targets) { & taskkill.exe /PID `$proc.ProcessId /T /F 2>&1 | Out-Null; Stop-Process -Id `$proc.ProcessId -Force -ErrorAction SilentlyContinue }"
)
Set-Content -Path $watchdogFile -Value ($watchdogLines -join "`r`n") -Encoding UTF8

# Ollama Cloud speaks the OpenAI wire protocol, so the lane runs qwen.cmd with
# --auth-type openai against https://ollama.com/v1. #5098 restores --yolo for
# this unattended lane (reversing the #4967 removal here only); the excluded
# tools survive every approval mode, so a one-shot lane can never schedule
# wake-ups, outlive its session, or message other sessions. The identity
# preflight in the runner still fails closed (exit 5) before the lane starts.
# -ApprovalMode stays live (#5140 review): yolo emits --yolo, any other mode
# reaches the CLI as --approval-mode '<mode>' instead of being silently ignored.
$approvalFlag = if ($ApprovalMode -eq 'yolo') { '--yolo' } else { "--approval-mode '$ApprovalMode'" }
$runnerLines = @(
    "param([string]`$RdSessionId)",
    "Set-Location -LiteralPath '$dir'",
    "`$env:RD_SESSION_ID = '$sid'",
    "`$env:PATH = '$FleetGh;$env:APPDATA\npm;$env:USERPROFILE\.local\bin;' + `$env:PATH",
    "`$ollamaKey = `$env:OLLAMA_API_KEY",
    "if (-not `$ollamaKey) { `$ollamaKey = [Environment]::GetEnvironmentVariable('OLLAMA_API_KEY','User') }",
    "if (-not `$ollamaKey) { `$ollamaKey = [Environment]::GetEnvironmentVariable('OLLAMA_API_KEY','Machine') }",
    "if (-not `$ollamaKey) { `$vf = Join-Path `$env:APPDATA 'OpenBot\agent-api-keys\.vault\agent-481d806a-1243-48f4-bb24-0294defa59d3\OLLAMA_API_KEY'; if (Test-Path -LiteralPath `$vf) { `$ollamaKey = (Get-Content -LiteralPath `$vf -Raw).Trim() } }",
    "if (-not `$ollamaKey) { `$vf = Join-Path `$env:APPDATA 'OpenBot\agent-api-keys\.vault\agent-3818dec8-2a69-4cbe-8b82-981fdb9798cf\OLLAMA_API_KEY'; if (Test-Path -LiteralPath `$vf) { `$ollamaKey = (Get-Content -LiteralPath `$vf -Raw).Trim() } }",
    "if (-not `$ollamaKey) { Set-Content -LiteralPath '$logFile' -Value ('OLLAMA_API_KEY_MISSING at ' + (Get-Date -Format o)); exit 5 }",
    "`$env:OPENAI_BASE_URL = 'https://ollama.com/v1'",
    "`$env:OPENAI_API_KEY = `$ollamaKey",
    "`$env:OLLAMA_API_KEY = `$ollamaKey",
    "`$env:FLEET_GH_APP = 'codex'",
    "`$env:FLEET_GH_REQUIRE_APP = '1'",
    "`$env:FLEET_AGENT = 'ollama-cloud'",
    "`$env:FLEET_AGENT_SESSION = '1'",
    "`$env:GIT_AUTHOR_NAME = 'd-sorgcodexagent[bot]'",
    "`$env:GIT_COMMITTER_NAME = 'd-sorgcodexagent[bot]'",
    "`$env:GIT_AUTHOR_EMAIL = '289268460+d-sorgcodexagent[bot]@users.noreply.github.com'",
    "`$env:GIT_COMMITTER_EMAIL = '289268460+d-sorgcodexagent[bot]@users.noreply.github.com'",
    ". '$RedactScript'",
    "`$idOut = (& cmd.exe /c 'gh api user 2>&1' | Out-String)",
    "if (`$idOut -notmatch 'Resource not accessible by integration') { Set-Content -LiteralPath '$logFile' -Value ('IDENTITY_PREFLIGHT_FAILED at ' + (Get-Date -Format o)); exit 5 }",
    "`$watchdog = `$null",
    "if ($wallSecs -gt 0) {",
    "    `$watchdog = Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-WindowStyle', 'Hidden', '-File', '$watchdogFile', '-Seconds', '$wallSecs', '-Sid', '$sid', '-ParentPid', `$PID, '-LogFile', '$logFile', '-InactivitySec', '$InactivityGuardSec') -PassThru -WindowStyle Hidden",
    "}",
    "`$rc = 0",
    "try {",
    "    `$nodeCmd = Get-Command 'node.exe' -ErrorAction SilentlyContinue",
    "    `$qwenEntry = Join-Path `$env:APPDATA 'npm\node_modules\@qwen-code\qwen-code\cli-entry.js'",
    "    if (`$nodeCmd -and (Test-Path -LiteralPath `$qwenEntry)) {",
    "        Get-Content -LiteralPath '$promptFile' -Raw | & `$nodeCmd.Source `$qwenEntry --auth-type openai $approvalFlag --exclude-tools 'cron_create,loop_wakeup,send_message' --output-format stream-json --model '$Model' --max-wall-time '$MaxWallTime' --max-session-turns $MaxSessionTurns --append-system-prompt 'No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.' -p 2>&1 | ForEach-Object { Protect-RdSecrets ([string]`$_) } | Out-File -LiteralPath '$logFile' -Append -Encoding utf8",
    "    } else {",
    "        Get-Content -LiteralPath '$promptFile' -Raw | & '$qwenExe' --auth-type openai $approvalFlag --exclude-tools 'cron_create,loop_wakeup,send_message' --output-format stream-json --model '$Model' --max-wall-time '$MaxWallTime' --max-session-turns $MaxSessionTurns --append-system-prompt 'No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.' -p 2>&1 | ForEach-Object { Protect-RdSecrets ([string]`$_) } | Out-File -LiteralPath '$logFile' -Append -Encoding utf8",
    "    }",
    "    `$rc = `$LASTEXITCODE",
    "} catch {",
    "    Add-Content -LiteralPath '$logFile' -Value ('RD_SESSION_EXCEPTION ' + (Protect-RdSecrets `$_.Exception.Message))",
    "    `$rc = 1",
    "} finally {",
    "    if (`$watchdog -and -not `$watchdog.HasExited) { try { Stop-Process -Id `$watchdog.Id -Force -ErrorAction SilentlyContinue } catch {} }",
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
    provider = 'ollama-cloud'
    model = $Model
    approval_mode = $ApprovalMode
    mode = 'work'
    lane = $Lane
    status = 'running'
    pid = $pidVal
    pid_created_at = $createdUtc
    started_at = (Get-Date).ToUniversalTime().ToString('o')
    work_dir = $WorkDir
    inactivity_guard_sec = $InactivityGuardSec
}
Set-Content -Path (Join-Path $dir 'state.json') -Value ($meta | ConvertTo-Json -Depth 4) -Encoding UTF8
Set-Content -Path (Join-Path $dir 'meta.json') -Value ($meta | ConvertTo-Json -Depth 4) -Encoding UTF8
Write-Output "STARTED session_id=$sid pid=$pidVal via=cim provider=ollama-cloud model=$Model lane=$Lane log=$logFile"
