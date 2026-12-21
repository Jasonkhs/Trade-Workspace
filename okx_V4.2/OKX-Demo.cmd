@echo off
setlocal
cd /d "%~dp0"
"..\okx_V4\.venv\Scripts\python.exe" -B -X utf8 -m dashboard.demo_monitor
if errorlevel 1 pause
endlocal
