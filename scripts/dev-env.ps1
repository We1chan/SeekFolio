# Dot-source from PowerShell before running SeekFolio development commands.
$SeekFolioDataDir = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../data'))
$env:UV_CACHE_DIR = Join-Path $SeekFolioDataDir 'cache/uv'
$env:UV_PYTHON_INSTALL_DIR = Join-Path $SeekFolioDataDir 'python'
$env:PYTHONPYCACHEPREFIX = Join-Path $SeekFolioDataDir 'cache/python'
$env:TEMP = Join-Path $SeekFolioDataDir 'tmp'
$env:TMP = $env:TEMP
$env:TMPDIR = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null
