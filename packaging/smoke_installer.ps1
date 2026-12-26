# This test installs the built app on a disposable GitHub-hosted Windows runner.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') {
    throw 'Only run this test on a disposable GitHub-hosted runner.'
}

$Installers = @(Get-ChildItem -Path "$PSScriptRoot\..\dist\caj2pdf-py-*-win64-setup.exe" -File)
if ($Installers.Count -ne 1) { throw 'Expected one installer.' }
$Setup = $Installers[0]
$ExpectedHash = (Get-FileHash -LiteralPath $Setup.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
$Manifest = Get-Content -LiteralPath (Join-Path $Setup.DirectoryName 'SHA256SUMS.txt')
if ($Manifest -cnotcontains "$ExpectedHash  $($Setup.Name)") { throw 'Installer checksum mismatch.' }
$Original = [Environment]::GetEnvironmentVariable('Path', 'User')
$Common = '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART'

try {
    foreach ($AlreadyPresent in @($false, $true)) {
        $Target = Join-Path $env:RUNNER_TEMP ("caj test " + [guid]::NewGuid().ToString('N'))
        $Baseline = ($Original + ';' + $env:RUNNER_TEMP)
        if ($AlreadyPresent) { $Baseline += ';' + $Target }
        [Environment]::SetEnvironmentVariable('Path', $Baseline, 'User')
        $Options = "$Common /SP- /CURRENTUSER /NOICONS /TASKS=addtopath /DIR=""$Target"""
        $Install = Start-Process -FilePath $Setup.FullName -ArgumentList $Options -WindowStyle Hidden -PassThru -Wait
        if ($Install.ExitCode -ne 0) { throw "Install failed with $($Install.ExitCode)." }
        $Cli = Join-Path $Target 'caj2pdf-py.exe'
        & $Cli --version
        if ($LASTEXITCODE -ne 0) { throw 'Installed CLI failed.' }
        $Entries = [Environment]::GetEnvironmentVariable('Path', 'User') -split ';'
        if (@($Entries | Where-Object { $_ -eq $Target }).Count -ne 1) {
            throw 'Missing or duplicate PATH entry.'
        }

        $UserFile = Join-Path $Target 'user-note.txt'
        [IO.File]::WriteAllText($UserFile, 'keep')
        $Uninstaller = Join-Path $Target 'unins000.exe'
        $Uninstall = Start-Process -FilePath $Uninstaller -ArgumentList $Common -WindowStyle Hidden -PassThru -Wait
        if ($Uninstall.ExitCode -ne 0) { throw "Uninstall failed with $($Uninstall.ExitCode)." }
        if (Test-Path -LiteralPath $Cli) { throw 'Installed CLI was not removed.' }
        if ([IO.File]::ReadAllText($UserFile) -ne 'keep') { throw 'User file changed.' }
        if ([Environment]::GetEnvironmentVariable('Path', 'User') -cne $Baseline) {
            throw 'Uninstall changed unrelated or pre-existing PATH entries.'
        }
    }
} finally {
    [Environment]::SetEnvironmentVariable('Path', $Original, 'User')
}
