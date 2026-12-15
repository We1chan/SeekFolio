@echo off
setlocal
pushd "%~dp0.."
if not exist ".venv\Scripts\pythonw.exe" goto missing
if not exist "data\classroom\seekfolio.sqlite3" goto missing
start "SeekFolio" ".venv\Scripts\pythonw.exe" -I -B -m seekfolio --data-dir "%CD%\data\classroom"
popd
exit /b 0
:missing
echo Run uv sync --locked and uv run --locked python -m samples.prepare_demo first.
popd
pause
exit /b 1
