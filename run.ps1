param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $FaceFlowArgs
)

$ErrorActionPreference = 'Stop'
$manifest = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'config/runtime.json') | ConvertFrom-Json
$interpreter = Join-Path $PSScriptRoot ".runtime/python/cpython-$($manifest.python_version)-windows-x86_64-none/python.exe"
if (-not (Test-Path -LiteralPath $interpreter -PathType Leaf)) {
    throw 'Local Python is missing. Run .\setup.ps1 first.'
}

& $interpreter -X utf8 -I -B (Join-Path $PSScriptRoot 'faceflow.py') @FaceFlowArgs
exit $LASTEXITCODE
