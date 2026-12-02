<#
.SYNOPSIS
fleet-cli-inventory.ps1 - Bounded parallel fleet CLI inventory over SSH (#4843).

.DESCRIPTION
Probes every fleet host in parallel for installed fleet CLI agents and prints
one JSON report on stdout. The snapshot refreshes only when ALL hosts answered:
a partial probe must never overwrite fleet-cli-inventory-last.json, because a
missing host would later read as a false went_offline transition.

Hardening this replaces (the untracked OpenBot copy stalled a lane-keeper run):
ssh runs BatchMode/ConnectTimeout/ServerAlive* so no auth prompt or half-open
link blocks forever; the probe script travels over STDIN to a tiny
powershell -EncodedCommand bootstrap, keeping the argv far below cmd.exe's
8,191-character limit; every child is a System.Diagnostics.Process bounded by
a shared wall-clock deadline and killed when it passes.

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
    [string[]]$Clis = @('claude', 'codex', 'gemini', 'agy', 'cursor-agent', 'grok', 'qwen', 'cline', 'ollama', 'jules'),
    [int]$RemoteTimeoutSec = 30,
    [int]$ConnectTimeoutSec = 8,
    [string]$RemoteShell = 'powershell',
    # argv prefix for the ssh launcher; override in tests to inject a stub.
    [string[]]$SshCommand = @('ssh'),
    [string]$OutFile = ''
)

function Get-FleetCliBootstrap {
    <# Remote one-liner: build the probe ScriptBlock from everything piped to stdin. #>
    return '& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))'
}

function Get-FleetCliEncodedBootstrap {
    return [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes((Get-FleetCliBootstrap)))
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
    param([string]$HostName, [string[]]$SshCommand, [int]$ConnectTimeoutSec, [string]$RemoteShell)
    return @($SshCommand) + @(
        '-o', 'BatchMode=yes', '-o', "ConnectTimeout=$ConnectTimeoutSec",
        '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2',
        $HostName, $RemoteShell, '-NoProfile', '-NonInteractive',
        '-EncodedCommand', (Get-FleetCliEncodedBootstrap)
    )
}

function Start-FleetCliProbe {
    <# Launches one bounded ssh probe; the wall-clock deadline is enforced by Complete-FleetCliProbe. #>
    param([string]$HostName, [string[]]$SshArgv, [string]$Payload)
    $psi = [System.Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $SshArgv[0]
    for ($i = 1; $i -lt $SshArgv.Count; $i++) { $psi.ArgumentList.Add($SshArgv[$i]) }
    $psi.RedirectStandardInput = $psi.RedirectStandardOutput = $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
    $proc = [System.Diagnostics.Process]::new()
    $proc.StartInfo = $psi
    [void]$proc.Start()
    $proc.StandardInput.Write($Payload)
    $proc.StandardInput.Close()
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

function Invoke-FleetCliInventory {
    param([string[]]$Hosts, [string[]]$Clis, [int]$RemoteTimeoutSec, [int]$ConnectTimeoutSec,
          [string]$RemoteShell, [string[]]$SshCommand)
    $payload = New-FleetCliProbePayload -Clis $Clis
    $deadline = (Get-Date).AddSeconds($RemoteTimeoutSec)
    $hostsMap = [ordered]@{}
    $warnings = [System.Collections.Generic.List[string]]::new()
    $running = [ordered]@{}
    foreach ($h in $Hosts) {
        $argv = New-FleetCliSshArgv -HostName $h -SshCommand $SshCommand -ConnectTimeoutSec $ConnectTimeoutSec -RemoteShell $RemoteShell
        try {
            $running[$h] = Start-FleetCliProbe -HostName $h -SshArgv $argv -Payload $payload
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
    return [ordered]@{
        generated_at   = (Get-Date).ToUniversalTime().ToString('o')
        complete       = ($warnings.Count -eq 0)
        summary        = "ACTIVE: $activeTotal | $($parts -join ' ')"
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
    -ConnectTimeoutSec $ConnectTimeoutSec -RemoteShell $RemoteShell -SshCommand $SshCommand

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
