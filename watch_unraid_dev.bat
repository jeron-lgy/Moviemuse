@echo off
call "%~dp0sync_unraid_dev.bat" --watch
if errorlevel 1 pause
