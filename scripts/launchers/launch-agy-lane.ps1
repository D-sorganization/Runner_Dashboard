<#
launch-agy-lane.ps1 - Launch a headless Antigravity CLI (`agy`) or `/swarm` lane on the hub host
via WSL Ubuntu-22.04. Tracked natively by fleet-cli-inventory.ps1.
gh transport (#5035, WP4): the session carries gh only over native Linux gh and fails closed
(exit 2) before agy starts when the only resolvable transport is the Windows interop one
(/mnt/c gh.exe or a powershell.exe-wrapped pipe), which is the audited AGY WSL pipe-hang
vector. Provision native gh inside WSL with deploy/install-fleet-gh.sh --install-real-gh.
#>
param(
    [Parameter(Mandatory = $true)][string]$Lane,
    [Parameter(Mandatory = $true)][string]$Focus,
    [string]$Model = "",
    [string]$WorkDir = "C:\Users\diete\Repositories\Runner_Dashboard",
    [string]$PrintTimeout = "60m",
    [int]$InactivityGuardSec = 1200,
    [int]$MaxConcurrent = 0,
    [switch]$ValidateConfig
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\lane-exit-codes.ps1"

if ($ValidateConfig) {
    $cfgValid = $false
    Test-LaneLauncherConfig -LauncherName 'agy' -CliCommandName 'wsl.exe' `
        -WorkDir $WorkDir -Model $Model -AllowEmptyModel -Valid ([ref]$cfgValid)
    if ($cfgValid) { exit $LANE_EXIT_OK } else { exit $LANE_EXIT_CONFIG_INVALID }
}

. "$PSScriptRoot\lane-provider-state.ps1"
Stop-LaneIfProviderDown -Provider 'agy'

$StateRoot = Join-Path $env:USERPROFILE '.rd-sessions'
if (-not (Test-Path $StateRoot)) { New-Item -ItemType Directory -Path $StateRoot -Force | Out-Null }

$HostTag = $env:COMPUTERNAME.ToLower()
$activeAgy = 0
$liveProcs = @{}
foreach ($p in (Get-CimInstance Win32_Process | Select-Object ProcessId, CreationDate, CommandLine)) {
    $liveProcs[[int]$p.ProcessId] = $p
}
foreach ($d in Get-ChildItem -Path $StateRoot -Directory -Filter "agy-cli-$HostTag-*" -ErrorAction SilentlyContinue) {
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
        if (-not $exited) { $activeAgy++ }
    } catch {}
}
if ($MaxConcurrent -gt 0 -and $activeAgy -ge $MaxConcurrent) {
    Write-Output "CAP_REACHED active_agy=$activeAgy max=$MaxConcurrent lane=$Lane (skipping launch)"
    exit $LANE_EXIT_CAP_REACHED
}

function Convert-ToWslPath([string]$WinPath) {
    $norm = $WinPath -replace '\\', '/'
    if ($norm -match '^([A-Za-z]):/(.*)$') {
        return "/mnt/$($Matches[1].ToLower())/$($Matches[2])"
    }
    return $norm
}

$ts = Get-Date -Format 'yyyyMMdd-HHmmss'
$rand = ([guid]::NewGuid().ToString('N')).Substring(0, 4)
$SessionId = "agy-cli-$HostTag-$ts-$rand"
$SessDir = Join-Path $StateRoot $SessionId
New-Item -ItemType Directory -Path $SessDir -Force | Out-Null

$displayModel = if ($Model -and $Model.Trim() -ne "") { $Model } else { "agy-default" }
$PromptFile = Join-Path $SessDir 'prompt.txt'
$BashFile = Join-Path $SessDir 'run.sh'
$LogFile = Join-Path $SessDir 'session.log'
$RunnerFile = Join-Path $SessDir 'run.ps1'
$StateFile = Join-Path $SessDir 'state.json'
$MetaFile = Join-Path $SessDir 'meta.json'

# Write UTF-8 without BOM, LF-only
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
# The transport fence below cannot stop the agent from invoking the interop
# pipe by hand, which is the audited hang vector; the prompt must forbid it.
$wslRule = "WSL EXECUTION RULE: This session runs inside WSL. Use native Linux tools (gh, git, python3) only. NEVER invoke powershell.exe or cmd.exe from this session: a powershell.exe -Command `"gh ...`" call hangs forever on the WSL-to-Windows pipe. Convert Windows paths with wslpath instead."
[System.IO.File]::WriteAllText($PromptFile, (("TERSE OUTPUT CONTRACT: No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.`n" + $wslRule + "`nEvery commit message must end with the trailer lines `"Model: $displayModel`" and `"Agent-Id: antigravity`"; RD exact-head review binds the author model from these trailers.`n" + $Focus) -replace "`r`n", "`n"), $utf8NoBom)

$wslWorkDir = Convert-ToWslPath $WorkDir
$wslPromptFile = Convert-ToWslPath $PromptFile
$wslBashFile = Convert-ToWslPath $BashFile

$modelFlag = ""
if ($Model -and $Model.Trim() -ne "") {
    $modelFlag = " --model '$Model'"
}

$bashBody = @"
#!/usr/bin/env bash
set -uo pipefail
export PATH="`$HOME/.local/bin:/usr/local/bin:`$PATH"
# Native Linux gh transport pre-flight (#5035, WP4): the audited AGY WSL hang is a
# gh call riding the Windows interop pipe (powershell.exe gh or /mnt/c gh.exe),
# which never flushes inside a WSL session. Only native Linux gh (provisioned
# via deploy/install-fleet-gh.sh --install-real-gh) may carry this session's
# gh traffic; anything else fails closed here instead of hanging mid-run.
GH_BIN="`$(command -v gh 2>/dev/null || true)"
export GH_BIN
echo "AGY_GH_NATIVE_PREFLIGHT gh=`${GH_BIN:-missing}"
case "`$GH_BIN" in
  "" ) echo "GH_NATIVE_PREFLIGHT_FAILED reason=no_gh_on_wsl_path (provision native Linux gh inside the distro: deploy/install-fleet-gh.sh --install-real-gh)"; exit 2 ;;
  /mnt/* ) echo "GH_NATIVE_PREFLIGHT_FAILED reason=windows_interop_gh=`$GH_BIN (interop pipe transport hangs inside WSL)"; exit 2 ;;
  powershell* ) echo "GH_NATIVE_PREFLIGHT_FAILED reason=powershell_wrapped_gh=`$GH_BIN (interop pipe transport hangs inside WSL)"; exit 2 ;;
  /* ) if [ ! -x "`$GH_BIN" ]; then echo "GH_NATIVE_PREFLIGHT_FAILED reason=gh_not_executable=`$GH_BIN"; exit 2; fi ;;
  * ) echo "GH_NATIVE_PREFLIGHT_FAILED reason=non_path_gh=`$GH_BIN (shell function/alias/relative token; native Linux gh must be an executable path)"; exit 2 ;;
esac
# Fleet App identity pre-flight (#5024): the App token answers /user with HTTP 403.
# Capture first, then match, and bound the call: a wrapper hiding an interop
# transport must time out instead of hanging lane start.
ID_OUT=""
if command -v timeout >/dev/null 2>&1; then
  ID_OUT="`$(timeout 20 gh api user 2>&1 || true)"
else
  ID_OUT="`$(gh api user 2>&1 || true)"
fi
case "`$ID_OUT" in
  *403*|*"Resource not accessible by integration"*) ;;
  * ) echo "GH_IDENTITY_PREFLIGHT_FAILED reason=not_fleet_app output=`${ID_OUT:0:200}"; exit 2 ;;
esac
cd '$wslWorkDir'
PROMPT=`$(cat '$wslPromptFile')
agy --print "`$PROMPT" --dangerously-skip-permissions --print-timeout '$PrintTimeout'$modelFlag
"@
[System.IO.File]::WriteAllText($BashFile, ($bashBody -replace "`r`n", "`n"), $utf8NoBom)

$runnerBody = @"
`$ErrorActionPreference = 'Continue'
Set-Location '$WorkDir'
& wsl.exe -d Ubuntu-22.04 -- bash '$wslBashFile' 2>&1 | Out-File -LiteralPath '$LogFile' -Append -Encoding utf8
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
    provider = 'agy'
    model = $displayModel
    host = $HostTag
    pid = $procId
    workdir = $WorkDir
    started_at = $nowIso
    status = 'running'
    log_path = $LogFile
    prompt_path = $PromptFile
    inactivity_guard_sec = $InactivityGuardSec
}
$meta | ConvertTo-Json -Depth 5 | Set-Content -Path $StateFile -Encoding UTF8
$meta | ConvertTo-Json -Depth 5 | Set-Content -Path $MetaFile -Encoding UTF8

Write-Output "STARTED session_id=$SessionId pid=$procId via=cim provider=agy model=$displayModel lane=$Lane log=$LogFile"
