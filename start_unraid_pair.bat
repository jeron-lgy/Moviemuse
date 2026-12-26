@echo off
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" -X utf8 -u -m devtools.unraid_pair %*
if errorlevel 1 (
  pause
  exit /b 1
)
