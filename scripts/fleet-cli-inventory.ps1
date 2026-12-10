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
    [int]$RefillFreeSlots = 0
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
        refill = @{ online = $RefillHostOnline; free_slots = $RefillFreeSlots; deficit = $deficit; to_start = $toStart; reason = $reason }
    }
}

function Invoke-FleetCliInventory {
    param([string[]]$Hosts, [string[]]$Clis, [int]$RemoteTimeoutSec, [int]$ConnectTimeoutSec,
          [string]$RemoteShell, [string[]]$SshCommand, [int]$RemoteArgvCharBudget,
          [int]$LaneTargetMin = 18, [int]$LaneTargetMax = 24, [int]$ReviewerReserve = 4,
          [string]$RefillHost = '', [int]$RefillFreeSlots = 0)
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
    return [ordered]@{
        generated_at   = (Get-Date).ToUniversalTime().ToString('o')
        complete       = ($warnings.Count -eq 0)
        summary        = "ACTIVE: $activeTotal | $($parts -join ' ')"
        lane_target    = (Get-FleetCliLaneTarget -Active $activeTotal -LaneTargetMin $LaneTargetMin `
            -LaneTargetMax $LaneTargetMax -ReviewerReserve $ReviewerReserve `
            -RefillHostOnline $refillOnline -RefillFreeSlots $RefillFreeSlots)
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
    -ReviewerReserve $ReviewerReserve -RefillHost $RefillHost -RefillFreeSlots $RefillFreeSlots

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
