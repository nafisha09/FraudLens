param(
    [ValidateRange(1, 2147483647)]
    [int]$Size = 10000
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv/Scripts/python.exe'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Project virtual environment Python was not found.'
}

Push-Location -LiteralPath $projectRoot
try {
    & $python -B 'src/verify_detection_equivalence.py' --size $Size --preflight
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    $detectors = @(
        'detect_chains_postgresql.py',
        'detect_chains_neo4j.py',
        'detect_cycles_postgresql.py',
        'detect_cycles_neo4j.py',
        'detect_fanout_postgresql.py',
        'detect_fanout_neo4j.py'
    )
    foreach ($detector in $detectors) {
        & $python -B (Join-Path 'src' $detector) --size $Size --all
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    & $python -B 'src/verify_detection_equivalence.py' --size $Size
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
