<#
.SYNOPSIS
fleet-cli-inventory.ps1 - Bounded parallel fleet CLI inventory over SSH (#4843, #4866).

.DESCRIPTION
Probes every fleet host in parallel for installed fleet CLI agents and prints
one JSON report on stdout. The snapshot refreshes only when ALL hosts answered:
a partial probe must never overwrite fleet-cli-inventory-last.json, because a
missing host would later read as a false went_offline transition.

Hardening this replaces (the untracked OpenBot copy stalled a lane-keeper run):
ssh runs BatchMode/ConnectTimeout/ServerAlive* so no auth prompt or half-open
link blocks forever; every child is a System.Diagnostics.Process bounded by a
shared wall-clock deadline and killed when it passes.

Transport (#4866): OpenSSH-for-Windows intermittently fails to deliver stdin
EOF to a PowerShell-default remote shell, so the #4843 stdin ScriptBlock
bootstrap hung probes until the deadline. The default transport is now
stdin-free: the probe script travels gzip+base64 inside -EncodedCommand and
ssh is launched with -n. Hosts whose remote command would exceed the remote
shell's character budget keep the 148-char stdin bootstrap. Windows PowerShell
5.1 has no ProcessStartInfo.ArgumentList, so argv falls back to a quoted
.Arguments string there (measured live: hub probe start crashed without it).

Hosts are NOT baked in (private-topology gate): pass -Hosts or -HostsFile
(JSON array, {"hosts": [...]}, or one host per line).

Observed-state refill (#5302): the lane_target section counts installed CLIs by
default. Pass -ObservedStateFile ({"lanes": [...], "vacancies": [...]}) to derive
the refill decision from the live lane rows (each with a status, unknown statuses
fail closed to occupying) and from the refill host's own vacancy records instead,
with e2e/end-to-end vacancies first in refill.launch_kinds. The file carries the
observations; this script never invents them, and the counter path is unchanged
when the parameter is absent.

.EXAMPLE
pwsh -File scripts/fleet-cli-inventory.ps1 -Hosts node-a,node-b -RemoteTimeoutSec 30
(pwsh -File binds array parameters one token per element, hence the comma form)

.OUTPUTS
Exit 0 = all hosts answered (snapshot refreshed); 1 = partial probe (report
printed, snapshot preserved); 2 = usage error.
#>
[CmdletBinding()]
param(
    [string[]]$Hosts = @(),
    [string]$HostsFile = '',
    [string[]]$Clis = @('claude', 'codex', 'gemini', 'agy', 'cursor-agent', 'grok', 'qwen', 'cline', 'ollama', 'jules', 'muse', 'opencode', 'openrouter'),
    [int]$RemoteTimeoutSec = 30,
    [int]$ConnectTimeoutSec = 8,
    [string]$RemoteShell = 'powershell',
    # cmd.exe refuses remote command lines above 8,191 characters; inline
    # transport is only chosen while the remote command stays within budget.
    [int]$RemoteArgvCharBudget = 8191,
    # argv prefix for the ssh launcher; override in tests to inject a stub.
    [string[]]$SshCommand = @('ssh'),
    [string]$OutFile = '',
    [int]$LaneTargetMin = 18,
    [int]$LaneTargetMax = 24,
    [int]$ReviewerReserve = 4,
    [string]$RefillHost = '',
    [int]$RefillFreeSlots = 0,
    [string]$ObservedStateFile = ''
)

function Get-FleetCliBootstrap {
    <# Remote one-liner: build the probe ScriptBlock from everything piped to stdin. #>
    return '& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))'
}

function Get-FleetCliEncodedBootstrap {
    return [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes((Get-FleetCliBootstrap)))
}

function Get-FleetCliGzipBase64 {
    <# #4866: compact transport for the probe payload (keeps the inline remote
       command far below budget even with large -Clis sets). #>
    param([string]$Text)
    $ms = [System.IO.MemoryStream]::new()
    $gz = [System.IO.Compression.GZipStream]::new($ms, [System.IO.Compression.CompressionMode]::Compress)
    $bytes = [Text.Encoding]::UTF8.GetBytes($Text)
    $gz.Write($bytes, 0, $bytes.Length)
    $gz.Dispose()
    $encoded = [Convert]::ToBase64String($ms.ToArray())
    $ms.Dispose()
    return $encoded
}

function New-FleetCliInlineBootstrap {
    <# Self-contained remote script: decompresses and executes the embedded
       payload without ever awaiting stdin (#4866). #>
    param([string]$Payload)
    $b64 = Get-FleetCliGzipBase64 -Text $Payload
    return "`$d=[Convert]::FromBase64String('$b64');" +
           "`$m=[System.IO.MemoryStream]::new(`$d);" +
           "`$g=[System.IO.Compression.GZipStream]::new(`$m,[System.IO.Compression.CompressionMode]::Decompress);" +
           "`$r=[System.IO.StreamReader]::new(`$g,[System.Text.Encoding]::UTF8);" +
           "& ([ScriptBlock]::Create(`$r.ReadToEnd()))"
}

function Get-FleetCliInlineEncodedCommand {
    param([string]$Payload)
    return [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes((New-FleetCliInlineBootstrap -Payload $Payload)))
}

function Set-FleetCliArgumentList {
    <# Windows PowerShell 5.1 on .NET < 4.8 exposes no ProcessStartInfo.ArgumentList
       (it reads as $null); those hosts get a CommandLineToArgvW-safe quoted
       .Arguments string instead. #>
    param($StartInfo, [string[]]$Arguments)
    if ($null -ne $StartInfo.ArgumentList) {
        foreach ($a in $Arguments) { $StartInfo.ArgumentList.Add($a) }
        return
    }
    $StartInfo.Arguments = ($Arguments | ForEach-Object {
        if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ }
    }) -join ' '
}

function New-FleetCliProbePayload {
    param([string[]]$Clis)
    $quoted = ($Clis | ForEach-Object { "'" + ($_ -replace "'", "''") + "'" }) -join ', '
    $template = @'
$out = [ordered]@{}
foreach ($cli in @(__CLIS__)) {
    $out[$cli] = [bool](Get-Command -Name $cli -CommandType Application -ErrorAction SilentlyContinue)
}
'FCLI_JSON:' + (ConvertTo-Json -Compress $out)
'@
    return $template.Replace('__CLIS__', $quoted)
}

function New-FleetCliSshArgv {
    <# Picks the probe transport per #4866: stdin-free inline (gzip+base64
       -EncodedCommand + ssh -n) while the remote command stays inside the
       shell's character budget; otherwise the 148-char stdin bootstrap of
       #4843. Returns @{ argv = ...; stdin_payload = ... } — stdin_payload is
       $null for inline, so no stdin write (and no EOF dependency) ever occurs. #>
    param([string]$HostName, [string[]]$SshCommand, [int]$ConnectTimeoutSec, [string]$RemoteShell,
          [string]$Payload, [int]$RemoteArgvCharBudget)
    $options = @(
        '-o', 'BatchMode=yes', '-o', "ConnectTimeout=$ConnectTimeoutSec",
        '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2'
    )
    $inlineCommand = "$RemoteShell -NoProfile -NonInteractive -EncodedCommand " +
        (Get-FleetCliInlineEncodedCommand -Payload $Payload)
    if ($inlineCommand.Length -le $RemoteArgvCharBudget) {
        return @{ argv = @($SshCommand) + $options + @('-n', $HostName, $inlineCommand); stdin_payload = $null }
    }
    return @{
        argv = @($SshCommand) + $options + @(
            $HostName, $RemoteShell, '-NoProfile', '-NonInteractive',
            '-EncodedCommand', (Get-FleetCliEncodedBootstrap)
        )
        stdin_payload = $Payload
    }
}

function Start-FleetCliProbe {
    <# Launches one bounded ssh probe; the wall-clock deadline is enforced by Complete-FleetCliProbe. #>
    param([string]$HostName, $Plan)
    $argv = $Plan.argv
    $psi = [System.Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $argv[0]
    Set-FleetCliArgumentList -StartInfo $psi -Arguments @($argv[1..($argv.Count - 1)])
    $usesStdin = $null -ne $Plan.stdin_payload
    $psi.RedirectStandardOutput = $psi.RedirectStandardError = $true
    $psi.RedirectStandardInput = $usesStdin
    $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
    $proc = [System.Diagnostics.Process]::new()
    $proc.StartInfo = $psi
    [void]$proc.Start()
    if ($usesStdin) {
        $proc.StandardInput.Write($Plan.stdin_payload)
        $proc.StandardInput.Close()
    }
    return @{ host = $HostName; proc = $proc; stdoutTask = $proc.StandardOutput.ReadToEndAsync(); stderrTask = $proc.StandardError.ReadToEndAsync() }
}

function Read-FleetCliTask {
    param($Task, [int]$WaitMs)
    try {
        [void]$Task.Wait($WaitMs)
        return $Task.Result
    } catch {
        return ''
    }
}

function Stop-FleetCliProbeProcess {
    param($Proc)
    try { $Proc.Kill($true) } catch { try { $Proc.Kill() } catch { } }
    try { [void]$Proc.WaitForExit(2000) } catch { }
}

function Complete-FleetCliProbe {
    <# Waits until the shared deadline, kills hung children, and parses the FCLI_JSON line. #>
    param($Probe, [datetime]$Deadline, [int]$TimeoutSec)
    $hostName = $Probe.host
    $proc = $Probe.proc
    $remaining = [int][Math]::Max(0, ($Deadline - (Get-Date)).TotalMilliseconds)
    $exited = $proc.WaitForExit($remaining)
    if (-not $exited) {
        Stop-FleetCliProbeProcess -Proc $proc
        $out = (Read-FleetCliTask -Task $Probe.stdoutTask -WaitMs 1000).Trim()
        $err = (Read-FleetCliTask -Task $Probe.stderrTask -WaitMs 1000).Trim()
        return @{ online = $false; error = "probe timeout on '$hostName' after ${TimeoutSec}s (killed; stdout=$out stderr=$err)" }
    }
    $stdout = Read-FleetCliTask -Task $Probe.stdoutTask -WaitMs 3000
    $stderr = Read-FleetCliTask -Task $Probe.stderrTask -WaitMs 3000
    if ($proc.ExitCode -ne 0) {
        return @{ online = $false; error = "probe of '$hostName' failed: exit=$($proc.ExitCode) $($stderr.Trim())" }
    }
    $line = ($stdout -split "`r?`n" | Where-Object { $_ -like 'FCLI_JSON:*' } | Select-Object -First 1)
    if (-not $line) {
        return @{ online = $false; error = "probe of '$hostName' returned no FCLI_JSON payload" }
    }
    $parsed = [ordered]@{}
    foreach ($prop in ($line.Substring(10) | ConvertFrom-Json).PSObject.Properties) {
        $parsed[$prop.Name] = [bool]$prop.Value
    }
    return @{ online = $true; clis = $parsed }
}

function Get-FleetCliLaneTarget {
    <# 18-24 lane target with reviewer-first reservation and refill-host auto-refill (#5102).
       Mirrors backend/coordination/lane_target.py: implementers stop at
       LaneTargetMax-ReviewerReserve, reviewers may use the reserved slots, and
       the refill host (passed as -RefillHost) starts
       only enough lanes to reach LaneTargetMin, bounded by free slots. #>
    param([int]$Active, [int]$LaneTargetMin = 18, [int]$LaneTargetMax = 24,
          [int]$ReviewerReserve = 4, [bool]$RefillHostOnline = $false, [int]$RefillFreeSlots = 0)
    if ($Active -lt 0) { throw "Active must be >= 0, got $Active" }
    if ($LaneTargetMin -lt 0 -or $LaneTargetMax -lt $LaneTargetMin) { throw "invalid lane target band" }
    if ($RefillFreeSlots -lt 0) { throw "RefillFreeSlots must be >= 0, got $RefillFreeSlots" }
    $deficit = [Math]::Max(0, $LaneTargetMin - $Active)
    $status = if ($Active -lt $LaneTargetMin) { 'below_minimum' }
        elseif ($Active -gt $LaneTargetMax) { 'over_maximum' } else { 'in_target' }
    if ($deficit -eq 0) { $reason = 'at_or_above_minimum'; $toStart = 0 }
    elseif (-not $RefillHostOnline) { $reason = 'refill_offline'; $toStart = 0 }
    elseif ($RefillFreeSlots -eq 0) { $reason = 'refill_at_capacity'; $toStart = 0 }
    else { $reason = 'below_target_refill'; $toStart = [Math]::Min($deficit, $RefillFreeSlots) }
    return [ordered]@{
        min = $LaneTargetMin; max = $LaneTargetMax; active = $Active; status = $status
        deficit = $deficit; excess = [Math]::Max(0, $Active - $LaneTargetMax)
        headroom = [Math]::Max(0, $LaneTargetMax - $Active)
        reviewer_reserve = $ReviewerReserve
        reviewer_first_threshold = $LaneTargetMax - $ReviewerReserve
        refill = @{ online = $RefillHostOnline; free_slots = $RefillFreeSlots; deficit = $deficit; to_start = $toStart; reason = $reason; model_tier = 'routine'; is_premium = $false; premium_lane = $false; complex_work = $false }
    }
}

function Resolve-FleetCliObservedKey {
    <# A lane status or vacancy host/kind: a non-empty string, trimmed and lowercased.
       bool, numeric and missing values are contract errors, never silent defaults. #>
    param($Value, [string]$Name)
    if ($null -eq $Value -or $Value -isnot [string] -or -not $Value.Trim()) {
        throw "$Name must be a non-empty string, got '$Value'"
    }
    return $Value.Trim().ToLowerInvariant()
}

function Resolve-FleetCliObservedSlots {
    <# A slot count must be a real integer: bool, float (incl. NaN/inf), string and
       negative values fail, mirroring coordination/lane_target.py:_require_int_slot. #>
    param($Value, [string]$Name)
    if ($Value -is [bool] -or $null -eq $Value -or -not ($Value -is [int] -or $Value -is [long])) {
        throw "$Name must be an int, got '$Value'"
    }
    if ($Value -lt 0) { throw "$Name must be >= 0, got $Value" }
    return [int]$Value
}

function Get-FleetCliObservedRefill {
    <# Observed-state refill (#5302): mirrors coordination/lane_target.plan_observed_refill.
       Pre: Lanes are live-inventory rows carrying a Status string, Vacancies are
       observation records (Host, Kind, integer FreeSlots >= 0), RefillHost names the
       host whose vacancies are the refill capacity. Malformed rows throw.
       Post: active lanes and free slots are derived from those rows, the refill host
       is online only when it emitted a vacancy record, and refill.launch_kinds has
       exactly refill.to_start entries with every e2e vacancy scheduled first. #>
    param([object[]]$Lanes = @(), [object[]]$Vacancies = @(), [string]$RefillHost = '',
          [int]$LaneTargetMin = 18, [int]$LaneTargetMax = 24, [int]$ReviewerReserve = 4)
    if (-not $RefillHost -or -not $RefillHost.Trim()) {
        throw "RefillHost is required for observed-state refill: vacancies carry no owner otherwise"
    }
    $hostKey = $RefillHost.Trim().ToLowerInvariant()
    $rowsSeen = 0
    $occupying = 0
    foreach ($row in @($Lanes)) {
        if ($row -is [bool] -or $null -eq $row -or $row -isnot [System.Management.Automation.PSCustomObject]) {
            throw "lane inventory row must be a mapping, got '$row'"
        }
        $rowsSeen++
        $status = Resolve-FleetCliObservedKey -Value $row.status -Name 'lane status'
        # Fail closed: only stale/ended free a lane slot, so vocabulary drift never over-refills.
        if ($status -ne 'stale' -and $status -ne 'ended') { $occupying++ }
    }
    $records = 0
    $freeSlots = 0
    $e2eFreeSlots = 0
    $e2eRuns = @()
    $otherRuns = @()
    foreach ($row in @($Vacancies)) {
        if ($row -is [bool] -or $null -eq $row -or $row -isnot [System.Management.Automation.PSCustomObject]) {
            throw "vacancy row must be a mapping, got '$row'"
        }
        $recordHost = Resolve-FleetCliObservedKey -Value $row.host -Name 'vacancy host'
        $kind = Resolve-FleetCliObservedKey -Value $row.kind -Name 'vacancy kind'
        $slots = Resolve-FleetCliObservedSlots -Value $row.free_slots -Name 'free_slots'
        if ($recordHost -ne $hostKey) { continue }
        $records++
        $freeSlots += $slots
        if ($kind -eq 'e2e' -or $kind -eq 'end-to-end') {
            $e2eFreeSlots += $slots
            $e2eRuns += , @($kind, $slots)
        } else {
            $otherRuns += , @($kind, $slots)
        }
    }
    $section = Get-FleetCliLaneTarget -Active $occupying -LaneTargetMin $LaneTargetMin `
        -LaneTargetMax $LaneTargetMax -ReviewerReserve $ReviewerReserve `
        -RefillHostOnline ($records -gt 0) -RefillFreeSlots $freeSlots
    $queue = [System.Collections.Generic.List[string]]::new()
    $toStart = [int]$section.refill.to_start
    foreach ($run in @(@($e2eRuns) + @($otherRuns))) {
        for ($i = 0; $i -lt $run[1] -and $queue.Count -lt $toStart; $i++) { $queue.Add($run[0]) }
    }
    $section.refill.host = $hostKey
    $section.refill.e2e_free_slots = $e2eFreeSlots
    $section.refill.launch_kinds = @($queue)
    $section.observed = [ordered]@{ lanes = $rowsSeen; active_lanes = $occupying; vacancies = $records }
    return $section
}

function Read-FleetCliObservedState {
    <# Observed-state input for -ObservedStateFile (#5302): {"lanes": [...], "vacancies": [...]}.
       Post: returns @{ lanes = @(...); vacancies = @(...) }; a missing file, an
       unparsable document, a non-object document, or a missing/null/non-array
       lanes or vacancies key throws rather than reading as an empty fleet.
       An explicit [] for either key stays valid. #>
    param([string]$Path)
    if (-not $Path -or -not $Path.Trim()) { throw "ObservedStateFile is required" }
    if (-not (Test-Path -LiteralPath $Path)) { throw "observed state file not found: $Path" }
    $raw = Get-Content -LiteralPath $Path -Raw
    if (-not $raw -or -not $raw.Trim()) { throw "observed state file is empty: $Path" }
    $state = ConvertFrom-Json -InputObject $raw
    if ($null -eq $state -or $state -isnot [System.Management.Automation.PSCustomObject]) {
        throw "observed state document must be a JSON object with 'lanes' and 'vacancies' arrays: $Path"
    }
    $props = @{}
    foreach ($prop in $state.PSObject.Properties) { $props[$prop.Name.ToLowerInvariant()] = $prop }
    foreach ($name in @('lanes', 'vacancies')) {
        if (-not $props.ContainsKey($name)) {
            throw "observed state document must carry both 'lanes' and 'vacancies' arrays; missing '$name': $Path"
        }
        if ($null -eq $props[$name].Value -or $props[$name].Value -isnot [array]) {
            throw "observed state '$name' must be a non-null array: $Path"
        }
    }
    return @{
        lanes = @($props['lanes'].Value)
        vacancies = @($props['vacancies'].Value)
    }
}

function Invoke-FleetCliInventory {
    param([string[]]$Hosts, [string[]]$Clis, [int]$RemoteTimeoutSec, [int]$ConnectTimeoutSec,
          [string]$RemoteShell, [string[]]$SshCommand, [int]$RemoteArgvCharBudget,
          [int]$LaneTargetMin = 18, [int]$LaneTargetMax = 24, [int]$ReviewerReserve = 4,
          [string]$RefillHost = '', [int]$RefillFreeSlots = 0, [string]$ObservedStateFile = '')
    $payload = New-FleetCliProbePayload -Clis $Clis
    $deadline = (Get-Date).AddSeconds($RemoteTimeoutSec)
    $hostsMap = [ordered]@{}
    $warnings = [System.Collections.Generic.List[string]]::new()
    $running = [ordered]@{}
    foreach ($h in $Hosts) {
        $plan = New-FleetCliSshArgv -HostName $h -SshCommand $SshCommand -ConnectTimeoutSec $ConnectTimeoutSec `
            -RemoteShell $RemoteShell -Payload $payload -RemoteArgvCharBudget $RemoteArgvCharBudget
        try {
            $running[$h] = Start-FleetCliProbe -HostName $h -Plan $plan
        } catch {
            $hostsMap[$h] = @{ online = $false; error = "probe of '$h' could not start: $($_.Exception.Message)" }
            $warnings.Add("probe of '$h' could not start: $($_.Exception.Message)")
        }
    }
    $activeTotal = 0
    foreach ($h in $running.Keys) {
        $res = Complete-FleetCliProbe -Probe $running[$h] -Deadline $deadline -TimeoutSec $RemoteTimeoutSec
        $perHost = 0
        if ($res.online) {
            foreach ($v in $res.clis.Values) { if ($v) { $perHost++ } }
            $hostsMap[$h] = @{ online = $true; clis = $res.clis; count = $perHost }
        } else {
            $hostsMap[$h] = @{ online = $false; error = $res.error }
            $warnings.Add($res.error)
        }
        $activeTotal += $perHost
    }
    $parts = foreach ($h in $hostsMap.Keys) {
        $entry = $hostsMap[$h]
        "$h=$(if ($entry.online) { $entry.count } else { 0 })"
    }
    $refillOnline = $false
    if ($RefillHost -and $hostsMap.Contains($RefillHost)) { $refillOnline = [bool]$hostsMap[$RefillHost].online }
    # Observed state, when supplied, replaces the installed-CLI counter as the refill
    # input (#5302); the section keeps its shape, so existing readers are unaffected.
    $laneTarget = if ($ObservedStateFile) {
        $observed = Read-FleetCliObservedState -Path $ObservedStateFile
        Get-FleetCliObservedRefill -Lanes $observed.lanes -Vacancies $observed.vacancies -RefillHost $RefillHost `
            -LaneTargetMin $LaneTargetMin -LaneTargetMax $LaneTargetMax -ReviewerReserve $ReviewerReserve
    } else {
        Get-FleetCliLaneTarget -Active $activeTotal -LaneTargetMin $LaneTargetMin `
            -LaneTargetMax $LaneTargetMax -ReviewerReserve $ReviewerReserve `
            -RefillHostOnline $refillOnline -RefillFreeSlots $RefillFreeSlots
    }
    return [ordered]@{
        generated_at   = (Get-Date).ToUniversalTime().ToString('o')
        complete       = ($warnings.Count -eq 0)
        summary        = "ACTIVE: $activeTotal | $($parts -join ' ')"
        lane_target    = $laneTarget
        probe_warnings = @($warnings)
        hosts          = $hostsMap
    }
}

function Resolve-FleetCliHosts {
    param([string[]]$Hosts, [string]$HostsFile)
    if ($Hosts) { return $Hosts }
    $file = if ($HostsFile) { $HostsFile }
    elseif ($env:FLEET_CLI_INVENTORY_HOSTS) { $env:FLEET_CLI_INVENTORY_HOSTS }
    else { Join-Path $HOME '.config/runner-dashboard/fleet-cli-inventory.json' }
    if (-not (Test-Path $file)) { return @() }
    $raw = Get-Content $file -Raw
    if ($file -like '*.json') {
        $json = $raw | ConvertFrom-Json
        if ($json.hosts) { return @($json.hosts) }
        return @($json)
    }
    return @($raw -split "`r?`n" | Where-Object { $_.Trim() })
}

if ($MyInvocation.InvocationName -eq '.') { return }

$ErrorActionPreference = 'Stop'
# pwsh -File binds array parameters one token per element; accept the natural
# comma form as well so callers can pass -Hosts a,b from any shell.
$Hosts = @($Hosts | ForEach-Object { $_ -split ',' } | Where-Object { $_.Trim() })
$Clis = @($Clis | ForEach-Object { $_ -split ',' } | Where-Object { $_.Trim() })
$SshCommand = @($SshCommand | ForEach-Object { $_ -split ',' } | Where-Object { $_.Trim() })
$hostList = Resolve-FleetCliHosts -Hosts $Hosts -HostsFile $HostsFile
if (-not $hostList) {
    '{"error": "no hosts: pass -Hosts or -HostsFile"}' | Write-Error
    exit 2
}

$report = Invoke-FleetCliInventory -Hosts $hostList -Clis $Clis -RemoteTimeoutSec $RemoteTimeoutSec `
    -ConnectTimeoutSec $ConnectTimeoutSec -RemoteShell $RemoteShell -SshCommand $SshCommand `
    -RemoteArgvCharBudget $RemoteArgvCharBudget -LaneTargetMin $LaneTargetMin -LaneTargetMax $LaneTargetMax `
    -ReviewerReserve $ReviewerReserve -RefillHost $RefillHost -RefillFreeSlots $RefillFreeSlots `
    -ObservedStateFile $ObservedStateFile

$reportJson = ConvertTo-Json -InputObject $report -Compress -Depth 6
Write-Output $reportJson

if ($report.complete) {
    $target = if ($OutFile) { $OutFile }
    elseif ($env:FLEET_CLI_INVENTORY_LAST) { $env:FLEET_CLI_INVENTORY_LAST }
    else { Join-Path (Get-Location) 'fleet-cli-inventory-last.json' }
    $parent = Split-Path -Parent $target
    if ($parent -and -not (Test-Path $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
    $temp = "$target.tmp"
    Set-Content -Path $temp -Value $reportJson -Encoding utf8
    Move-Item -Path $temp -Destination $target -Force
    exit 0
}
# Partial probe: the last-known-good snapshot must survive untouched (#4843).
exit 1
