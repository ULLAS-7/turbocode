# turbocode - common tasks on Windows (PowerShell). Usage: .\make.ps1 install|test|selftest|experiments|report|clean
param([Parameter(Position = 0)][string]$Task = "test")
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$Py = ".venv\Scripts\python.exe"

function Install-Turbocode {
    if (-not (Test-Path $Py)) { python -m venv .venv }
    & $Py -m pip install -q --upgrade pip
    & $Py -m pip install -q -e ".[test]"
}

switch ($Task) {
    "install"     { Install-Turbocode }
    "test"        { Install-Turbocode; & $Py -m pytest -q tests }
    "selftest"    { Install-Turbocode; & $Py scripts\selftest.py }
    "experiments" { Install-Turbocode; & $Py scripts\experiments.py }
    "report"      { Install-Turbocode; & $Py scripts\make_report.py }
    "clean"       { Remove-Item -Recurse -Force .venv, *.egg-info, .pytest_cache, bench-out -ErrorAction SilentlyContinue }
    default       { Write-Error "unknown task $Task (install|test|selftest|experiments|report|clean)" }
}
