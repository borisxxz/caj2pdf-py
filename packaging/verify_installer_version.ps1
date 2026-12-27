# Validate the finished Setup PE resource before publishing its checksum.
param(
    [Parameter(Mandatory = $true)] $VersionInfo,
    [Parameter(Mandatory = $true)] [string]$ExpectedVersion
)

Set-StrictMode -Version Latest
foreach ($Kind in 'File', 'Product') {
    # Inno Setup pads its strings with spaces and appends a zero numeric revision.
    $Text = ([string]$VersionInfo."${Kind}Version").TrimEnd(' ')
    $Parts = foreach ($Part in 'Major', 'Minor', 'Build', 'Private') {
        $VersionInfo."${Kind}${Part}Part"
    }
    $Numeric = $Parts -join '.'
    if ($Text -cne $ExpectedVersion -or $Numeric -cne "${ExpectedVersion}.0") {
        throw "Installer $Kind version mismatch: '$Text' ($Numeric), expected '$ExpectedVersion' (${ExpectedVersion}.0)"
    }
    Write-Host "Installer $Kind version verified ($Text, numeric $Numeric)"
}
