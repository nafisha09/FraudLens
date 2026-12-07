param(
    [ValidateSet(10000, 100000, 1000000)]
    [int]$Size = 10000,
    [ValidateRange(0, 2147483647)]
    [int]$Warmups = 2,
    [ValidateRange(1, 2147483647)]
    [int]$Repetitions = 5,
    [switch]$Reload,
    [switch]$ConfirmDelete
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
if ($Reload -ne $ConfirmDelete) {
    throw 'Supply -Reload and -ConfirmDelete together to authorize a database reset.'
}

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Project virtual environment Python was not found.'
}

Push-Location -LiteralPath $projectRoot
try {
    & $python -B 'src/prepare_benchmark_dataset.py' --size $Size
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    if ($Reload) {
        & (Join-Path $PSScriptRoot 'load_dataset.ps1') -Size $Size -ConfirmDelete
    }
    else {
        & $python -B 'src/verify_database_equivalence.py' --size $Size --check-only
    }
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & (Join-Path $PSScriptRoot 'run_all_detection.ps1') -Size $Size
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $python -B 'src/run_benchmarks.py' --size $Size --warmups $Warmups --repetitions $Repetitions
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $python -B 'src/analyze_benchmarks.py'
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $python -B 'src/collect_query_plans.py' --size $Size
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
