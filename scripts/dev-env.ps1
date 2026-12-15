# Dot-source from PowerShell before running SeekFolio development commands.
$SeekFolioDataDir = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../data'))
$env:UV_CACHE_DIR = Join-Path $SeekFolioDataDir 'cache/uv'
$env:UV_PYTHON_INSTALL_DIR = Join-Path $SeekFolioDataDir 'python'
$env:PYTHONPYCACHEPREFIX = Join-Path $SeekFolioDataDir 'cache/python'
$env:TEMP = Join-Path $SeekFolioDataDir 'tmp'
$env:TMP = $env:TEMP
$env:TMPDIR = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

# Prefer a project-local Rust installation if available. Otherwise use system Cargo.
if (Test-Path (Join-Path $SeekFolioDataDir 'cargo/bin/cargo.exe')) {
    $env:RUSTUP_HOME = Join-Path $SeekFolioDataDir 'rustup'
    $env:CARGO_HOME = Join-Path $SeekFolioDataDir 'cargo'
    $env:Path = "$env:CARGO_HOME\bin;$env:Path"
    $mingwLocal = Join-Path $SeekFolioDataDir 'cargo/mingw-bin.txt'
    if (-not $env:SEEKFOLIO_MINGW_BIN -and (Test-Path -LiteralPath $mingwLocal)) {
        $env:SEEKFOLIO_MINGW_BIN = (Get-Content -LiteralPath $mingwLocal -TotalCount 1)
    }
}
if ($env:SEEKFOLIO_MINGW_BIN) {
    $env:Path = "$env:SEEKFOLIO_MINGW_BIN;$env:Path"
}
