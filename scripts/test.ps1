<#
.SYNOPSIS
    Runs only the tests of the area that a change touches (docs/STARTUP.md, section 13; D-071).

.DESCRIPTION
    Windows wrapper around the cross-platform runner scripts/test.py (D-046, D-071): it passes the
    same options to it and returns its exit code. All behaviour is in scripts/test.py (its
    docstring and `python scripts/test.py --help`): the areas of scripts/test_areas.py,
    `manage.py test` with leg_platform.test_settings, --noinput and deprecation warnings as
    errors; the full suite only with -Full or for a core or unmapped file; one test run at a time
    (two OS file locks and the process check, D-046, D-072).

    The wrapper starts scripts/test.py with the interpreter named by the environment variable
    LEG_TEST_PYTHON if it is set, otherwise with .venv\Scripts\python.exe (docs/STARTUP.md,
    section 13).

    Exit codes (from scripts/test.py): 0 all tests and checks passed; 1 a test or a check failed;
    2 wrong usage or missing virtual environment; 3 another test run is active. Nothing runs in
    the cases 2 and 3.

.PARAMETER Area
    One or more area names (comma separated). See -List.
.PARAMETER Changed
    Map the changed files (git status: working tree, staged, untracked).
.PARAMETER Since
    A revision (for example HEAD~3): additionally map the files changed since it.
.PARAMETER List
    Print the areas and exit.
.PARAMETER Full
    Run the whole suite (always with a fresh test database).
.PARAMETER KeepDb
    Local opt-in: pass --keepdb (reuse test_<DB_NAME> between runs). Ignored, with a warning, when
    the plan needs a fresh database (migration areas and the full suite).
.PARAMETER Parallel
    Pass --parallel N. Does not work with this project (docs/STARTUP.md, section 13).
.PARAMETER Durations
    Pass --durations N (the N slowest tests).
.PARAMETER Timing
    Pass --timing (database set-up and total time).
.PARAMETER DryRun
    Print the plan and the commands, run nothing.

.EXAMPLE
    .\scripts\test.ps1 -List
.EXAMPLE
    .\scripts\test.ps1 -Changed
.EXAMPLE
    .\scripts\test.ps1 -Area registration,mail -Timing
.EXAMPLE
    .\scripts\test.ps1 -Full -Durations 50
#>
[CmdletBinding()]
param(
    [string[]]$Area,
    [switch]$Changed,
    [string]$Since,
    [switch]$List,
    [switch]$Full,
    [switch]$KeepDb,
    [int]$Parallel = 0,
    [int]$Durations = 0,
    [switch]$Timing,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot

# The same choice as scripts/test.py, which checks it again and uses it for the tests: a relative
# LEG_TEST_PYTHON is made absolute against the current folder, a bare name is never looked up on PATH.
if ($env:LEG_TEST_PYTHON) {
    $Python = $env:LEG_TEST_PYTHON.Trim()
    if (-not [System.IO.Path]::IsPathRooted($Python)) {
        $Python = Join-Path (Get-Location -PSProvider FileSystem).ProviderPath $Python
    }
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        [Console]::Error.WriteLine("LEG_TEST_PYTHON does not name an interpreter: $($env:LEG_TEST_PYTHON) (docs/STARTUP.md, section 13).")
        exit 2
    }
}
else {
    $Python = Join-Path $Root '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $Python)) {
        [Console]::Error.WriteLine('The virtual environment is missing: .venv\Scripts\python.exe (docs/STARTUP.md, section 3).')
        exit 2
    }
}

# Values are bound with "=" so that a value starting with "-" is never read as an option.
$arguments = @()
$areaNames = @($Area | Where-Object { $_ })
if ($areaNames.Count) { $arguments += '--area=' + ($areaNames -join ',') }
if ($Changed) { $arguments += '--changed' }
if ($Since) { $arguments += '--since=' + $Since }
if ($List) { $arguments += '--list' }
if ($Full) { $arguments += '--full' }
if ($KeepDb) { $arguments += '--keep-db' }
if ($Parallel -gt 0) { $arguments += '--parallel=' + $Parallel }
if ($Durations -gt 0) { $arguments += '--durations=' + $Durations }
if ($Timing) { $arguments += '--timing' }
if ($DryRun) { $arguments += '--dry-run' }

& $Python (Join-Path $PSScriptRoot 'test.py') @arguments
exit $LASTEXITCODE
