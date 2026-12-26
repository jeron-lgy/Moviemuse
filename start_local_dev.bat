@echo off
setlocal
cd /d "%~dp0"
set "PYTHON_EXE=.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"
"%PYTHON_EXE%" -X utf8 -u -m devtools.launcher %*
if errorlevel 1 (
  if "%~1"=="" pause
  exit /b 1
)
