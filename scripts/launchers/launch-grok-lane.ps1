<#
launch-grok-lane.ps1 - Launch a headless hidden Cursor CLI (Grok 4.7) lane on the hub host.
Tracked natively by fleet-cli-inventory.ps1. Always spawns hidden (ShowWindow = 0).
#>
param(
    [Parameter(Mandatory = $true)][string]$Lane,
    [Parameter(Mandatory = $true)][string]$Focus,
    [string]$Model = "grok-4.7-high",
    [string]$WorkDir = "C:\Users\diete\Repositories",
    [int]$MaxConcurrent = 0,
    [switch]$ValidateConfig
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\lane-exit-codes.ps1"

$AgentExe = "C:\Users\diete\AppData\Local\cursor-agent\agent.cmd"

if ($ValidateConfig) {
    $cfgValid = $false
    Test-LaneLauncherConfig -LauncherName 'grok' -CliCommandName 'agent.cmd' `
        -CliFallbackPath $AgentExe -WorkDir $WorkDir -Model $Model -Valid ([ref]$cfgValid)
    if ($cfgValid) { exit $LANE_EXIT_OK } else { exit $LANE_EXIT_CONFIG_INVALID }
}

. "$PSScriptRoot\lane-provider-state.ps1"
Stop-LaneIfProviderDown -Provider 'cursor'

$bannedModels = @('composer-2.5', 'gpt-5.6-sol-high', 'gpt-5.3-codex-high', 'claude-opus-5-thinking-high', 'claude-sonnet-5-thinking-high')
if ($bannedModels -contains $Model) {
    throw "Refusing banned/out-of-plan Cursor model: $Model (use grok-4.7-high)"
}

if (-not (Test-Path -LiteralPath $AgentExe)) {
    throw "Cursor CLI not found at $AgentExe"
}

$StateRoot = Join-Path $env:USERPROFILE '.rd-sessions'
if (-not (Test-Path $StateRoot)) { New-Item -ItemType Directory -Path $StateRoot -Force | Out-Null }

$HostTag = $env:COMPUTERNAME.ToLower()
$activeGrok = 0
$liveProcs = @{}
foreach ($p in (Get-CimInstance Win32_Process | Select-Object ProcessId, CreationDate, CommandLine)) {
    $liveProcs[[int]$p.ProcessId] = $p
}
foreach ($d in Get-ChildItem -Path $StateRoot -Directory -Filter "cursor-cli-$HostTag-*" -ErrorAction SilentlyContinue) {
    $sf = Join-Path $d.FullName 'state.json'
    if (-not (Test-Path $sf)) { continue }
    try {
        $st = Get-Content $sf -Raw | ConvertFrom-Json
        if ($st.status -ne 'running') { continue }
        if ($st.PSObject.Properties['stopped_at'] -and $st.stopped_at) { continue }
        $pidVal = [int]$st.pid
        if ($pidVal -le 0 -or -not $liveProcs.ContainsKey($pidVal)) { continue }
        $pInfo = $liveProcs[$pidVal]
        $cmdMatch = ($pInfo.CommandLine -and $pInfo.CommandLine -like "*$($d.Name)*")
        $timeMatch = $false
        if (-not $cmdMatch -and $st.started_at -and $pInfo.CreationDate) {
            try {
                $stUtc = ([datetimeoffset]$st.started_at).UtcDateTime
                $pUtc = $pInfo.CreationDate.ToUniversalTime()
                if ([math]::Abs(($pUtc - $stUtc).TotalSeconds) -le 120) { $timeMatch = $true }
            } catch {}
        }
        if (-not ($cmdMatch -or $timeMatch)) { continue }
        $lf = Join-Path $d.FullName 'session.log'
        $exited = $false
        if (Test-Path $lf) {
            $tail = Get-Content $lf -Tail 15 -ErrorAction SilentlyContinue
            foreach ($line in $tail) {
                if ($line -match '^RD_SESSION_EXIT\s+code=-?\d+\s+at\s+\d{4}-\d{2}-\d{2}T') { $exited = $true; break }
            }
        }
        if (-not $exited) { $activeGrok++ }
    } catch {}
}
if ($MaxConcurrent -gt 0 -and $activeGrok -ge $MaxConcurrent) {
    Write-Output "CAP_REACHED active_grok=$activeGrok max=$MaxConcurrent lane=$Lane (skipping launch)"
    exit $LANE_EXIT_CAP_REACHED
}

$ts = Get-Date -Format 'yyyyMMdd-HHmmss'
$rand = ([guid]::NewGuid().ToString('N')).Substring(0, 4)
$SessionId = "cursor-cli-$HostTag-$ts-$rand"
$SessDir = Join-Path $StateRoot $SessionId
New-Item -ItemType Directory -Path $SessDir -Force | Out-Null

$PromptFile = Join-Path $SessDir 'prompt.txt'
$LogFile = Join-Path $SessDir 'session.log'
$RunnerFile = Join-Path $SessDir 'run.ps1'
$StateFile = Join-Path $SessDir 'state.json'
$MetaFile = Join-Path $SessDir 'meta.json'

Set-Content -Path $PromptFile -Value "TERSE OUTPUT CONTRACT: No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>." -Encoding UTF8
Add-Content -Path $PromptFile -Encoding UTF8 -Value $Focus
Add-Content -Path $PromptFile -Encoding UTF8 -Value "In any pull request body write exactly: Next step: independent exact-head review. Do not write Do not arm (this head). Real owner holds still stay: do not merge, leave unarmed, deliberately unarmed, intentionally unarmed, needs-owner."

$runnerBody = @"
`$ErrorActionPreference = 'Continue'
`$env:FLEET_GH_APP = 'cursor'
`$env:FLEET_AGENT = 'cursor'
`$env:PATH = "C:\Users\diete\.claude\fleet-gh\bin;C:\Users\diete\AppData\Local\cursor-agent;`$env:PATH"
Set-Location '$WorkDir'
`$promptText = Get-Content -Path '$PromptFile' -Raw -Encoding UTF8
`$promptText | & '$AgentExe' -p --force --model '$Model' --output-format stream-json --trust --sandbox disabled --workspace '$WorkDir' 2>&1 | Where-Object { ([string]`$_) -notmatch '"type":"thinking","subtype":"delta"' } | Out-File -LiteralPath '$LogFile' -Append -Encoding utf8
`$ec = `$LASTEXITCODE
Add-Content -Path '$LogFile' -Value ("RD_SESSION_EXIT code=`$ec at " + (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'))
try {
    `$st = Get-Content -Path '$StateFile' -Raw | ConvertFrom-Json
    `$st.status = 'exited'
    `$st | Add-Member -NotePropertyName stopped_at -NotePropertyValue (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ') -Force
    `$st | Add-Member -NotePropertyName exit_code -NotePropertyValue `$ec -Force
    `$st | ConvertTo-Json -Depth 5 | Set-Content -Path '$StateFile' -Encoding UTF8
} catch {}
"@
Set-Content -Path $RunnerFile -Value $runnerBody -Encoding UTF8

$cmdLine = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$RunnerFile`""
$startup = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = [uint16]0 } -ClientOnly
$res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $cmdLine
    CurrentDirectory = $WorkDir
    ProcessStartupInformation = $startup
}
if ($res.ReturnValue -ne 0) {
    throw "Win32_Process.Create failed with code $($res.ReturnValue)"
}
$procId = [int]$res.ProcessId
$nowIso = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')

$meta = [ordered]@{
    session_id = $SessionId
    lane = $Lane
    provider = 'cursor'
    model = $Model
    host = $HostTag
    pid = $procId
    workdir = $WorkDir
    started_at = $nowIso
    status = 'running'
    log_path = $LogFile
    prompt_path = $PromptFile
}
$meta | ConvertTo-Json -Depth 5 | Set-Content -Path $StateFile -Encoding UTF8
$meta | ConvertTo-Json -Depth 5 | Set-Content -Path $MetaFile -Encoding UTF8

Write-Output "STARTED session_id=$SessionId pid=$procId via=cim provider=cursor model=$Model lane=$Lane log=$LogFile"
