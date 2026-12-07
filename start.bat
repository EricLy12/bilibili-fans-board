@echo off
chcp 65001 >nul 2>&1
title Bilibili Fans Monitor
cd /d "%~dp0"

set "PYEXE="
for /f "delims=" %%I in ('where python 2^>nul') do if not defined PYEXE set "PYEXE=%%I"
if not defined PYEXE (
  for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do (
    if exist "%%D\python.exe" if not defined PYEXE set "PYEXE=%%D\python.exe"
  )
)
if not defined PYEXE (
  echo [ERROR] Python 3.9+ not found. Install Python or edit start.bat manually.
  pause
  exit /b 1
)

echo Starting monitor service...
echo Keep this window open. Close it (or use Settings -^> Stop) to quit.
echo.
"%PYEXE%" monitor.py
echo.
echo Monitor stopped.
pause
