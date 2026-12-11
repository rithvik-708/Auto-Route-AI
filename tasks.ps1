<#
.SYNOPSIS
  Windows PowerShell equivalent of the Makefile.
.EXAMPLE
  .\tasks.ps1 install
  .\tasks.ps1 docker-up
  .\tasks.ps1 test
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("install", "dev", "test", "lint", "format", "docker-up", "docker-down", "nim-test", "benchmark", "demo")]
    [string]$Target = "test"
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$Gateway = Join-Path $Root "gateway"
$Python = Join-Path $Gateway ".venv\Scripts\python.exe"

function Assert-Venv {
    if (-not (Test-Path $Python)) { throw "Virtualenv missing. Run: .\tasks.ps1 install" }
}

function Invoke-Checked([scriptblock]$Block) {
    & $Block
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

switch ($Target) {
    "install" {
        Invoke-Checked { python -m venv (Join-Path $Gateway ".venv") }
        Invoke-Checked { & $Python -m pip install --upgrade pip }
        Invoke-Checked { & $Python -m pip install -r (Join-Path $Gateway "requirements-dev.txt") }
    }
    "dev" {
        Assert-Venv
        Push-Location $Gateway
        try { & $Python -m uvicorn app.main:app_factory --factory --reload --host 127.0.0.1 --port 8000 --no-access-log }
        finally { Pop-Location }
    }
    "test" {
        Assert-Venv
        $env:REQUIRE_SERVICES = "1"
        Push-Location $Gateway
        try { & $Python -m pytest -q; $code = $LASTEXITCODE }
        finally { Pop-Location; Remove-Item Env:\REQUIRE_SERVICES -ErrorAction SilentlyContinue }
        exit $code
    }
    "lint" {
        Assert-Venv
        Push-Location $Gateway
        try {
            & $Python -m ruff check app tests ..\scripts ..\benchmarks; $a = $LASTEXITCODE
            & $Python -m ruff format --check app tests ..\scripts ..\benchmarks; $b = $LASTEXITCODE
        }
        finally { Pop-Location }
        exit [Math]::Max($a, $b)
    }
    "format" {
        Assert-Venv
        Push-Location $Gateway
        try { & $Python -m ruff check --fix app tests ..\scripts ..\benchmarks; & $Python -m ruff format app tests ..\scripts ..\benchmarks }
        finally { Pop-Location }
    }
    "docker-up" {
        Push-Location $Root
        try { Invoke-Checked { docker compose up -d redis postgres }; docker compose ps }
        finally { Pop-Location }
    }
    "docker-down" {
        Push-Location $Root
        try { docker compose down } finally { Pop-Location }
    }
    "nim-test" { Assert-Venv; & $Python (Join-Path $Root "scripts\test_nim.py"); exit $LASTEXITCODE }
    "benchmark" { Assert-Venv; & $Python (Join-Path $Root "scripts\benchmark.py"); exit $LASTEXITCODE }
    "demo" { Assert-Venv; & $Python (Join-Path $Root "scripts\demo_traffic.py"); exit $LASTEXITCODE }
}
