<#
.SYNOPSIS
    Build standalone Windows x64 portable zip and Inno Setup installer for caj2pdf-py.
.DESCRIPTION
    1. Regenerates `packaging/caj2pdf.ico` if absent.
    2. Runs PyInstaller (`packaging/caj2pdf.spec`) via `uv run` producing dual launchers
       (`caj2pdf-py.exe` + `caj2pdf-gui.exe`) sharing a single `_internal/` runtime.
    3. Gate-checks the frozen directory to guarantee ZERO embedded document fonts
       (`.ttf`/`.otf`/`.ttc`) and ZERO document samples (`.caj`/`.kdh`/`.nh`/`.teb`/`.caa`).
    4. Creates `dist/caj2pdf-py-<version>-win64-portable.zip` (with `portable.flag` so queue
       state lives in `<folder>\data`).
    5. Runs Inno Setup 6 (`ISCC.exe`) producing `dist/caj2pdf-py-<version>-win64-setup.exe`.
    6. Writes `dist/SHA256SUMS.txt` for both release artifacts.
#>
[CmdletBinding()]
param(
    [switch]$SkipInstaller,
    [switch]$Clean
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
Set-Location $RepoRoot

# Read version directly from pyproject.toml.
$VersionMatch = Select-String -Path (Join-Path $RepoRoot 'pyproject.toml') -Pattern '^version\s*=\s*"([^"]+)"' | Select-Object -First 1
if (-not $VersionMatch) {
    throw 'Could not determine version from pyproject.toml'
}
$Version = $VersionMatch.Matches[0].Groups[1].Value
Write-Host "Building caj2pdf-py $Version (Windows x64)..."

$DistRoot = Join-Path $RepoRoot 'dist'
$BuildRoot = Join-Path $RepoRoot 'build'
$BundleDir = Join-Path $DistRoot 'caj2pdf-py'
$PortableStage = Join-Path $BuildRoot "caj2pdf-py-$Version-win64-portable"
$PortableZip = Join-Path $DistRoot "caj2pdf-py-$Version-win64-portable.zip"
$InstallerExe = Join-Path $DistRoot "caj2pdf-py-$Version-win64-setup.exe"
$ChecksumFile = Join-Path $DistRoot 'SHA256SUMS.txt'

if ($Clean) {
    if (Test-Path $DistRoot) { Remove-Item -Recurse -Force $DistRoot }
    if (Test-Path $BuildRoot) { Remove-Item -Recurse -Force $BuildRoot }
}

$IconPath = Join-Path $ScriptDir 'caj2pdf.ico'
if (-not (Test-Path $IconPath)) {
    uv run --locked python (Join-Path $ScriptDir 'generate_icon.py')
    if ($LASTEXITCODE -ne 0) { throw "generate_icon.py failed (exit $LASTEXITCODE)" }
}

Write-Host '[1/4] Running PyInstaller...'
uv run --locked --group packaging pyinstaller --noconfirm --clean (Join-Path $ScriptDir 'caj2pdf.spec')
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed (exit $LASTEXITCODE)" }

foreach ($Launcher in @('caj2pdf-py.exe', 'caj2pdf-gui.exe')) {
    $Info = (Get-Item -LiteralPath (Join-Path $BundleDir $Launcher)).VersionInfo
    if ($Info.FileVersion -ne $Version -or $Info.ProductVersion -ne $Version) {
        throw "Expected file and product version $Version on $Launcher"
    }
}

Write-Host '[2/4] Verifying zero bundled document fonts or samples...'
$Forbidden = Get-ChildItem -Path $BundleDir -Recurse -File -Include *.ttf,*.otf,*.ttc,*.caj,*.kdh,*.nh,*.teb,*.caa,caj2pdf-fonts-v1.bin
if ($Forbidden) {
    $List = ($Forbidden | ForEach-Object { $_.FullName }) -join "`n"
    throw "Forbidden font or sample file(s) found in bundle:`n$List"
}

Write-Host '[3/4] Packaging portable ZIP...'
if (Test-Path $PortableStage) { Remove-Item -Recurse -Force $PortableStage }
if (Test-Path $PortableZip) { Remove-Item -Force $PortableZip }
New-Item -ItemType Directory -Path $PortableStage | Out-Null
Copy-Item -Path (Join-Path $BundleDir '*') -Destination $PortableStage -Recurse
Copy-Item -Path (Join-Path $RepoRoot 'LICENSE') -Destination $PortableStage
Copy-Item -Path (Join-Path $RepoRoot 'README.md') -Destination $PortableStage
Copy-Item -Path (Join-Path $RepoRoot 'docs\USER_GUIDE.md') -Destination $PortableStage
Set-Content -Path (Join-Path $PortableStage 'portable.flag') -Value 'Store queue database and browser uploads in .\data' -Encoding ASCII

Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory(
    $PortableStage,
    $PortableZip,
    [System.IO.Compression.CompressionLevel]::Optimal,
    $true
)
Remove-Item -Recurse -Force $PortableStage

$Artifacts = @($PortableZip)

if (-not $SkipInstaller) {
    Write-Host '[4/4] Building Inno Setup installer...'
    $IsccCandidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
        'C:\Program Files (x86)\Inno Setup 6\ISCC.exe',
        'C:\Program Files\Inno Setup 6\ISCC.exe'
    )
    $Iscc = $IsccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $Iscc) {
        $Cmd = Get-Command iscc -ErrorAction SilentlyContinue
        if ($Cmd) { $Iscc = $Cmd.Source }
    }
    if (-not $Iscc) {
        throw 'Inno Setup 6 (ISCC.exe) not found. Install via: winget install -e --id JRSoftware.InnoSetup'
    }
    if (Test-Path $InstallerExe) { Remove-Item -Force $InstallerExe }
    & $Iscc /Qp "/DMyAppVersion=$Version" (Join-Path $ScriptDir 'caj2pdf.iss')
    if ($LASTEXITCODE -ne 0) { throw "ISCC.exe failed (exit $LASTEXITCODE)" }
    $SetupInfo = (Get-Item -LiteralPath $InstallerExe).VersionInfo
    & (Join-Path $ScriptDir 'verify_installer_version.ps1') -VersionInfo $SetupInfo -ExpectedVersion $Version
    $Artifacts += $InstallerExe
}

$Lines = foreach ($File in $Artifacts) {
    $Hash = (Get-FileHash -Path $File -Algorithm SHA256).Hash.ToLowerInvariant()
    $Name = Split-Path -Leaf $File
    "$Hash  $Name"
}
[System.IO.File]::WriteAllText($ChecksumFile, ($Lines -join [char]10) + [char]10, [System.Text.Encoding]::ASCII)
uv run --locked --group packaging python (Join-Path $ScriptDir 'verify_portable.py') --dist $DistRoot
if ($LASTEXITCODE -ne 0) { throw 'Portable ZIP verification failed' }

Write-Host ''
Write-Host 'Build completed:'
foreach ($File in $Artifacts) {
    $SizeMB = [Math]::Round((Get-Item $File).Length / 1MB, 2)
    Write-Host ("  - {0} ({1} MB)" -f $File, $SizeMB)
}
Write-Host "  - $ChecksumFile"
