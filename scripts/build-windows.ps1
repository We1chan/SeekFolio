param(
    [string]$InnoCompiler,
    [string]$BgeModel,
    [string]$ImageModel,
    [string]$OutputDirectory,
    [switch]$IncludeTester
)

$ErrorActionPreference = 'Stop'
$seekfolioProject = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$seekfolioPreviousDirectory = (Get-Location).Path
$seekfolioEnvNames = @('PYTHONPYCACHEPREFIX', 'PYINSTALLER_CONFIG_DIR', 'SEEKFOLIO_INSTALLER_ASSETS', 'SEEKFOLIO_INSTALLER_ICON', 'SEEKFOLIO_BUILD_TESTER')
$seekfolioPreviousEnv = @{}
$seekfolioEnvironment = [Environment]::GetEnvironmentVariables('Process')
foreach ($name in $seekfolioEnvNames) {
    $present = $seekfolioEnvironment.Contains($name)
    $seekfolioPreviousEnv[$name] = @{
        Present = $present
        Value = if ($present) { [string]$seekfolioEnvironment[$name] } else { $null }
    }
}
try {
Set-Location -LiteralPath $seekfolioProject
if ([System.Environment]::OSVersion.Platform -ne [System.PlatformID]::Win32NT) {
    throw 'The Windows installer must be built on Windows.'
}
if (-not $InnoCompiler) {
    $command = Get-Command 'ISCC.exe' -ErrorAction SilentlyContinue
    if ($command) { $InnoCompiler = $command.Source }
}
if (-not $InnoCompiler -or -not (Test-Path -LiteralPath $InnoCompiler -PathType Leaf)) {
    throw 'Supply the path to Inno Setup 7 ISCC.exe with -InnoCompiler.'
}
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $seekfolioProject 'dist' }
New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
$seekfolioVersion = uv run --locked python -c "import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$seekfolioOutput = Join-Path $OutputDirectory "SeekFolio-$seekfolioVersion-Setup.exe"
if (Test-Path -LiteralPath $seekfolioOutput) {
    throw "Installer already exists: $seekfolioOutput. Choose a different output directory."
}
$seekfolioBuild = Join-Path $seekfolioProject ('build\windows-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $seekfolioBuild | Out-Null
# Never reuse bytecode, module graphs or bootloader artifacts from another build.
$env:PYTHONPYCACHEPREFIX = Join-Path $seekfolioBuild 'python-cache'
$env:PYINSTALLER_CONFIG_DIR = Join-Path $seekfolioBuild 'pyinstaller-cache'
$seekfolioAssets = Join-Path $seekfolioBuild 'assets'
$prepareArgs = @('installer/prepare_assets.py', '--assets', $seekfolioAssets)
if ($BgeModel) { $prepareArgs += @('--bge-model', $BgeModel) }
if ($ImageModel) { $prepareArgs += @('--image-model', $ImageModel) }
uv run --locked --group packaging python @prepareArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$env:SEEKFOLIO_INSTALLER_ASSETS = $seekfolioAssets
$env:SEEKFOLIO_INSTALLER_ICON = Join-Path $seekfolioAssets 'seekfolio.ico'
$env:SEEKFOLIO_BUILD_TESTER = if ($IncludeTester) { '1' } else { '0' }
uv run --locked --group packaging pyinstaller --noconfirm --workpath (Join-Path $seekfolioBuild 'work') --distpath (Join-Path $seekfolioBuild 'dist') 'installer/seekfolio.spec'
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$bundle = Join-Path $seekfolioBuild 'dist\SeekFolio'
& $InnoCompiler "/DAppBundle=$bundle" "/DAppVersion=$seekfolioVersion" "/DAppIcon=$env:SEEKFOLIO_INSTALLER_ICON" "/O$OutputDirectory" 'installer/seekfolio.iss'
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Write-Output "Installer: $seekfolioOutput"
Write-Output "Bundle: $bundle"
} finally {
    foreach ($name in $seekfolioEnvNames) {
        $original = $seekfolioPreviousEnv[$name]
        if (-not $original.Present) {
            Remove-Item -LiteralPath ('Env:' + $name) -ErrorAction SilentlyContinue
        } elseif ($original.Value -ceq '') {
            # Windows PowerShell 5.1 removes an empty value through the .NET API.
            if (-not ('SeekFolioBuildEnvironment_7441a22f' -as [type])) {
                Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;
public static class SeekFolioBuildEnvironment_7441a22f {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern bool SetEnvironmentVariableW(string name, string value);
}
'@
            }
            if (-not [SeekFolioBuildEnvironment_7441a22f]::SetEnvironmentVariableW($name, '')) {
                throw "Could not restore the empty environment variable: $name"
            }
        } else {
            [Environment]::SetEnvironmentVariable($name, $original.Value, 'Process')
        }
    }
    Set-Location -LiteralPath $seekfolioPreviousDirectory
}
