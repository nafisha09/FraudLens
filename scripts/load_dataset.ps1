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
    & $python -B 'src/import_postgresql.py' --size $Size
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    $neo4jArguments = @('--size', $Size)
    if ($Size -eq 1000000) {
        $neo4jArguments += @('--batch-size', 1000, '--transaction-size', 2000)
    }
    & $python -B 'src/import_neo4j.py' @neo4jArguments
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    & $python -B 'src/verify_database_equivalence.py' --size $Size
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
