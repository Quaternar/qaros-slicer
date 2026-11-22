param(
    [Parameter(Position = 0)]
    [string] $Case = (Join-Path $PSScriptRoot 'demo\demo.foam'),

    [string] $ParaView = 'D:\ParaView 5.12.1\bin\paraview.exe',

    [ValidateSet('Default', 'FlexibleDamBreak', 'Tube3D')]
    [string] $Preset = 'Default'
)

$ErrorActionPreference = 'Stop'
$caseItem = Get-Item -LiteralPath $Case
if (!$caseItem.PSIsContainer -and $caseItem.Extension -ne '.foam') {
    throw 'Choose an OpenFOAM case directory or a .foam file.'
}
$paraViewItem = Get-Item -LiteralPath $ParaView
$startup = Join-Path $PSScriptRoot 'openfoam_startup.py'
$plugin = Join-Path $PSScriptRoot 'QarosLivePlugin.py'
if (!(Test-Path -LiteralPath $plugin -PathType Leaf)) {
    throw 'Run Start-OpenFOAM.ps1 from the QAROS ParaView Live directory.'
}
$launch = [System.Diagnostics.ProcessStartInfo]::new()
$launch.FileName = $paraViewItem.FullName
$launch.Arguments = '--script "' + $startup + '"'
$launch.UseShellExecute = $false
$launch.EnvironmentVariables['QAROS_OPENFOAM_CASE'] = $caseItem.FullName
$launch.EnvironmentVariables['QAROS_OPENFOAM_PLUGIN_DIR'] = $PSScriptRoot
$launch.EnvironmentVariables['QAROS_OPENFOAM_PRESET'] = $Preset
$launch.EnvironmentVariables['PYTHONDONTWRITEBYTECODE'] = '1'
[void] [System.Diagnostics.Process]::Start($launch)
