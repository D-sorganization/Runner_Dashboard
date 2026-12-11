<#
launch-subq-lane.ps1 - Launch a bounded headless SubQ (subq-savant-1.4) coding lane
via detached hidden PowerShell + node/qwen OpenAI-compatible transport. Reads SUBQ_API_KEY
from the vault inside the runner, never logs secrets, enforces fleet gh App preflight,
and pipes output through rd_session_redact.ps1 (#5057).
#>
param(
    [Parameter(Mandatory = $true)][string]$Lane,
    [Parameter(Mandatory = $true)][string]$Focus,
    [string]$Model = "subq-savant-1.4",
    [string]$WorkDir = "C:\Users\diete\Repositories\Runner_Dashboard",
    [string]$MaxWallTime = "60m",
    [int]$MaxSessionTurns = 160,
    [int]$InactivityGuardSec = 1200
)
$ErrorActionPreference = 'Stop'

. "$PSScriptRoot\lane-provider-state.ps1"
Stop-LaneIfProviderDown -Provider 'subq'

# Enforce >= 3600s (60m) wall-time floor to prevent premature exit 55 aborts (#5098)
$wallSecs = 3600
if ($MaxWallTime -match '^(\d+)([smh])?$') {
    $val = [int]$Matches[1]
    $unit = if ($Matches[2]) { $Matches[2] } else { 's' }
    $secs = switch ($unit) { 'h' { $val * 3600 } 'm' { $val * 60 } default { $val } }
    if ($secs -lt 3600) { $MaxWallTime = '60m'; $secs = 3600 }
    $wallSecs = $secs
}
if ($MaxSessionTurns -lt 160) { $MaxSessionTurns = 160 }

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
$sid = "subq-cli-$HostName-$stamp-$rand"
$dir = Join-Path $StateRoot $sid
New-Item -ItemType Directory -Path $dir -Force | Out-Null

$promptFile = Join-Path $dir 'prompt.txt'
$logFile = Join-Path $dir 'session.log'
$trailerRule = "Every commit message must end with the trailer lines `"Model: $Model`" and `"Agent-Id: subq`"; RD exact-head review binds the author model from these trailers."
Set-Content -Path $promptFile -Value ($trailerRule + "`n`n" + $Focus) -Encoding UTF8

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

$runner = Join-Path $dir 'runner.ps1'
$runnerLines = @(
    "param([string]`$RdSessionId)",
    "Set-Location -LiteralPath '$WorkDir'",
    "`$env:RD_SESSION_ID = '$sid'",
    "`$env:PATH = '$FleetGh;$env:APPDATA\npm;$env:USERPROFILE\.local\bin;' + `$env:PATH",
    "`$vaultPath = Join-Path `$env:APPDATA 'OpenBot\agent-api-keys\.vault\agent-481d806a-1243-48f4-bb24-0294defa59d3\SUBQ_API_KEY'",
    "if (-not (Test-Path -LiteralPath `$vaultPath)) { Set-Content -LiteralPath '$logFile' -Value ('SUBQ_API_KEY_MISSING at ' + (Get-Date -Format o)); exit 5 }",
    "`$env:OPENAI_BASE_URL = 'https://api.subq.ai/v1'",
    "`$env:OPENAI_API_KEY = (Get-Content -LiteralPath `$vaultPath -Raw).Trim()",
    "`$env:SUBQ_API_KEY = `$env:OPENAI_API_KEY",
    "`$env:FLEET_GH_APP = 'codex'",
    "`$env:FLEET_GH_REQUIRE_APP = '1'",
    "`$env:FLEET_AGENT = 'subq'",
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
    "        Get-Content -LiteralPath '$promptFile' -Raw | & `$nodeCmd.Source `$qwenEntry --auth-type openai --yolo --output-format stream-json --model '$Model' --max-wall-time '$MaxWallTime' --max-session-turns $MaxSessionTurns --append-system-prompt 'No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.' -p 2>&1 | ForEach-Object { Protect-RdSecrets ([string]`$_) } | Out-File -LiteralPath '$logFile' -Append -Encoding utf8",
    "    } else {",
    "        Get-Content -LiteralPath '$promptFile' -Raw | & '$qwenExe' --auth-type openai --yolo --output-format stream-json --model '$Model' --max-wall-time '$MaxWallTime' --max-session-turns $MaxSessionTurns --append-system-prompt 'No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.' -p 2>&1 | ForEach-Object { Protect-RdSecrets ([string]`$_) } | Out-File -LiteralPath '$logFile' -Append -Encoding utf8",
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
    session_id     = $sid
    host           = $HostName
    provider       = 'subq'
    model          = $Model
    mode           = 'work'
    lane           = $Lane
    focus          = $Focus
    status         = 'running'
    pid            = $pidVal
    pid_created_at = $createdUtc
    started_at     = (Get-Date).ToUniversalTime().ToString('o')
    work_dir       = $WorkDir
    inactivity_guard_sec = $InactivityGuardSec
}
Set-Content -Path (Join-Path $dir 'state.json') -Value ($meta | ConvertTo-Json -Depth 4) -Encoding UTF8
Set-Content -Path (Join-Path $dir 'meta.json') -Value ($meta | ConvertTo-Json -Depth 4) -Encoding UTF8
Write-Output "STARTED session_id=$sid pid=$pidVal via=cim provider=subq model=$Model lane=$Lane log=$logFile"
