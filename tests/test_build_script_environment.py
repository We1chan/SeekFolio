import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell build script")
@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh.exe"])
def test_build_script_restores_environment_and_working_directory_on_failure(
    tmp_path: Path, shell: str
) -> None:
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} is not installed")
    build_script = Path(__file__).resolve().parents[1] / "scripts" / "build-windows.ps1"

    def quote(value: Path) -> str:
        return str(value).replace("'", "''")

    command = f"""
$ErrorActionPreference = 'Stop'
$names = @('PYTHONPYCACHEPREFIX', 'PYINSTALLER_CONFIG_DIR', 'SEEKFOLIO_INSTALLER_ASSETS', 'SEEKFOLIO_INSTALLER_ICON', 'SEEKFOLIO_BUILD_TESTER')
$before = [Environment]::GetEnvironmentVariables('Process')
$directory = (Get-Location).Path
$message = ''
try {{ & '{quote(build_script)}' -InnoCompiler '{quote(tmp_path / "missing-iscc.exe")}' }}
catch {{ $message = $_.Exception.Message }}
if ($message -notlike 'Supply the path*') {{ throw "Unexpected build failure: $message" }}
if ((Get-Location).Path -cne $directory) {{ throw 'Working directory was not restored' }}
$after = [Environment]::GetEnvironmentVariables('Process')
foreach ($name in $names) {{
    if ($before.Contains($name) -ne $after.Contains($name)) {{ throw "Presence changed: $name" }}
    if ($before.Contains($name) -and -not [string]::Equals([string]$before[$name], [string]$after[$name], [StringComparison]::Ordinal)) {{ throw "Value changed: $name" }}
}}
"""
    env = dict(os.environ)
    for name in (
        "PYTHONPYCACHEPREFIX",
        "PYINSTALLER_CONFIG_DIR",
        "SEEKFOLIO_INSTALLER_ASSETS",
        "SEEKFOLIO_INSTALLER_ICON",
        "SEEKFOLIO_BUILD_TESTER",
    ):
        env.pop(name, None)
    env["PYINSTALLER_CONFIG_DIR"] = str(tmp_path / "existing cache")
    env["SEEKFOLIO_INSTALLER_ASSETS"] = ""
    env["SEEKFOLIO_INSTALLER_ICON"] = "existing icon value"
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
