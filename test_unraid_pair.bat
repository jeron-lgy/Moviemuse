@echo off
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" -X utf8 -u -m devtools.unraid_sample %*
set "RESULT=%errorlevel%"
pause
exit /b %RESULT%
