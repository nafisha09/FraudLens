param(
    [ValidateSet(10000, 100000, 1000000)]
    [int]$Size = 10000,
    [switch]$ConfirmDelete
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
if (-not $ConfirmDelete) {
    throw 'Reload deletes project database records. Supply -ConfirmDelete only after authorization.'
}

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Project virtual environment Python was not found.'
}

Push-Location -LiteralPath $projectRoot
try {
    & $python -B 'src/reset_databases.py' --size $Size --confirm-delete
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    foreach ($stage in @('import_postgresql.py', 'import_neo4j.py', 'verify_database_equivalence.py')) {
        & $python -B (Join-Path 'src' $stage) --size $Size
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    exit 0
}
finally {
    Pop-Location
}
