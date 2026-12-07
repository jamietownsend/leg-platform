<#
.SYNOPSIS
    Starts the disposable D-106 browser fixture. The fixture holds the test-run lock of
    scripts/test.py for its whole run (D-046) and refuses to start while a test run is active
    (exit code 3).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$StateDirectory,
    [int]$Port = 8010,
    [ValidateSet('first-login', 'ready')][string]$AdministratorState = 'first-login'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location -LiteralPath $root
& "$root\.venv\Scripts\python.exe" "$PSScriptRoot\d106_browser_fixture.py" --state-directory $StateDirectory --port $Port --administrator-state $AdministratorState
exit $LASTEXITCODE
