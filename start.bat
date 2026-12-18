@echo off
rem Double-click to start Ticket Resolver. It installs what is missing the first time, then opens your browser.
cd /d "%~dp0"
title Ticket Resolver
where python >nul 2>nul
if errorlevel 1 (
  echo Python is not installed. Install Python 3.12 from https://www.python.org/downloads/ and try again.
  pause
  exit /b 1
)
python serve.py
echo.
echo Ticket Resolver stopped.
pause
