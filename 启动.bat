@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title EasyRun - Keep this window open
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY_CMD="
where python >nul 2>nul
if not errorlevel 1 set "PY_CMD=python"
if not defined PY_CMD (
  where py >nul 2>nul
  if not errorlevel 1 set "PY_CMD=py -3"
)
if not defined PY_CMD (
  echo.
  echo [ERROR] Python 3.11 or newer was not found.
  echo Install Python and enable "Add python.exe to PATH", then run this file again.
  echo.
  pause
  exit /b 1
)

echo.
echo  ================================================
echo    EasyRun
echo  ================================================
echo  Starting local workbench ...
echo  Keep this window open. Close it or press Ctrl+C to stop.
echo.
%PY_CMD% -B main.py %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
  echo.
  echo [ERROR] The program exited unexpectedly. Error code: %EXIT_CODE%
  echo Check the messages above and try again.
  echo.
  pause
)
endlocal & exit /b %EXIT_CODE%
