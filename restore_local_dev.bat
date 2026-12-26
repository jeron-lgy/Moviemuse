@echo off
setlocal
cd /d "%~dp0"
call start_local_dev.bat --menu
if errorlevel 1 pause
