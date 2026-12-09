param(
    [string]$Python = 'python'
)

$ErrorActionPreference = 'Stop'
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    throw 'This build must run on 64-bit Windows.'
}

$project = Join-Path $PSScriptRoot 'btbu_reservation_client'
$build = Join-Path $PSScriptRoot '.windows-build'
$dist = Join-Path $PSScriptRoot 'dist'
$venv = Join-Path $build 'venv'
$buildPython = Join-Path $venv 'Scripts\python.exe'

if (-not (Test-Path -LiteralPath $buildPython)) {
    & $Python -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the build environment.' }
}
& $buildPython -c "import sysconfig, tkinter; assert sysconfig.get_platform() == 'win-amd64'"
if ($LASTEXITCODE -ne 0) { throw 'Install a Windows x64 Python that includes Tkinter.' }

& $buildPython -m pip install --disable-pip-version-check --only-binary=:all: -r (Join-Path $project 'requirements.txt') 'PyInstaller==6.22.3'
if ($LASTEXITCODE -ne 0) { throw 'Could not install the build dependencies.' }

Push-Location -LiteralPath $project
try {
    $version = & $buildPython -c 'from btbu_reserve import __version__; print(__version__)'
    if ($LASTEXITCODE -ne 0 -or $version -notmatch '^\d+\.\d+\.\d+$') { throw 'Could not determine the app version.' }
    $name = "BTBU-Reservation-Client-v$version-windows-x64"
    & $buildPython -m PyInstaller --clean --noconfirm --onefile --windowed --noupx `
        --name $name --distpath $dist --workpath (Join-Path $build 'work') --specpath $build gui.py
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed.' }
    Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $dist "$name.exe")
} finally {
    Pop-Location
}
