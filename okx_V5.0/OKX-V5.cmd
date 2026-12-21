@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem User-launched offline walkthrough. Pass --no-open for a non-interactive check.
if not "%~2"=="" goto usage
if "%~1"=="" goto start
if /I not "%~1"=="--no-open" goto usage
:start
pushd "%~dp0" || goto failed_directory
if /I "%~1"=="--no-open" goto headless
python.exe -B -X utf8 run.py desktop
goto done
:headless
python.exe -B -X utf8 run.py desktop --no-open
:done
set "result=%errorlevel%"
popd
if not "%result%"=="0" if "%~1"=="" pause
exit /b %result%
:failed_directory
echo Cannot enter the v5.0 folder. 1>&2
if "%~1"=="" pause
exit /b 2
:usage
echo Usage: OKX-V5.cmd [--no-open] 1>&2
exit /b 2
