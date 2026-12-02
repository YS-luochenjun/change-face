$ErrorActionPreference = 'Stop'
if ([Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() -ne 'X64') {
    throw 'FaceFlow setup supports Windows x64.'
}

$manifest = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'config/runtime.json') -Raw | ConvertFrom-Json
$runtime = Join-Path $PSScriptRoot '.runtime'
$downloads = Join-Path $runtime 'downloads'
$null = New-Item -ItemType Directory -Path $downloads -Force

function Save-VerifiedDownload($Uri, $Destination, $Sha256) {
    if ((Test-Path -LiteralPath $Destination -PathType Leaf) -and
        (Get-FileHash -LiteralPath $Destination).Hash -eq $Sha256) {
        return
    }
    $partial = "$Destination.partial"
    & curl.exe --fail --silent --show-error --location --retry 2 --connect-timeout 20 --max-time 1200 -o $partial $Uri
    if ($LASTEXITCODE -ne 0 -or (Get-FileHash -LiteralPath $partial).Hash -ne $Sha256) {
        throw "Download failed or SHA-256 did not match: $Uri"
    }
    Move-Item -LiteralPath $partial -Destination $Destination -Force
}

foreach ($property in $manifest.archives.PSObject.Properties) {
    $archive = $property.Value
    $location = Join-Path $runtime $archive.directory
    $markers = @($archive.marker)
    if ($property.Name -eq 'ffmpeg') { $markers += 'bin/ffprobe.exe' }
    if ($property.Name -eq 'facefusion') { $markers += 'facefusion/metadata.py' }
    $missing = $markers | Where-Object { -not (Test-Path -LiteralPath (Join-Path $location $_) -PathType Leaf) }
    if ($missing) {
        $zip = Join-Path $downloads "$($property.Name).zip"
        Save-VerifiedDownload $archive.url $zip $archive.sha256
        $destination = if ($property.Name -eq 'uv') { $location } else { $runtime }
        Expand-Archive -LiteralPath $zip -DestinationPath $destination -Force
    }
    foreach ($marker in $markers) {
        if (-not (Test-Path -LiteralPath (Join-Path $location $marker) -PathType Leaf)) {
            throw "Runtime component missing after extraction: $($property.Name)/$marker"
        }
    }
}

$env:UV_PYTHON_INSTALL_DIR = Join-Path $runtime 'python'
$env:UV_CACHE_DIR = Join-Path $runtime 'cache'
$env:UV_NO_CONFIG = 'true'
$env:UV_LINK_MODE = 'copy'
$uv = Join-Path $runtime 'uv/uv.exe'
$pythonVersion = $manifest.python_version
& $uv python install $pythonVersion --no-bin
if ($LASTEXITCODE -ne 0) { throw 'Local Python installation failed.' }
$python = Join-Path $env:UV_PYTHON_INSTALL_DIR "cpython-$pythonVersion-windows-x86_64-none/python.exe"
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Local Python executable not found.' }
$engine = Join-Path $runtime $manifest.archives.facefusion.directory
$packages = Join-Path $runtime 'packages'
$requirements = Join-Path $PSScriptRoot 'config/requirements-windows-cpu.lock'
& $uv pip install --python $python --target $packages --default-index 'https://pypi.org/simple' -r $requirements
if ($LASTEXITCODE -ne 0) { throw 'FaceFusion dependency installation failed.' }

$models = Join-Path $engine '.assets/models'
$null = New-Item -ItemType Directory -Path $models -Force
foreach ($model in $manifest.models) {
    $tag, $name, $upstreamHash, $sha256 = $model
    $uri = "https://github.com/facefusion/facefusion-assets/releases/download/$tag/$name.onnx"
    Save-VerifiedDownload $uri (Join-Path $models "$name.onnx") $sha256
    [IO.File]::WriteAllText((Join-Path $models "$name.hash"), $upstreamHash)
}

& $python -X utf8 -I -B (Join-Path $PSScriptRoot 'faceflow.py') doctor
exit $LASTEXITCODE
