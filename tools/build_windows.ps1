param(
    [string]$Python = "python",
    [string]$DistDir = "",
    [string]$WorkDir = "",
    [string]$SpecDir = ""
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
if (-not $DistDir) { $DistDir = Join-Path $repo "dist" }
if (-not $WorkDir) { $WorkDir = Join-Path $repo "build\pyinstaller-work" }
if (-not $SpecDir) { $SpecDir = Join-Path $repo "build\pyinstaller-spec" }

$main = Join-Path $repo "main.py"
$package = Join-Path $repo "easyrun"
$icon = Join-Path $repo "easyrun\web\static\assets\app-icon.png"
$versionInfo = Join-Path $PSScriptRoot "version_info.txt"

# The package is added as data as well as imported normally because the local
# HTTP server resolves static files and schools.json from its real package path.
# --uac-admin writes requireAdministrator into the embedded Windows manifest so
# an elevated EXE can hand the localhost URL to the desktop browser.
& $Python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --console `
    --uac-admin `
    --name "EasyRun" `
    --icon $icon `
    --version-file $versionInfo `
    --add-data "$package;easyrun" `
    --paths $repo `
    --distpath $DistDir `
    --workpath $WorkDir `
    --specpath $SpecDir `
    $main
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

$built = Join-Path $DistDir "EasyRun.exe"
if (-not (Test-Path -LiteralPath $built)) {
    throw "Build finished without producing $built"
}
Write-Output "Built: $built"
