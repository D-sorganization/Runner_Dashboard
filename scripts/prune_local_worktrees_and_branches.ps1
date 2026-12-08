<#
.SYNOPSIS
    Prune local git worktrees and local branches. Dry-run is the default.

.DESCRIPTION
    A daily routine passes -Root, a directory of primary checkouts. Without
    -Apply the script only writes an audit. Apply skips a dirty worktree, a
    worktree whose path is in use by a live process, any name or path for
    pr-10507 or pr-10633, the Brick repo, and branches named main, master, # pragma: allowlist private-topology
    gh-pages, release/*, or the checkout's default branch.

    -ProcessSnapshot is a fixture process table. When it is set, the machine
    is not scanned. The drive root and the user profile are refused before
    any git command runs.

    -FixturePath replays a JSON decision fixture. -RepoRoot scans those
    checkouts when -Root is omitted.

.PARAMETER Root
    Directory to scan. Required. Only this directory and its immediate child
    primary checkouts are considered.

.PARAMETER ProcessSnapshot
    JSON object {"processes":[{"pid":1,"paths":["D:\\worktree"]}]}.

.PARAMETER AuditPath
    Optional file that receives the same JSON audit written to stdout.

.PARAMETER Apply
    Remove eligible linked worktrees and delete eligible merged local
    branches. Omit it for a dry run.

.PARAMETER FixturePath
    JSON decision fixture. When this path is set, the script writes that
    fixture's decisions and does not scan a checkout.

.PARAMETER RepoRoot
    Primary checkouts for the decision scan. Used when -Root is omitted.
#>
[CmdletBinding()]
param(
    [string]$Root = '',

    [string]$ProcessSnapshot = '',

    [string]$AuditPath = '',

    [switch]$Apply,

    [string]$FixturePath = '',

    [string[]]$RepoRoot
)

$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
if (Get-Variable -Name PSNativeCommandUseErrorActionPreference -Scope Global -ErrorAction SilentlyContinue) {
    $Global:PSNativeCommandUseErrorActionPreference = $false
}

$ProtectedTokens = @('pr-10507', 'pr-10633')

# Mirrors backend/worktree_ignored_policy.py: only known build debris may be
# destroyed with a worktree. Unknown ignored paths block the removal.
$RegenerableIgnoredPrefixes = @(
    '__pycache__/',
    'node_modules/',
    '.venv/',
    '.pytest_cache/',
    '.ruff_cache/',
    '.mypy_cache/',
    'dist/',
    'build/',
    'target/',
    '.staff/',
    '.gemini/',
    '.gaai/',
    '.tox/',
    '.eggs/',
    '.egg-info/',
    'htmlcov/',
    '.coverage',
    '.cache/'
)

function ConvertTo-JsonString {
    param([AllowNull()][string]$Value)
    if ($null -eq $Value) { return 'null' }
    $builder = New-Object System.Text.StringBuilder
    [void]$builder.Append('"')
    foreach ($char in $Value.ToCharArray()) {
        switch ($char) {
            '"' { [void]$builder.Append('\"') }
            '\' { [void]$builder.Append('\\') }
            "`n" { [void]$builder.Append('\n') }
            "`r" { [void]$builder.Append('\r') }
            "`t" { [void]$builder.Append('\t') }
            default { [void]$builder.Append($char) }
        }
    }
    [void]$builder.Append('"')
    return $builder.ToString()
}

function Write-AuditJson {
    param(
        [bool]$DryRun,
        [string]$RootPath,
        $Entries
    )
    $builder = New-Object System.Text.StringBuilder
    [void]$builder.Append('{')
    [void]$builder.Append('"dry_run":')
    [void]$builder.Append($(if ($DryRun) { 'true' } else { 'false' }))
    [void]$builder.Append(',"root":')
    [void]$builder.Append((ConvertTo-JsonString $RootPath))
    [void]$builder.Append(',"entries":[')
    $first = $true
    foreach ($entry in $Entries) {
        if (-not $first) { [void]$builder.Append(',') }
        $first = $false
        [void]$builder.Append('{')
        [void]$builder.Append('"kind":')
        [void]$builder.Append((ConvertTo-JsonString $entry.Kind))
        [void]$builder.Append(',"repo":')
        [void]$builder.Append((ConvertTo-JsonString $entry.Repo))
        [void]$builder.Append(',"path":')
        if ([string]::IsNullOrEmpty($entry.Path)) { [void]$builder.Append('null') }
        else { [void]$builder.Append((ConvertTo-JsonString $entry.Path)) }
        [void]$builder.Append(',"name":')
        [void]$builder.Append((ConvertTo-JsonString $entry.Name))
        [void]$builder.Append(',"branch":')
        [void]$builder.Append((ConvertTo-JsonString $entry.Branch))
        [void]$builder.Append(',"action":')
        [void]$builder.Append((ConvertTo-JsonString $entry.Action))
        [void]$builder.Append(',"reason":')
        [void]$builder.Append((ConvertTo-JsonString $entry.Reason))
        [void]$builder.Append(',"pid":')
        if ($null -eq $entry.ProcessId) { [void]$builder.Append('null') }
        else { [void]$builder.Append([string][int]$entry.ProcessId) }
        [void]$builder.Append('}')
    }
    [void]$builder.Append(']}')
    return $builder.ToString()
}

function Normalize-PathText {
    param([AllowNull()][string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) { return '' }
    try {
        return [System.IO.Path]::GetFullPath($Value).TrimEnd('\', '/')
    } catch {
        return $Value.TrimEnd('\', '/')
    }
}

function Test-UnsafeRoot {
    param([string]$FullPath)
    $trim = $FullPath.TrimEnd('\', '/')
    if ($trim -match '^[A-Za-z]:$') { return $true }
    if ($trim -eq '' -or $trim -eq '/') { return $true }
    foreach ($candidate in @($env:USERPROFILE, $env:HOME)) {
        if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
        $homePath = Normalize-PathText $candidate
        if ($homePath -and $trim.Equals($homePath, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function Invoke-Git {
    param(
        [string]$Repo,
        [string[]]$GitArgs
    )
    $hook = if ($env:OS -eq 'Windows_NT') { '\\.\NUL' } else { '/dev/null' }
    $saved = @{}
    foreach ($name in @('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_PREFIX')) {
        if (Test-Path -LiteralPath "Env:$name") {
            $saved[$name] = (Get-Item -LiteralPath "Env:$name").Value
            Remove-Item -LiteralPath "Env:$name"
        }
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & git -c core.fsmonitor=false -c "core.hooksPath=$hook" -C $Repo @GitArgs 2>&1
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
        foreach ($name in @($saved.Keys)) {
            Set-Item -LiteralPath "Env:$name" -Value $saved[$name]
        }
    }
    $text = (@($output) | ForEach-Object { "$_" }) -join "`n"
    return [pscustomobject]@{ Code = $code; Text = $text }
}

function Test-RegenerableIgnoredPath {
    param([AllowNull()][string]$RelativePath)
    # Contract: unknown paths fail closed. Mirrors
    # backend/worktree_ignored_policy.is_regenerable_ignored_path.
    if ([string]::IsNullOrWhiteSpace($RelativePath)) { return $false }
    $norm = ($RelativePath -replace '\\', '/').Trim()
    while ($norm.StartsWith('./')) { $norm = $norm.Substring(2) }
    $norm = $norm.TrimStart('/')
    if (-not $norm) { return $false }
    if (($norm -split '/') -contains '..') { return $false }
    foreach ($prefix in $RegenerableIgnoredPrefixes) {
        $bare = $prefix.TrimEnd('/')
        if ($prefix.EndsWith('/')) {
            if ($norm -eq $bare -or $norm.StartsWith($prefix, [System.StringComparison]::Ordinal)) { return $true }
        }
        elseif ($norm -eq $bare -or $norm.StartsWith($bare + '/', [System.StringComparison]::Ordinal)) {
            return $true
        }
        elseif ($bare.StartsWith('.') -and ('/' + $norm + '/').Contains('/' + $bare + '/')) {
            return $true
        }
    }
    return $false
}

function Get-WorktreeLocalDataReason {
    param([string]$Worktree)
    # Issue 4999: `git status --porcelain` does not list ignored files, yet
    # `worktree remove --force` deletes them. Any ignored path outside the
    # regenerable allowlist is data, so the worktree stays.
    $status = Invoke-Git $Worktree @('status', '--porcelain', '--ignored')
    if ($status.Code -ne 0) { return 'git_error' }
    $dirty = $false
    $ignored = $false
    foreach ($line in @(($status.Text -replace "`r", '') -split "`n")) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        if ($line.StartsWith('!! ')) {
            $rel = $line.Substring(3).Trim()
            if ($rel -and -not (Test-RegenerableIgnoredPath $rel)) { $ignored = $true }
        }
        else {
            $dirty = $true
        }
    }
    if ($dirty) { return 'dirty' }
    if ($ignored) { return 'ignored_files' }
    return ''
}

function Get-BranchMergeState {
    param(
        [string]$Repo,
        [string]$Branch,
        [string]$DefaultBranch
    )
    $state = [pscustomobject]@{ Merged = $false; Gone = $false; Unique = $false }
    if ([string]::IsNullOrWhiteSpace($DefaultBranch)) { return $state }
    $ancestor = Invoke-Git $Repo @('merge-base', '--is-ancestor', $Branch, $DefaultBranch)
    if ($ancestor.Code -eq 0) {
        $state.Merged = $true
        return $state
    }
    # Issue 4999: [gone] means the remote ref disappeared, not that the work
    # landed. Squash merges leave no ancestry either, so compare patch ids
    # with `git cherry`: '-' means already upstream, '+' means unique work.
    $track = Invoke-Git $Repo @('for-each-ref', '--format=%(upstream:track)', "refs/heads/$Branch")
    if ($track.Code -ne 0 -or $track.Text -notmatch '\[gone\]') { return $state }
    $state.Gone = $true
    $cherry = Invoke-Git $Repo @('cherry', $DefaultBranch, $Branch)
    if ($cherry.Code -ne 0) {
        $state.Unique = $true
        return $state
    }
    foreach ($line in @(($cherry.Text -replace "`r", '') -split "`n")) {
        if ($line.TrimStart().StartsWith('+')) {
            $state.Unique = $true
            break
        }
    }
    $state.Merged = -not $state.Unique
    return $state
}

function Test-PrimaryCheckout {
    param([string]$Path)
    $gitPath = Join-Path $Path '.git'
    return Test-Path -LiteralPath $gitPath -PathType Container
}

function Get-PrimaryRepos {
    param([string]$RootPath)
    $found = New-Object System.Collections.Generic.List[string]
    if (Test-PrimaryCheckout $RootPath) { $found.Add((Normalize-PathText $RootPath)) }
    foreach ($child in @(Get-ChildItem -LiteralPath $RootPath -Force -Directory -ErrorAction SilentlyContinue)) {
        if (Test-PrimaryCheckout $child.FullName) { $found.Add((Normalize-PathText $child.FullName)) }
    }
    return ,$found
}

function Test-BrickRepo {
    param([string]$Repo)
    $leaf = Split-Path -Leaf $Repo
    if ($leaf.Equals('Brick', [System.StringComparison]::OrdinalIgnoreCase)) { return $true } # pragma: allowlist private-topology
    $remote = Invoke-Git $Repo @('remote', 'get-url', 'origin')
    if ($remote.Code -eq 0) {
        $url = $remote.Text.Trim()
        if ($url -match '(?i)[/:]Brick(\.git)?$') { return $true } # pragma: allowlist private-topology
    }
    return $false
}

function Test-ProtectedToken {
    param(
        [AllowNull()][string]$PathValue,
        [AllowNull()][string]$BranchValue
    )
    $segments = @()
    if ($PathValue) { $segments += @($PathValue -split '[\\/]+') }
    if ($BranchValue) { $segments += @($BranchValue -split '[\\/]+') }
    foreach ($segment in $segments) {
        if ([string]::IsNullOrWhiteSpace($segment)) { continue }
        foreach ($token in $ProtectedTokens) {
            if ($segment.IndexOf($token, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
                return $true
            }
        }
    }
    return $false
}

function Test-ProtectedBranchName {
    param(
        [AllowNull()][string]$Name,
        [AllowNull()][string]$DefaultBranch
    )
    if ([string]::IsNullOrWhiteSpace($Name)) { return $false }
    $lower = $Name.ToLowerInvariant()
    if ($lower -eq 'main' -or $lower -eq 'master' -or $lower -eq 'gh-pages') { return $true }
    if ($lower.StartsWith('release/')) { return $true }
    if ($DefaultBranch -and $lower -eq $DefaultBranch.ToLowerInvariant()) { return $true }
    return $false
}

function Get-DefaultBranch {
    param([string]$Repo)
    $head = Invoke-Git $Repo @('symbolic-ref', '--short', 'HEAD')
    if ($head.Code -eq 0 -and -not [string]::IsNullOrWhiteSpace($head.Text)) {
        return $head.Text.Trim()
    }
    return ''
}

function Get-WorktreeRows {
    param([string]$Repo)
    $rows = New-Object System.Collections.Generic.List[object]
    $listed = Invoke-Git $Repo @('worktree', 'list', '--porcelain')
    if ($listed.Code -ne 0) { return ,$rows }
    $text = $listed.Text -replace "`r", ''
    foreach ($block in @($text -split "`n`n")) {
        if ([string]::IsNullOrWhiteSpace($block)) { continue }
        $path = ''
        $branch = ''
        $bare = $false
        $locked = $false
        foreach ($line in @($block -split "`n")) {
            if ($line.StartsWith('worktree ')) { $path = $line.Substring(9).Trim() }
            elseif ($line -eq 'bare') { $bare = $true }
            elseif ($line -eq 'locked' -or $line.StartsWith('locked ')) { $locked = $true }
            elseif ($line.StartsWith('branch ')) {
                $ref = $line.Substring(7).Trim()
                if ($ref.StartsWith('refs/heads/')) { $branch = $ref.Substring(11) }
            }
        }
        if ($bare -or [string]::IsNullOrWhiteSpace($path)) { continue }
        $rows.Add([pscustomobject]@{
            Path   = (Normalize-PathText $path)
            Branch = $branch
            Locked = $locked
        })
    }
    return ,$rows
}

function Get-BranchNames {
    param([string]$Repo)
    $names = New-Object System.Collections.Generic.List[string]
    $listed = Invoke-Git $Repo @('for-each-ref', '--format=%(refname:short)', 'refs/heads')
    if ($listed.Code -ne 0) { return ,$names }
    foreach ($line in @(($listed.Text -replace "`r", '') -split "`n")) {
        $trim = $line.Trim()
        if ($trim) { $names.Add($trim) }
    }
    return ,$names
}

function Test-MergedBranch {
    param(
        [string]$Repo,
        [string]$Branch,
        [string]$DefaultBranch
    )
    return (Get-BranchMergeState -Repo $Repo -Branch $Branch -DefaultBranch $DefaultBranch).Merged
}

function Read-ProcessSnapshot {
    param([string]$SnapshotPath)
    $rows = New-Object System.Collections.Generic.List[object]
    if ([string]::IsNullOrWhiteSpace($SnapshotPath)) { return ,$rows }
    if (-not (Test-Path -LiteralPath $SnapshotPath -PathType Leaf)) {
        throw "process snapshot does not exist"
    }
    $data = [System.IO.File]::ReadAllText($SnapshotPath) | ConvertFrom-Json
    $procs = @()
    if ($null -ne $data.processes) { $procs = @($data.processes) }
    foreach ($proc in $procs) {
        if ($null -eq $proc) { continue }
        $paths = New-Object System.Collections.Generic.List[string]
        if ($null -ne $proc.paths) {
            foreach ($path in @($proc.paths)) {
                if ($path) { $paths.Add([string]$path) }
            }
        }
        $processId = $proc.PSObject.Properties['pid'].Value
        $rows.Add([pscustomobject]@{
            ProcessId = [int]$processId
            Paths     = $paths
            Haystack  = ''
        })
    }
    return ,$rows
}

function Get-OsProcessRecords {
    $rows = New-Object System.Collections.Generic.List[object]
    if ($env:OS -ne 'Windows_NT') { return ,$rows }
    $cim = @(Get-CimInstance -ClassName Win32_Process -ErrorAction SilentlyContinue)
    foreach ($proc in $cim) {
        if ($null -eq $proc -or $null -eq $proc.ProcessId) { continue }
        $paths = New-Object System.Collections.Generic.List[string]
        if ($proc.ExecutablePath) { $paths.Add([string]$proc.ExecutablePath) }
        $rows.Add([pscustomobject]@{
            ProcessId = [int]$proc.ProcessId
            Paths     = $paths
            Haystack  = [string]$proc.CommandLine
        })
    }
    return ,$rows
}

function Find-LivePid {
    param(
        [string]$Worktree,
        $Processes
    )
    $target = Normalize-PathText $Worktree
    if (-not $target) { return $null }
    $prefix = $target + [System.IO.Path]::DirectorySeparatorChar
    foreach ($proc in $Processes) {
        if ($null -eq $proc) { continue }
        foreach ($candidate in $proc.Paths) {
            $path = Normalize-PathText ([string]$candidate)
            if (-not $path) { continue }
            if ($path.Equals($target, [System.StringComparison]::OrdinalIgnoreCase)) { return [int]$proc.ProcessId }
            if ($path.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)) { return [int]$proc.ProcessId }
        }
        $haystack = [string]$proc.Haystack
        if ([string]::IsNullOrWhiteSpace($haystack)) { continue }
        $index = $haystack.IndexOf($target, [System.StringComparison]::OrdinalIgnoreCase)
        if ($index -lt 0) { continue }
        $after = $index + $target.Length
        if ($after -ge $haystack.Length) { return [int]$proc.ProcessId }
        $next = $haystack[$after]
        if ($next -eq '\' -or $next -eq '/' -or $next -eq '"' -or $next -eq "'" -or $next -eq ' ') {
            return [int]$proc.ProcessId
        }
    }
    return $null
}

function New-AuditEntry {
    param(
        [string]$Kind,
        [string]$RepoName,
        [AllowNull()][string]$Path,
        [string]$Name,
        [string]$Branch,
        [string]$Action,
        [string]$Reason,
        $ProcessId,
        [string]$RepoPath
    )
    return [pscustomobject]@{
        Kind      = $Kind
        Repo      = $RepoName
        Path      = $Path
        Name      = $Name
        Branch    = $Branch
        Action    = $Action
        Reason    = $Reason
        ProcessId = $ProcessId
        RepoPath  = $RepoPath
    }
}

function Invoke-FixtureOrRepoRootPrune {
    Set-StrictMode -Version Latest
    $ErrorActionPreference = "Stop"

    function Test-ProtectedPruneName {
        param(
            [string]$Name,
            [string]$PathValue,
            [string]$DefaultBranch
        )
        if ($Name -eq $DefaultBranch -or $Name -eq "main" -or $Name -eq "master" -or $Name -eq "gh-pages") {
            return $true
        }
        if ($Name.StartsWith("release/") -or $Name.StartsWith("releases/")) {
            return $true
        }
        $blob = "$Name $PathValue"
        if ($blob.Contains("pr-10507") -or $blob.Contains("pr-10633")) {
            return $true
        }
        return $false
    }

    function Get-LocalPruneDecision {
        param($Item)
        $name = [string]$Item.name
        $repo = [string]$Item.repo
        $pathValue = ""
        if ($Item.PSObject.Properties.Name -contains "path" -and $null -ne $Item.path) {
            $pathValue = [string]$Item.path
        }
        $dirty = $false
        if ($Item.PSObject.Properties.Name -contains "dirty") { $dirty = [bool]$Item.dirty }
        $pidAlive = $false
        if ($Item.PSObject.Properties.Name -contains "pid_alive") { $pidAlive = [bool]$Item.pid_alive }
        $merged = $false
        if ($Item.PSObject.Properties.Name -contains "merged") { $merged = [bool]$Item.merged }
        $age = 0
        if ($Item.PSObject.Properties.Name -contains "age_days") { $age = [int]$Item.age_days }
        $unreadable = $false
        if ($Item.PSObject.Properties.Name -contains "unreadable") { $unreadable = [bool]$Item.unreadable }
        $ignored = $false
        if ($Item.PSObject.Properties.Name -contains "ignored") { $ignored = [bool]$Item.ignored }
        $unpushed = $false
        if ($Item.PSObject.Properties.Name -contains "unpushed") { $unpushed = [bool]$Item.unpushed }
        $kind = "branch"
        if ($Item.PSObject.Properties.Name -contains "kind") { $kind = [string]$Item.kind }
        $reason = "young"
        $action = "keep"
        if ($repo -eq "Brick") { # pragma: allowlist private-topology
            $reason = "excluded"
        }
        elseif (Test-ProtectedPruneName -Name $name -PathValue $pathValue -DefaultBranch "main") {
            $reason = "protected"
        }
        elseif ($unreadable) {
            $reason = "git_error"
        }
        elseif ($dirty) {
            $reason = "dirty"
        }
        elseif ($ignored) {
            $reason = "ignored_files"
        }
        elseif ($pidAlive) {
            $reason = "active_pid"
        }
        elseif ($unpushed) {
            # Issue 4999: a [gone] upstream with commits that never landed
            # must not be deleted, even by the stale branch rule below.
            $reason = "unpushed_commits"
        }
        elseif ($merged) {
            $action = "delete"
            $reason = "merged"
        }
        elseif ($age -gt 14) {
            $action = "delete"
            $reason = "stale_unreferenced"
        }
        return [ordered]@{
            repo   = $repo
            name   = $name
            path   = $pathValue
            kind   = $kind
            action = $action
            reason = $reason
        }
    }

    function Test-PathHeldByProcess {
        param([string]$PathValue, [object[]]$Processes = @())
        if ([string]::IsNullOrWhiteSpace($PathValue)) { return $false }
        foreach ($proc in $Processes) {
            $command = [string]$proc.CommandLine
            if ($command -and $command.Contains($PathValue)) { return $true }
        }
        return $false
    }

    function Get-GitOutput {
        param([string]$RepoPath, [string[]]$GitArgs)
        return Invoke-Git -Repo $RepoPath -GitArgs $GitArgs
    }

    function Get-LivePruneItems {
        param([string]$Root, [object[]]$Processes = @())
        $repo = Split-Path -Leaf $Root
        if ($repo -eq "Brick") { # pragma: allowlist private-topology
            return @([pscustomobject]@{ repo = "Brick"; name = "."; kind = "repo"; dirty = $false; pid_alive = $false; merged = $false; age_days = 0; unreadable = $false }) # pragma: allowlist private-topology
        }
        $items = @()
        $checkedOut = @{}
        $defaultBranch = Get-DefaultBranch $Root
        if ([string]::IsNullOrWhiteSpace($defaultBranch)) { $defaultBranch = "main" }
        $porcelain = (Get-GitOutput -RepoPath $Root -GitArgs @("worktree", "list", "--porcelain")).Text
        $current = @{}
        foreach ($line in ($porcelain -split "`n")) {
            $trimmed = $line.Trim()
            if ($trimmed.StartsWith("worktree ")) {
                if ($current.Contains("path")) { $items += [pscustomobject]$current }
                $current = @{ repo = $repo; kind = "worktree"; path = $trimmed.Substring(9).Trim(); dirty = $false; ignored = $false; pid_alive = $false; merged = $false; age_days = 0; name = ""; unreadable = $false }
            }
            elseif ($trimmed.StartsWith("branch refs/heads/")) {
                $current["name"] = $trimmed.Substring(18).Trim()
            }
        }
        if ($current.Contains("path")) { $items += [pscustomobject]$current }
        $built = @()
        foreach ($item in $items) {
            if ([string]::IsNullOrWhiteSpace([string]$item.name)) { continue }
            $checkedOut[[string]$item.name] = $true
            # A worktree that cannot answer for itself stays on disk: an empty
            # git status from a failed probe must never read as "clean".
            $status = Get-GitOutput -RepoPath ([string]$item.path) -GitArgs @("status", "--porcelain", "--ignored")
            if ($status.Code -ne 0) {
                $item.unreadable = $true
            } else {
                foreach ($statusLine in @(($status.Text -replace "`r", '') -split "`n")) {
                    if ([string]::IsNullOrWhiteSpace($statusLine)) { continue }
                    if ($statusLine.StartsWith("!! ")) {
                        $ignoredPath = $statusLine.Substring(3).Trim()
                        if ($ignoredPath -and -not (Test-RegenerableIgnoredPath $ignoredPath)) { $item.ignored = $true }
                    }
                    else {
                        $item.dirty = $true
                    }
                }
            }
            $item.pid_alive = Test-PathHeldByProcess -PathValue ([string]$item.path) -Processes $Processes
            $stamp = (Get-GitOutput -RepoPath $Root -GitArgs @("log", "-1", "--format=%cI", [string]$item.name)).Text
            if ($stamp) {
                $item.age_days = [int]([datetime]::UtcNow - [datetime]::Parse($stamp).ToUniversalTime()).TotalDays
            }
            $ancestor = Get-GitOutput -RepoPath $Root -GitArgs @("merge-base", "--is-ancestor", [string]$item.name, $defaultBranch)
            $item.merged = ($ancestor.Code -eq 0)
            $built += $item
        }
        $refs = (Get-GitOutput -RepoPath $Root -GitArgs @("for-each-ref", "--format=%(refname:short)", "refs/heads")).Text
        foreach ($name in ($refs -split "`n")) {
            $branch = $name.Trim()
            if ([string]::IsNullOrWhiteSpace($branch) -or $checkedOut.ContainsKey($branch)) { continue }
            $stamp = (Get-GitOutput -RepoPath $Root -GitArgs @("log", "-1", "--format=%cI", $branch)).Text
            $age = 0
            if ($stamp) { $age = [int]([datetime]::UtcNow - [datetime]::Parse($stamp).ToUniversalTime()).TotalDays }
            $state = Get-BranchMergeState -Repo $Root -Branch $branch -DefaultBranch $defaultBranch
            $built += [pscustomobject]@{
                repo       = $repo
                name       = $branch
                kind       = "branch"
                dirty      = $false
                pid_alive  = $false
                merged     = $state.Merged
                unpushed   = ($state.Gone -and $state.Unique)
                age_days   = $age
                unreadable = $false
            }
        }
        return $built
    }

    function Invoke-LocalPruneRemoval {
        param($Decision, [string]$Root)
        if ($Decision.kind -eq "worktree") {
            if ([string]::IsNullOrWhiteSpace([string]$Decision.path)) { return "worktree path missing for $($Decision.name)" }
            $removed = Invoke-Git -Repo $Root -GitArgs @("worktree", "remove", "--force", "--", [string]$Decision.path)
            if ($removed.Code -ne 0) { return "worktree remove failed for $($Decision.name)" }
            return $null
        }
        $deleted = Invoke-Git -Repo $Root -GitArgs @("branch", "-D", "--", [string]$Decision.name)
        if ($deleted.Code -ne 0) { return "branch delete failed for $($Decision.name)" }
        return $null
    }

    $items = @()
    if ($FixturePath) {
        $parsed = Get-Content -Raw -Path $FixturePath | ConvertFrom-Json
        $items = @($parsed)
    }
    else {
        # One process scan per sweep: enumerating Win32_Process per root or per
        # worktree made the prune cost O(worktrees).
        $allProcs = @()
        try { $allProcs = @(Get-CimInstance -ClassName Win32_Process -ErrorAction Stop) } catch {}
        foreach ($root in @($RepoRoot)) {
            if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root)) { continue }
            $items += @(Get-LivePruneItems -Root $root -Processes $allProcs)
        }
    }

    $decisions = @()
    $removed = @()
    foreach ($item in $items) {
        $decision = Get-LocalPruneDecision -Item $item
        $decisions += $decision
        if ($Apply -and $decision.action -eq "delete") {
            if (-not $FixturePath) {
                $root = @($RepoRoot) | Where-Object { (Split-Path -Leaf $_) -eq $decision.repo } | Select-Object -First 1
                if ($root) {
                    # Report the failure and carry on: one stuck worktree must not
                    # end the sweep or lose the audit for the repos behind it.
                    $failure = Invoke-LocalPruneRemoval -Decision $decision -Root $root
                    if ($failure) {
                        [Console]::Error.WriteLine("prune: $($decision.repo)/$($decision.name): $failure")
                        $decision["action"] = "keep"
                        $decision["reason"] = "git_error"
                        continue
                    }
                }
            }
            $decision["action"] = "pruned"
            $removed += [ordered]@{ repo = $decision.repo; name = $decision.name; kind = $decision.kind }
        }
    }

    $report = [ordered]@{
        dry_run   = (-not [bool]$Apply)
        removed   = @($removed)
        decisions = @($decisions)
    }
    function ConvertTo-FixedJson {
        param($Value)
        $count = @($Value).Count
        if ($count -eq 0) { return "[]" }
        $json = @($Value) | ConvertTo-Json -Depth 6 -Compress
        if ($count -eq 1) { return "[$json]" }
        return $json
    }
    $dry = "true"
    if ($Apply) { $dry = "false" }
    $json = '{"dry_run": ' + $dry + ', "removed": ' + (ConvertTo-FixedJson -Value $removed) + ', "decisions": ' + (ConvertTo-FixedJson -Value $decisions) + '}'
    [System.IO.File]::WriteAllText($AuditPath, $json)
    if (-not $FixturePath -and -not $RepoRoot) {
        Write-Output "skipped_no_roots"
    }
    Write-Output ("dry_run={0} removed={1}" -f $report.dry_run, @($removed).Count)
}

$recordedRoots = @()
if ($null -ne $RepoRoot) {
    foreach ($candidate in @($RepoRoot)) {
        if (-not [string]::IsNullOrWhiteSpace([string]$candidate)) {
            $recordedRoots += [string]$candidate
        }
    }
}
if (-not [string]::IsNullOrWhiteSpace($FixturePath) -or ($recordedRoots.Count -gt 0 -and [string]::IsNullOrWhiteSpace($Root))) {
    if ([string]::IsNullOrWhiteSpace($AuditPath)) {
        $AuditPath = 'prune-local-audit.json'
    }
    Invoke-FixtureOrRepoRootPrune
    exit 0
}

if ([string]::IsNullOrWhiteSpace($Root) -or -not (Test-Path -LiteralPath $Root -PathType Container)) {
    [Console]::Error.WriteLine('prune: Root must be an existing directory')
    exit 2
}
$fullRoot = Normalize-PathText $Root
if (Test-UnsafeRoot $fullRoot) {
    [Console]::Error.WriteLine('prune: Root is refused')
    exit 2
}
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    [Console]::Error.WriteLine('prune: git is not available')
    exit 2
}

try {
    if ([string]::IsNullOrWhiteSpace($ProcessSnapshot)) {
        $processes = Get-OsProcessRecords
    } else {
        $processes = Read-ProcessSnapshot $ProcessSnapshot
    }
} catch {
    [Console]::Error.WriteLine('prune: process snapshot is unreadable')
    exit 2
}

$entries = New-Object System.Collections.Generic.List[object]
foreach ($repo in (Get-PrimaryRepos $fullRoot)) {
    $repoName = Split-Path -Leaf $repo
    $defaultBranch = Get-DefaultBranch $repo
    $worktrees = Get-WorktreeRows $repo
    $branchNames = Get-BranchNames $repo
    if (Test-BrickRepo $repo) {
        foreach ($row in $worktrees) {
            $entries.Add((New-AuditEntry 'worktree' $repoName $row.Path (Split-Path -Leaf $row.Path) $row.Branch 'skip' 'brick' $null $repo)) # pragma: allowlist private-topology
        }
        foreach ($name in $branchNames) {
            $entries.Add((New-AuditEntry 'branch' $repoName $null $name $name 'skip' 'brick' $null $repo)) # pragma: allowlist private-topology
        }
        continue
    }

    $classified = New-Object System.Collections.Generic.List[object]
    foreach ($row in $worktrees) {
        $leaf = Split-Path -Leaf $row.Path
        $processId = $null
        $action = 'pending'
        $reason = 'eligible'
        if (Test-ProtectedToken $row.Path $row.Branch) {
            $action = 'skip'
            $reason = 'protected'
        } elseif (Test-ProtectedBranchName $row.Branch $defaultBranch) {
            $action = 'skip'
            $reason = 'protected_branch'
        } elseif ($row.Locked) {
            $action = 'skip'
            $reason = 'locked'
        } elseif (Test-PrimaryCheckout $row.Path) {
            $action = 'skip'
            $reason = 'primary'
        } else {
            # Issue 4999: ignored files are invisible to plain --porcelain but
            # would be destroyed by --force, so they share this guard.
            $dataReason = Get-WorktreeLocalDataReason $row.Path
            if ($dataReason) {
                $action = 'skip'
                $reason = $dataReason
            } else {
                $processId = Find-LivePid $row.Path $processes
                if ($null -ne $processId) {
                    $action = 'skip'
                    $reason = 'live_pid'
                }
            }
        }
        $classified.Add((New-AuditEntry 'worktree' $repoName $row.Path $leaf $row.Branch $action $reason $processId $repo))
    }

    $held = @{}
    foreach ($entry in $classified) {
        if ($entry.Action -eq 'skip' -and $entry.Branch) { $held[$entry.Branch] = $true }
    }

    $branchEntries = New-Object System.Collections.Generic.List[object]
    foreach ($name in $branchNames) {
        $action = 'pending'
        $reason = 'eligible'
        if (Test-ProtectedToken $null $name) {
            $action = 'skip'
            $reason = 'protected'
        } elseif (Test-ProtectedBranchName $name $defaultBranch) {
            $action = 'skip'
            $reason = 'protected_branch'
        } elseif ($held.ContainsKey($name)) {
            $action = 'skip'
            $reason = 'checked_out'
        } elseif (-not (Test-MergedBranch $repo $name $defaultBranch)) {
            $action = 'skip'
            $reason = 'unmerged'
        }
        $branchEntries.Add((New-AuditEntry 'branch' $repoName $null $name $name $action $reason $null $repo))
    }

    if (-not $Apply) {
        foreach ($entry in $classified) {
            if ($entry.Action -eq 'pending') {
                $entry.Action = 'would_prune'
                $entry.Reason = 'eligible'
            }
        }
        foreach ($entry in $branchEntries) {
            if ($entry.Action -eq 'pending') {
                $entry.Action = 'would_prune'
                $entry.Reason = 'eligible'
            }
        }
    } else {
        foreach ($entry in $classified) {
            if ($entry.Action -ne 'pending') { continue }
            $removed = Invoke-Git $entry.RepoPath @('worktree', 'remove', '--force', '--', $entry.Path)
            if ($removed.Code -eq 0) {
                $entry.Action = 'pruned'
                $entry.Reason = 'eligible'
            } else {
                $entry.Action = 'skip'
                $entry.Reason = 'error'
                if ($entry.Branch) { $held[$entry.Branch] = $true }
            }
        }
        foreach ($entry in $branchEntries) {
            if ($entry.Action -ne 'pending') { continue }
            if ($held.ContainsKey($entry.Name)) {
                $entry.Action = 'skip'
                $entry.Reason = 'checked_out'
                continue
            }
            $deleted = Invoke-Git $entry.RepoPath @('branch', '-D', '--', $entry.Name)
            if ($deleted.Code -eq 0) {
                $entry.Action = 'pruned'
                $entry.Reason = 'eligible'
            } else {
                $entry.Action = 'skip'
                $entry.Reason = 'error'
            }
        }
    }

    foreach ($entry in $classified) { $entries.Add($entry) }
    foreach ($entry in $branchEntries) { $entries.Add($entry) }
}

$json = Write-AuditJson -DryRun (-not $Apply) -RootPath $fullRoot -Entries $entries
if (-not [string]::IsNullOrWhiteSpace($AuditPath)) {
    $utf8 = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($AuditPath, $json, $utf8)
}
[Console]::Out.WriteLine($json)
exit 0
