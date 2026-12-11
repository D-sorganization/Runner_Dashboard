<#
launch-muse-lane.ps1 - Launch a bounded headless Muse Code CLI lane via `muse exec`
(--json --provider meta --model <id> --reasoning-effort <effort> --workspace <path>
--prompt-file <path> --user-input-auto-resolve --yolo). Resolves muse.exe from
Programs\muse, ~/.local\bin, PATH, or OpenBot provider-runtimes; requires Muse auth
(`muse login` device-code OAuth stored at ~/.config\muse\auth.json, or META_API_KEY);
enforces the fleet gh App identity preflight (gh api user must return HTTP 403);
applies a wall-time watchdog cap; pipes all output through rd_session_redact.ps1;
and writes state.json/meta.json under ~/.rd-sessions so
fleet-cli-session-inventory.ps1 tracks the muse-cli-* lane natively (#5033).
#>
param(
    [Parameter(Mandatory = $true)][string]$Lane,
    [Parameter(Mandatory = $true)][string]$Focus,
    [string]$Model = "muse-ember-1.1",
    [ValidateSet("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")]
    [string]$ReasoningEffort = "medium",
    [string]$WorkDir = "C:\Users\diete\Repositories\Runner_Dashboard",
    [int]$MaxWallTimeSec = 3600,
    [int]$InactivityGuardSec = 1200,
    [int]$MaxModelSteps = 0
)
$ErrorActionPreference = 'Stop'

. "$PSScriptRoot\lane-provider-state.ps1"
Stop-LaneIfProviderDown -Provider 'muse'

# Cost & privacy guardrails: strictly enforce muse-ember (never muse-wonder or contributor)
if ($Model -match 'contributor') {
    throw "BLOCKED: Muse Contributor Mode ($Model) is forbidden on fleet/private repos."
}
if ($Model -match 'wonder' -or $Model -notmatch '^muse-ember') {
    throw "BLOCKED: Muse Code lanes must strictly use muse-ember (got '$Model'; muse-wonder is disabled per Dec 8 17:44 PT directive)."
}

# Fleet cap guardrail: max 1 active Muse Code lane across the fleet
$activeMuse = @{}
$invSnapshot = if ($env:FLEET_CLI_INVENTORY_SNAPSHOT) { $env:FLEET_CLI_INVENTORY_SNAPSHOT } else { Join-Path $env:USERPROFILE 'OpenBot\Shared\fleet-cli-inventory-last.json' }
if (Test-Path -LiteralPath $invSnapshot) {
    try {
        $snap = Get-Content -LiteralPath $invSnapshot -Raw | ConvertFrom-Json
        foreach ($row in @($snap.active)) {
            if ($row.provider -eq 'muse' -and $row.session_id) {
                $activeMuse[[string]$row.session_id] = $true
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
                if ($st.provider -eq 'muse' -and $st.status -eq 'running' -and $st.pid) {
                    if (Get-Process -Id ([int]$st.pid) -ErrorAction SilentlyContinue) {
                        $activeMuse[[string]$st.session_id] = $true
                    }
                }
            } catch {}
        }
    }
}
if ($activeMuse.Count -ge 1) {
    throw "CAP_REACHED: Muse Code fleet cap (1 active lane max) reached ($($activeMuse.Count) active)."
}

$HostName = $env:COMPUTERNAME.ToLower()
$StateRoot = Join-Path $env:USERPROFILE '.rd-sessions'
if (-not (Test-Path $StateRoot)) { New-Item -ItemType Directory -Path $StateRoot -Force | Out-Null }

$RedactScript = 'C:\Users\diete\.agents\rd-session\rd_session_redact.ps1'
$FleetGh = Join-Path $env:USERPROFILE '.claude\fleet-gh\bin'
if (-not (Test-Path (Join-Path $FleetGh 'gh.cmd'))) { throw "Fleet gh wrapper missing at $FleetGh" }
if (-not (Test-Path $RedactScript)) { throw "Redactor missing at $RedactScript" }

$museCandidates = @(
    (Join-Path $env:LOCALAPPDATA 'Programs\muse\muse.exe'),
    (Join-Path $env:USERPROFILE '.local\bin\muse.exe'),
    (Join-Path $env:LOCALAPPDATA 'Programs\muse\muse.cmd'),
    (Join-Path $env:USERPROFILE '.local\bin\muse.cmd')
)
$museExe = $museCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $museExe) {
    $cmd = Get-Command muse -ErrorAction SilentlyContinue
    if ($cmd) { $museExe = $cmd.Source }
}
if (-not $museExe) {
    $rtRoot = Join-Path $env:APPDATA 'OpenBot\provider-runtimes\muse\win32-x64'
    if (Test-Path -LiteralPath $rtRoot) {
        $rtBin = Get-ChildItem -LiteralPath $rtRoot -Recurse -Filter 'muse.exe' -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
        if ($rtBin) { $museExe = $rtBin.FullName }
    }
}
if (-not $museExe) { throw "muse CLI not found in Programs\muse, .local\bin, PATH, or OpenBot provider-runtimes" }

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$rand = [Guid]::NewGuid().ToString('N').Substring(0, 4)
$sid = "muse-cli-$HostName-$stamp-$rand"
$dir = Join-Path $StateRoot $sid
New-Item -ItemType Directory -Path $dir -Force | Out-Null

$promptLines = @(
    "You are an autonomous headless Muse Code CLI worker lane ($Lane, model $Model, effort $ReasoningEffort) for D-sorganization.",
    "RULES:",
    "- Always use gh (fleet App wrapper; verify gh api user returns HTTP 403). Never use gh-personal or dieterolson.",
    "- Work ONLY in a clean git worktree created from origin/main inside $WorkDir (never touch the main checkout or another session's PRs/worktrees).",
    "- Engineering: TDD (failing test first), Design by Contract, Law of Demeter, DRY. Run pytest/ruff/mypy on touched files before pushing.",
    "- One issue -> one non-draft PR targeting main, zero human reviewer requests. Never self-approve or self-arm a head you changed.",
    "- Never touch held PRs/issues (do-not-merge, needs-owner, needs-canonical-model, Sidekick #14276, RD#2657/#2880, or another session's worktree).",
    "- No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.",
    "- Every commit message must end with the trailer lines `"Model: $Model`" and `"Agent-Id: muse`"; RD exact-head review binds the author model from these trailers.",
    "",
    "OPERATOR FOCUS:",
    $Focus
)
$promptFile = Join-Path $dir 'prompt.txt'
$logFile = Join-Path $dir 'session.log'
Set-Content -Path $promptFile -Value ($promptLines -join "`r`n") -Encoding UTF8

$watchdogFile = Join-Path $dir 'watchdog.ps1'
$watchdogLines = @(
    'param([int]$Seconds, [string]$Sid, [int]$ParentPid, [string]$LogFile, [int]$InactivitySec)',
    # #5098: poll instead of sleeping blindly to the 60m wall cap. A lane whose
    # log grows (or whose tree burns CPU) is actively coding and survives; only
    # zero log growth + idle CPU for $InactivitySec (20m) trips the tree-kill.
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
    # #5098: Stop-Process on muse* left grandchildren (git, pytest, node helpers)
    # holding the runner's stdout pipe open. Collect the roots, then taskkill /T
    # so the whole tree dies with the wall-time cap. The watchdog excludes itself
    # because its own parent is $ParentPid.
    "`$targets = @(); `$targets += Get-CimInstance Win32_Process -Filter `"Name LIKE 'muse%'`" -ErrorAction SilentlyContinue | Where-Object { `$_.CommandLine -like `"*`$Sid*`" -or `$_.ParentProcessId -eq `$ParentPid }",
    "`$targets += Get-CimInstance Win32_Process -Filter `"ParentProcessId = `$ParentPid`" -ErrorAction SilentlyContinue | Where-Object { `$_.ProcessId -ne `$PID }",
    "foreach (`$proc in `$targets) { & taskkill.exe /PID `$proc.ProcessId /T /F 2>&1 | Out-Null; Stop-Process -Id `$proc.ProcessId -Force -ErrorAction SilentlyContinue }"
)
Set-Content -Path $watchdogFile -Value ($watchdogLines -join "`r`n") -Encoding UTF8

$runner = Join-Path $dir 'runner.ps1'
$runnerLines = @(
    "param([string]`$RdSessionId)",
    "Set-Location -LiteralPath '$dir'",
    "`$env:RD_SESSION_ID = '$sid'",
    "`$env:PATH = '$FleetGh;$env:LOCALAPPDATA\Programs\muse;$env:USERPROFILE\.local\bin;' + `$env:PATH",
    "`$env:FLEET_GH_APP = 'codex'",
    "`$env:FLEET_GH_REQUIRE_APP = '1'",
    "`$env:FLEET_AGENT = 'muse'",
    "`$env:FLEET_AGENT_SESSION = '1'",
    "`$env:GIT_AUTHOR_NAME = 'd-sorgcodexagent[bot]'",
    "`$env:GIT_COMMITTER_NAME = 'd-sorgcodexagent[bot]'",
    "`$env:GIT_AUTHOR_EMAIL = '289268460+d-sorgcodexagent[bot]@users.noreply.github.com'",
    "`$env:GIT_COMMITTER_EMAIL = '289268460+d-sorgcodexagent[bot]@users.noreply.github.com'",
    ". '$RedactScript'",
    "`$idOut = (& cmd.exe /c 'gh api user 2>&1' | Out-String)",
    "if (`$idOut -notmatch 'Resource not accessible by integration') { Set-Content -LiteralPath '$logFile' -Value ('IDENTITY_PREFLIGHT_FAILED at ' + (Get-Date -Format o)); exit 5 }",
    "`$metaKey = `$env:META_API_KEY",
    "if (-not `$metaKey) { `$metaKey = [Environment]::GetEnvironmentVariable('META_API_KEY','User') }",
    "if (-not `$metaKey) { `$metaKey = [Environment]::GetEnvironmentVariable('META_API_KEY','Machine') }",
    "`$authJson = Join-Path `$env:USERPROFILE '.config\muse\auth.json'",
    "if (-not `$metaKey -and -not (Test-Path -LiteralPath `$authJson)) { Set-Content -LiteralPath '$logFile' -Value ('MUSE_AUTH_MISSING at ' + (Get-Date -Format o) + ' - run muse login or set META_API_KEY'); exit 5 }",
    "if (`$metaKey) { `$env:META_API_KEY = `$metaKey }",
    "`$museArgs = @('exec', '--json', '--provider', 'meta', '--model', '$Model', '--reasoning-effort', '$ReasoningEffort', '--workspace', '$WorkDir', '--prompt-file', '$promptFile', '--user-input-auto-resolve', '--trust-workspace', '--yolo')",
    "if ($MaxModelSteps -gt 0) { `$museArgs += @('--max-model-steps', '$MaxModelSteps') }",
    "`$watchdog = `$null",
    "if ($MaxWallTimeSec -gt 0) {",
    "    `$watchdog = Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-WindowStyle', 'Hidden', '-File', '$watchdogFile', '-Seconds', '$MaxWallTimeSec', '-Sid', '$sid', '-ParentPid', `$PID, '-LogFile', '$logFile', '-InactivitySec', '$InactivityGuardSec') -PassThru -WindowStyle Hidden",
    "}",
    "`$rc = 0",
    "try {",
    "    & '$museExe' @museArgs 2>&1 | ForEach-Object { Protect-RdSecrets ([string]`$_) } | Out-File -LiteralPath '$logFile' -Append -Encoding utf8",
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
    provider = 'muse'
    model = $Model
    effort = $ReasoningEffort
    reasoning_effort = $ReasoningEffort
    mode = 'work'
    lane = $Lane
    status = 'running'
    pid = $pidVal
    pid_created_at = $createdUtc
    started_at = (Get-Date).ToUniversalTime().ToString('o')
    work_dir = $WorkDir
    log_path = $logFile
    prompt_path = $promptFile
}
Set-Content -Path (Join-Path $dir 'state.json') -Value ($meta | ConvertTo-Json -Depth 4) -Encoding UTF8
Set-Content -Path (Join-Path $dir 'meta.json') -Value ($meta | ConvertTo-Json -Depth 4) -Encoding UTF8
Write-Output "STARTED session_id=$sid pid=$pidVal via=cim provider=muse model=$Model lane=$Lane log=$logFile"
