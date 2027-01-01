<#
launch-claude-api-lane.ps1 - Launch a headless Claude CLI lane on the hub host billed to
RD_ANTHROPIC_API_KEY (platform.claude.com organization credits) using cheap Sonnet (claude-sonnet-5-5).
Never writes the API key to disk; loads it in memory inside the child runner process and pipes
all output through rd_session_redact.ps1. Tracked natively by fleet-cli-inventory.ps1.
#>
param(
    [Parameter(Mandatory = $true)][string]$Lane,
    [Parameter(Mandatory = $true)][string]$Focus,
    [string]$Model = "claude-sonnet-5-5",
    [string]$WorkDir = "C:\Users\diete\dev\UpstreamDrift",
    [ValidateSet("low", "medium", "high", "xhigh", "max")][string]$Effort = "medium",
    [switch]$ValidateConfig
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\lane-exit-codes.ps1"

$RedactScript = 'C:\Users\diete\.agents\rd-session\rd_session_redact.ps1'
$FleetGh = Join-Path $env:USERPROFILE '.claude\fleet-gh\bin'

if ($ValidateConfig) {
    $cfgValid = $false
    Test-LaneLauncherConfig -LauncherName 'claude-api' -FleetGhDir $FleetGh `
        -RedactScript $RedactScript -CliCommandName 'claude.cmd' `
        -CliFallbackPath (Join-Path $env:USERPROFILE 'AppData\Roaming\npm\claude.cmd') `
        -WorkDir $WorkDir -Model $Model -Valid ([ref]$cfgValid)
    if ($cfgValid) { exit $LANE_EXIT_OK } else { exit $LANE_EXIT_CONFIG_INVALID }
}

. "$PSScriptRoot\lane-provider-state.ps1"
Stop-LaneIfProviderDown -Provider 'claude-api'

$StateRoot = Join-Path $env:USERPROFILE '.rd-sessions'
if (-not (Test-Path $StateRoot)) { New-Item -ItemType Directory -Path $StateRoot -Force | Out-Null }

$HostTag = $env:COMPUTERNAME.ToLower()
if (-not (Test-Path (Join-Path $FleetGh 'gh.cmd'))) { throw "Fleet gh wrapper missing at $FleetGh" }
if (-not (Test-Path $RedactScript)) { throw "Redactor missing at $RedactScript" }

$claudeExe = (Get-Command 'claude.cmd' -ErrorAction SilentlyContinue).Source
if (-not $claudeExe) {
    $cand = Join-Path $env:USERPROFILE 'AppData\Roaming\npm\claude.cmd'
    if (Test-Path $cand) { $claudeExe = $cand } else { throw "claude.cmd not found" }
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$rand = [Guid]::NewGuid().ToString('N').Substring(0, 4)
$sid = "claude-api-$HostTag-$stamp-$rand"
$dir = Join-Path $StateRoot $sid
New-Item -ItemType Directory -Path $dir -Force | Out-Null

$promptLines = @(
    "You are an autonomous headless Claude API worker lane ($Lane, model $Model) for D-sorganization.",
    "RULES:",
    "- Always use gh (fleet App wrapper; verify gh api user returns HTTP 403). Never use gh-personal or dieterolson.",
    "- Work ONLY in a clean git worktree created from origin/main inside $WorkDir (never touch main checkout or PRs/worktrees pr-10507/pr-10633).",
    "- Engineering: TDD (failing test first), Design by Contract, Law of Demeter, DRY. Run pytest/ruff/mypy on touched files before pushing.",
    "- Every commit message must end with the trailer lines `"Model: $Model`" and `"Agent-Id: claude`"; RD exact-head review binds the author model from these trailers.",
    "- One issue -> one non-draft PR targeting main, <500 changed lines, zero human reviewer requests. Never self-approve your own head; leave independent review for another provider (e.g. Codex/Grok/Qwen/DeepSeek).",
    "- Never touch held PRs/issues (do-not-merge, needs-owner, needs-canonical-model, Sidekick, C3, UD#15585, UD#15592, node-c's Necromatcher PRs).",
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
    "`$env:PATH = '$FleetGh;$env:USERPROFILE\AppData\Roaming\npm;$env:USERPROFILE\.local\bin;' + `$env:PATH",
    "`$apiKey = (wsl -e bash -c `"grep '^RD_ANTHROPIC_API_KEY=' /home/dieterolson/.config/runner-dashboard/rd-anthropic.env | cut -d= -f2-`" 2>`$null | Out-String).Trim()",
    "if (-not `$apiKey) { Set-Content -LiteralPath '$logFile' -Value ('ANTHROPIC_API_KEY_MISSING at ' + (Get-Date -Format o)); exit $LANE_EXIT_CREDENTIAL_MISSING }",
    "`$env:ANTHROPIC_API_KEY = `$apiKey",
    "`$env:FLEET_GH_APP = 'claude'",
    "`$env:FLEET_AGENT = 'claude-api'",
    "`$env:GIT_AUTHOR_NAME = 'd-sorgclaudeagent[bot]'",
    "`$env:GIT_COMMITTER_NAME = 'd-sorgclaudeagent[bot]'",
    "`$env:GIT_AUTHOR_EMAIL = '289268093+d-sorgclaudeagent[bot]@users.noreply.github.com'",
    "`$env:GIT_COMMITTER_EMAIL = '289268093+d-sorgclaudeagent[bot]@users.noreply.github.com'",
    ". '$RedactScript'",
    "`$idOut = (& cmd.exe /c 'gh api user 2>&1' | Out-String)",
    "if (`$idOut -match '`"login`"' -or `$idOut -notmatch '403|Resource not accessible by integration') { Set-Content -LiteralPath '$logFile' -Value ('IDENTITY_PREFLIGHT_FAILED at ' + (Get-Date -Format o)); exit $LANE_EXIT_IDENTITY_PREFLIGHT_FAILED }",
    "Set-Content -LiteralPath '$logFile' -Value ('IDENTITY_PREFLIGHT_OK gh api user -> 403 (fleet App) | billing=RD_ANTHROPIC_API_KEY | model=$Model')",
    "Get-Content -LiteralPath '$promptFile' -Raw | & '$claudeExe' -p --model '$Model' --effort '$Effort' --append-system-prompt 'No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.' --dangerously-skip-permissions 2>&1 | ForEach-Object { Protect-RdSecrets ([string]`$_) } | Out-File -LiteralPath '$logFile' -Append -Encoding utf8",
    "Add-Content -LiteralPath '$logFile' -Value ('RD_SESSION_EXIT code=' + `$LASTEXITCODE + ' at ' + (Get-Date -Format o))"
)
Set-Content -Path $runner -Value ($runnerLines -join "`r`n") -Encoding ASCII

$cl = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$runner`" -RdSessionId `"$sid`""
$startup = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = [uint16]0 } -ClientOnly
$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cl; CurrentDirectory = $dir; ProcessStartupInformation = $startup }
if ($r.ReturnValue -ne 0) { throw "Win32_Process.Create returned $($r.ReturnValue)" }
$procId = [int]$r.ProcessId

$wmi = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
$createdDt = if ($wmi -and $wmi.CreationDate) { [DateTime]$wmi.CreationDate } else { $null }
$createdAt = if ($createdDt) { $createdDt.ToUniversalTime().ToString('o') } else { $null }

$state = [ordered]@{
    session_id = $sid
    host = $HostTag
    provider = "claude-api"
    model = $Model
    effort = $Effort
    reasoning_effort = $Effort
    mode = "continuous"
    lane = $Lane
    role = "worker"
    extra_prompt = $Focus
    status = "running"
    pid = $procId
    pid_created_at = $createdAt
    launch_via = "cim"
    started_at = (Get-Date -Format o)
    log = $logFile
    command = "$claudeExe -p --model $Model --dangerously-skip-permissions"
}
$state | ConvertTo-Json | Set-Content -Path (Join-Path $dir 'state.json') -Encoding ASCII
Write-Output "STARTED session_id=$sid pid=$procId provider=claude-api model=$Model lane=$Lane log=$logFile"
