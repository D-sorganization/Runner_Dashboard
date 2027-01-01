<#
fleet-cli-session-inventory.ps1 - Fast, truthful live inventory of active and newly-offline headless CLI lanes
across the hosts in the fleet host table (documented example names by default).
Verifies real process ownership + session.log liveness (never fooled by stale/reused PIDs).
Persists last-seen active set to fleet-cli-inventory-last.json to flag offline transitions immediately.
#4968 follow-up: the probe answers with a {rows, skips} envelope, every session file is read
FileShare.ReadWrite, and every swallowed failure (live session without/with unreadable/invalid
state file, empty or envelope-less payload, non-zero exit) lands in probe_warnings — a partial
probe can never report "0 Desk lanes" and refresh the snapshot.
#>
param(
    [switch]$Json,
    [int]$LookbackHours = 36,
    [int]$RemoteTimeoutSec = 30
)
$ErrorActionPreference = 'Continue'
$StateSnapshotPath = "C:\Users\diete\OpenBot\Shared\fleet-cli-inventory-last.json"

# Live host names stay out of the tracked file (private-topology gate, #4968). The defaults are
# the documented examples; override them in ~/.config/runner-dashboard/fleet-cli-hosts.json (or
# $env:RD_FLEET_CLI_HOSTS) as [{"label","ssh_alias","computer_name","cap","stdin_payload"}].
# An empty ssh_alias probes this machine; stdin_payload sends the probe over ssh stdin.
$FleetHostsConfigPath = if ($env:RD_FLEET_CLI_HOSTS) { $env:RD_FLEET_CLI_HOSTS } else { Join-Path $HOME '.config/runner-dashboard/fleet-cli-hosts.json' }
$FleetHosts = @(
    [PSCustomObject]@{ label = 'hub-a';  ssh_alias = '';       computer_name = 'hub-a';  cap = 6; stdin_payload = $false },
    [PSCustomObject]@{ label = 'node-b'; ssh_alias = 'node-b'; computer_name = 'node-b'; cap = 0; stdin_payload = $true },
    [PSCustomObject]@{ label = 'node-c'; ssh_alias = 'node-c'; computer_name = 'node-c'; cap = 6; stdin_payload = $false }
)
if (Test-Path $FleetHostsConfigPath) {
    try { $FleetHosts = @(Get-Content $FleetHostsConfigPath -Raw | ConvertFrom-Json) }
    catch { Write-Warning "ignoring unreadable fleet host table $FleetHostsConfigPath" }
}

$remoteProbe = @'
$ErrorActionPreference = 'SilentlyContinue'
$root = Join-Path $env:USERPROFILE '.rd-sessions'
$cutoff = (Get-Date).AddHours(-__HOURS__)
$procs = @{}
$cimFilter = "Name='powershell.exe' OR Name='pwsh.exe' OR Name='cmd.exe' OR Name='node.exe' OR Name='claude.exe' OR Name='codex.exe' OR Name='qwen.exe' OR Name='agent.exe' OR Name='agy.exe' OR Name LIKE 'muse%'"
$liveSidPids = @{}
foreach ($p in (Get-CimInstance Win32_Process -Filter $cimFilter | Select-Object ProcessId, Name, CreationDate, CommandLine)) {
    $procs[[int]$p.ProcessId] = $p
    if ($p.CommandLine) {
        if ($p.CommandLine -match '-RdSessionId\s+["'']?([A-Za-z0-9_-]+)') {
            $liveSidPids[$Matches[1]] = [int]$p.ProcessId
        } elseif ($p.CommandLine -match '\.rd-sessions[/\\]([A-Za-z0-9_-]+)') {
            $liveSidPids[$Matches[1]] = [int]$p.ProcessId
        }
    }
}

function Read-AllTextShared([string]$path) {
    try {
        $fs = [System.IO.File]::Open($path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        try {
            $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8, $true)
            return $sr.ReadToEnd()
        } finally { $fs.Dispose() }
    } catch { return "" }
}

function Read-TailFast([string]$path, [int]$maxBytes = 8192) {
    try {
        $fs = [System.IO.File]::Open($path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        try {
            $len = $fs.Length
            $start = [Math]::Max([long]0, $len - $maxBytes)
            [void]$fs.Seek($start, [System.IO.SeekOrigin]::Begin)
            $buf = New-Object byte[] ($len - $start)
            $read = $fs.Read($buf, 0, $buf.Length)
            return [System.Text.Encoding]::UTF8.GetString($buf, 0, $read)
        } finally { $fs.Dispose() }
    } catch { return "" }
}

# #5003: benign startup noise must never be reported as last_line/error.
# agy writes healthy status output to stderr, which PowerShell wraps in a
# NativeCommandError block (agy.exe : ..., At line:..., + CategoryInfo...,
# + FullyQualifiedErrorId : NativeCommandError); Claude Code SDK probes emit
# [claude-code:unrecognized_model]. None of that is a lane failure.
$BenignLogPatterns = @(
    '^\[claude-code:unrecognized_model\]',
    '^At line:\d+\s+char:\d+\s*$',
    '^\+\s*(CategoryInfo|FullyQualifiedErrorId)\b',
    '^\+\s*[A-Za-z0-9_.\\/-]+(\.exe)?\s*:'
)
# `(?<!\d )` keeps ordinary counters ("0 failed") out of the fatal set.
$FailureContextPattern = 'ActionRequiredError|IDENTITY_PREFLIGHT_FAILED|rate_limit_error|"status"\s*:\s*"(rejected|rate_limited)"|usage limit|(?<!\d )\b(?:fatal|failed)\b|exit(?:ed)?\s+(?:code|status)[=:\s]+[1-9]'

function Test-BenignLogLine([string]$Line, [bool]$InNativeCommandErrorBlock) {
    $t = $Line.Trim()
    if ($t -eq '') { return $true }
    foreach ($p in $BenignLogPatterns) {
        if ($t -match $p) { return $true }
    }
    # Remaining continuation rows of the PowerShell error wrapper ("+ agy ...").
    if ($InNativeCommandErrorBlock -and $t -match '^\+\s') { return $true }
    # An agy stderr wrapper is benign unless it carries failure text; a real
    # non-startup failure keeps its message and exit/error context (#5003).
    if ($t -match '^((agy|muse)(\.exe)?)\s*:') {
        return -not ($t -match $FailureContextPattern)
    }
    return $false
}

$rows = New-Object System.Collections.Generic.List[object]
$skips = New-Object System.Collections.Generic.List[string]
if (Test-Path $root) {
    $liveDirs = @()
    $seenNames = @{}
    foreach ($lsid in $liveSidPids.Keys) {
        $cand = Join-Path $root $lsid
        if ([System.IO.Directory]::Exists($cand)) {
            $liveDirs += [System.IO.DirectoryInfo]::new($cand)
            $seenNames[$lsid] = $true
        }
    }
    $recentDirs = @([System.IO.DirectoryInfo]::new($root).EnumerateDirectories() | Where-Object { -not $seenNames.ContainsKey($_.Name) -and $_.LastWriteTime -ge $cutoff } | Sort-Object LastWriteTime -Descending | Select-Object -First 35)
    $dirs = @($liveDirs + $recentDirs)
    $exitedInspected = 0
    foreach ($dir in $dirs) {
        $sf = Join-Path $dir.FullName 'state.json'
        if (-not [System.IO.File]::Exists($sf)) { $sf = Join-Path $dir.FullName 'meta.json' }
        if (-not [System.IO.File]::Exists($sf)) {
            # A live PID claims this session but its state file vanished — a lane drop, not noise.
            if ($liveSidPids.ContainsKey($dir.Name)) { $skips.Add("$($dir.Name): live session has no state file") }
            continue
        }
        $rawJson = Read-AllTextShared $sf
        if (-not $rawJson) { $skips.Add("$($dir.Name): state file unreadable (shared open failed)"); continue }
        $st = $null
        try { $st = $rawJson | ConvertFrom-Json } catch { $skips.Add("$($dir.Name): state JSON invalid"); continue }
        $sid = if ($st.session_id) { [string]$st.session_id } else { $dir.Name }
        $pidInt = 0
        if ($st.pid) { [void][int]::TryParse([string]$st.pid, [ref]$pidInt) }
        if ($pidInt -le 0 -and $liveSidPids.ContainsKey($sid)) { $pidInt = $liveSidPids[$sid] }
        $alive = $false
        if ($pidInt -gt 0 -and $procs.ContainsKey($pidInt)) {
            $pr = $procs[$pidInt]
            $cmdMatch = ($pr.CommandLine -and $sid -and ($pr.CommandLine -like "*$sid*"))
            $dtMatch = $false
            if ($st.pid_created_at -and $pr.CreationDate) {
                try {
                    $stUtc = [DateTime]::Parse([string]$st.pid_created_at, [Globalization.CultureInfo]::InvariantCulture, [System.DateTimeStyles]::AdjustToUniversal)
                    $prUtc = ([DateTime]$pr.CreationDate).ToUniversalTime()
                    if ([Math]::Abs(($prUtc - $stUtc).TotalSeconds) -le 2.5) { $dtMatch = $true }
                } catch {}
            }
            if ($cmdMatch -or $dtMatch) { $alive = $true }
        } elseif ($liveSidPids.ContainsKey($sid)) {
            $pidInt = $liveSidPids[$sid]
            $alive = $true
        }
        $procAlive = $alive
        $runnerStopped = ($null -ne $st.stopped_at -and [string]$st.stopped_at -ne "" -and [string]$st.reconciled_by -ne 'fleet-cli-inventory')
        if (-not $procAlive) {
            $alive = $false
        } elseif ($runnerStopped) {
            $alive = $false
        }
        # Reconcile stale status=running records on disk only when the recorded PID is genuinely absent/dead (Bob Rec 3).
        if (-not $procAlive -and [string]$st.status -eq 'running') {
            $reconciledAt = (Get-Date).ToUniversalTime().ToString('o')
            foreach ($jf in @('state.json', 'meta.json')) {
                $jp = Join-Path $dir.FullName $jf
                if ([System.IO.File]::Exists($jp)) {
                    try {
                        $rawObj = Read-AllTextShared $jp
                        $obj = if ($rawObj) { $rawObj | ConvertFrom-Json } else { $null }
                        if ($null -ne $obj) {
                            $obj | Add-Member -NotePropertyName status -NotePropertyValue 'exited' -Force
                            if (-not $obj.stopped_at) { $obj | Add-Member -NotePropertyName stopped_at -NotePropertyValue $reconciledAt -Force }
                            $obj | Add-Member -NotePropertyName reconciled_by -NotePropertyValue 'fleet-cli-inventory' -Force
                            [System.IO.File]::WriteAllText($jp, ($obj | ConvertTo-Json -Depth 4), [System.Text.Encoding]::UTF8)
                        }
                    } catch {}
                }
            }
        }

        # Skip heavy log/prompt parsing for older already-exited sessions beyond top 25 newest
        if (-not $alive) {
            $exitedInspected++
            if ($exitedInspected -gt 25) { continue }
        }

        $lf = Join-Path $dir.FullName 'session.log'
        $logAgeMin = $null
        $lastLine = ""
        $errHint = ""
        if ([System.IO.File]::Exists($lf)) {
            $fi = [System.IO.FileInfo]::new($lf)
            $logAgeMin = [Math]::Round(((Get-Date) - $fi.LastWriteTime).TotalMinutes, 1)
            $joined = Read-TailFast $lf 8192
            if ($joined) {
                # Look past a whole startup-noise block; 12 lines could be all wrapper.
                $tail = @($joined -split "`r?`n" | Select-Object -Last 40)
                $inNceBlock = (($tail -join "`n") -match 'NativeCommandError')
                $meaningful = @($tail | Where-Object { -not (Test-BenignLogLine -Line $_ -InNativeCommandErrorBlock $inNceBlock) })
                if ($meaningful.Count -gt 0) { $lastLine = $meaningful[-1].Trim() }
                # Match error hints only against meaningful lines so the benign
                # NativeCommandError wrapper cannot raise a false alarm (#5003).
                $meaningfulText = $meaningful -join "`n"
                if ($meaningfulText -match $FailureContextPattern) { $errHint = $Matches[0] }
            }
        }
        $focus = ""
        if ($alive) {
            # Shared read: an unshared ReadLines here threw while the launcher held
            # prompt.txt and aborted the loop body — dropping the live lane's row.
            $promptRaw = Read-AllTextShared (Join-Path $dir.FullName 'prompt.txt')
            if ($promptRaw) {
                $nextIsFocus = $false
                foreach ($pl in ($promptRaw -split "`r?`n")) {
                    if ($nextIsFocus) { $focus = $pl.Trim(); break }
                    if ($pl -eq "OPERATOR FOCUS:") { $nextIsFocus = $true }
                }
            }
        }
        $focus = ($focus -replace '[\x00-\x1f\x7f]', ' ').Trim()
        $lastLine = ($lastLine -replace '[\x00-\x1f\x7f]', ' ').Trim()
        $providerStr = [string]$st.provider
        if (-not $providerStr -and $sid -like 'muse-cli-*') { $providerStr = 'muse' }
        $effortValue = $st.reasoning_effort
        if ($null -eq $effortValue -or ($effortValue -is [string] -and [string]::IsNullOrWhiteSpace($effortValue))) {
            $effortValue = $st.effort
        }
        $effortStr = ''
        if ($effortValue -is [string] -and $effortValue -in @('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')) {
            $effortStr = $effortValue
        }
        $rows.Add([PSCustomObject]@{
            host       = $env:COMPUTERNAME
            session_id = $sid
            provider   = $providerStr
            model      = [string]$st.model
            effort     = $effortStr
            reasoning_effort = $effortStr
            pid        = $pidInt
            alive      = $alive
            log_age_m  = $logAgeMin
            error      = $errHint
            focus      = if ($focus.Length -gt 75) { $focus.Substring(0, 75) } else { $focus }
            last_line  = if ($lastLine.Length -gt 85) { $lastLine.Substring(0, 85) } else { $lastLine }
        })
    }
}
# .ToArray(): the 5.1 PSObject adapter throws "Argument types do not match" on
# @(List[pscustomobject]) — a silent total lane drop under SilentlyContinue (#4968).
@{ rows = $rows.ToArray(); skips = $skips.ToArray() } | ConvertTo-Json -Depth 3 -Compress
'@.Replace('__HOURS__', [string]$LookbackHours)

function Start-BoundedProbe {
    param(
        [Parameter(Mandatory = $true)][string]$Label,
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$Arguments,
        [string]$StdinText = ""
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.Arguments = $Arguments
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = ($StdinText.Length -gt 0)
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    [void]$proc.Start()
    $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
    $stderrTask = $proc.StandardError.ReadToEndAsync()
    if ($StdinText.Length -gt 0) {
        $proc.StandardInput.Write($StdinText)
        $proc.StandardInput.Close()
    }
    return [PSCustomObject]@{
        label      = $Label
        proc       = $proc
        stdoutTask = $stdoutTask
        stderrTask = $stderrTask
    }
}

$allRows = @()
$probeWarnings = @()
# Gzip + Base64 encode $remoteProbe into a compact -EncodedCommand and pass `ssh -n`
# (avoids OpenSSH-for-Windows PowerShell stdin EOF hang while staying well under cmd.exe's 8191-char limit).
$ms = New-Object System.IO.MemoryStream
$gz = New-Object System.IO.Compression.GZipStream($ms, [System.IO.Compression.CompressionMode]::Compress)
$utf8Bytes = [Text.Encoding]::UTF8.GetBytes($remoteProbe)
$gz.Write($utf8Bytes, 0, $utf8Bytes.Length)
$gz.Dispose()
$gzB64 = [Convert]::ToBase64String($ms.ToArray())
$ms.Dispose()
$bootstrap = "`$b=[Convert]::FromBase64String('$gzB64');`$m=New-Object IO.MemoryStream(,`$b);`$g=New-Object IO.Compression.GZipStream(`$m,[IO.Compression.CompressionMode]::Decompress);`$r=New-Object IO.StreamReader(`$g,[Text.Encoding]::UTF8);& ([ScriptBlock]::Create(`$r.ReadToEnd()))"
$runnerEnc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($bootstrap))

$ctStdinRunner = '& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))'
$ctRunnerEnc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($ctStdinRunner))
$ctStdinPayload = $remoteProbe + "`n"

$sshOpts = "-o BatchMode=yes -o ConnectTimeout=8 -o ServerAliveInterval=5 -o ServerAliveCountMax=2"
$jobs = @(foreach ($h in $FleetHosts) {
    if ([string]::IsNullOrWhiteSpace($h.ssh_alias)) {
        Start-BoundedProbe -Label $h.label -FilePath "powershell.exe" -Arguments "-NoProfile -EncodedCommand $runnerEnc" -StdinText ""
    } elseif ($h.ssh_alias -notmatch '^[A-Za-z0-9._-]+$') {
        $probeWarnings += "$($h.label): invalid ssh_alias in fleet host table"
    } elseif ($h.stdin_payload) {
        Start-BoundedProbe -Label $h.label -FilePath "ssh.exe" -Arguments "$sshOpts $($h.ssh_alias) `"powershell -NoProfile -EncodedCommand $ctRunnerEnc`"" -StdinText $ctStdinPayload
    } else {
        Start-BoundedProbe -Label $h.label -FilePath "ssh.exe" -Arguments "-n $sshOpts $($h.ssh_alias) `"powershell -NoProfile -EncodedCommand $runnerEnc`"" -StdinText ""
    }
})

$deadline = (Get-Date).AddSeconds($RemoteTimeoutSec)
foreach ($j in $jobs) {
    $remMs = [int][Math]::Max(1, ($deadline - (Get-Date)).TotalMilliseconds)
    $finished = $j.proc.WaitForExit($remMs)
    if (-not $finished) {
        try { $j.proc.Kill() } catch {}
        $probeWarnings += "$($j.label): probe timed out after ${RemoteTimeoutSec}s"
        continue
    }
    $out = $j.stdoutTask.GetAwaiter().GetResult()
    $err = $j.stderrTask.GetAwaiter().GetResult()
    $trimmed = if ($out) { $out.Trim() } else { "" }
    # Fail closed: a non-zero exit truncates the row list mid-scan, so its partial
    # payload may under-report lanes; warn even when some JSON came back (#4968).
    if ($j.proc.ExitCode -ne 0) {
        $errBrief = ($err -replace '\s+', ' ').Trim()
        if ($errBrief.Length -gt 80) { $errBrief = $errBrief.Substring(0, 80) }
        $probeWarnings += "$($j.label): probe failed (exit=$($j.proc.ExitCode)) $errBrief"
    }
    if ($trimmed) {
        $parsed = $null
        $parseErr = ""
        try { $parsed = $trimmed | ConvertFrom-Json } catch { $parsed = $null; $parseErr = $_.Exception.Message }
        if ($parseErr) {
            $probeWarnings += "$($j.label): invalid JSON from probe ($parseErr)"
        } elseif ($null -eq $parsed -or $null -eq $parsed.PSObject.Properties['rows']) {
            $probeWarnings += "$($j.label): probe payload lacks rows envelope"
        } else {
            $allRows += @($parsed.rows)
            foreach ($sk in @($parsed.skips)) {
                if ($sk) { $probeWarnings += "$($j.label): session excluded from probe ($sk)" }
            }
        }
    } elseif ($j.proc.ExitCode -eq 0) {
        $probeWarnings += "$($j.label): empty probe payload (exit=0)"
    }
}

$active = @($allRows | Where-Object { $_.alive -eq $true })
$inactive = @($allRows | Where-Object { $_.alive -eq $false })

# Compare against last snapshot to detect newly-offline lanes
$prevActiveIds = @()
if (Test-Path $StateSnapshotPath) {
    try {
        $prev = Get-Content $StateSnapshotPath -Raw | ConvertFrom-Json
        $prevActiveIds = @($prev.active_session_ids)
    } catch {}
}
$curActiveIds = @($active | ForEach-Object { $_.session_id })
$wentOffline = @($prevActiveIds | Where-Object { $curActiveIds -notcontains $_ })

$hostCaps = [ordered]@{}
$byHost = [ordered]@{}
foreach ($h in $FleetHosts) {
    $hostCaps[[string]$h.label] = [int]$h.cap
    $byHost[[string]$h.label] = (@($active | Where-Object { $_.host -match [regex]::Escape([string]$h.computer_name) })).Count
}

# Save current snapshot only when all hosts responded cleanly (avoid false offline transitions on partial probe)
$snap = [PSCustomObject]@{
    checked_at         = (Get-Date -Format o)
    complete           = ($probeWarnings.Count -eq 0)
    probe_warnings     = $probeWarnings
    active_count       = $active.Count
    target_min         = 12
    target_max         = 12
    host_caps          = $hostCaps
    active_session_ids = $curActiveIds
    went_offline       = if ($probeWarnings.Count -eq 0) { $wentOffline } else { @() }
    by_host            = $byHost
    active             = $active
}
if ($probeWarnings.Count -eq 0) {
    $snap | ConvertTo-Json -Depth 4 | Set-Content -Path $StateSnapshotPath -Encoding UTF8
}

if ($Json) {
    $snap | ConvertTo-Json -Depth 4
    exit 0
}

Write-Output ("=== FLEET CLI LANE INVENTORY ($((Get-Date).ToString('yyyy-MM-dd HH:mm:ss')) PT) ===")
$hostSummary = ($FleetHosts | ForEach-Object { "{0}={1}/{2}" -f $_.label, $byHost[[string]$_.label], $hostCaps[[string]$_.label] }) -join '  '
Write-Output ("ACTIVE: $($active.Count) / cap 12  |  $hostSummary")
if ($probeWarnings.Count -gt 0) {
    Write-Output ("PROBE WARNINGS ($($probeWarnings.Count)): $($probeWarnings -join ' ; ')")
}
if ($snap.went_offline.Count -gt 0) {
    Write-Output ("WENT OFFLINE SINCE LAST CHECK ($($snap.went_offline.Count)): $($snap.went_offline -join ', ')")
} else {
    Write-Output "WENT OFFLINE SINCE LAST CHECK: 0"
}
Write-Output "`n--- ACTIVE LANES ($($active.Count)) ---"
foreach ($r in ($active | Sort-Object host, session_id)) {
    $pm = if ($r.model) { "$($r.provider)/$($r.model)" } else { $r.provider }
    $detail = if ($r.focus) { $r.focus } else { $r.last_line }
    Write-Output ("  [{0}] {1} ({2}) pid={3} logAge={4}m | {5}" -f $r.host, $r.session_id, $pm, $r.pid, $r.log_age_m, $detail)
}
$recentErrors = @($inactive | Where-Object { $_.error -ne "" } | Select-Object -First 8)
if ($recentErrors.Count -gt 0) {
    Write-Output "`n--- RECENT EXITED WITH ERROR ($($recentErrors.Count)) ---"
    foreach ($e in $recentErrors) {
        $pm = if ($e.model) { "$($e.provider)/$($e.model)" } else { $e.provider }
        Write-Output ("  [{0}] {1} ({2}) err={3} | {4}" -f $e.host, $e.session_id, $pm, $e.error, $e.last_line)
    }
}
