@echo off
setlocal
set "hostPython=%LOCALAPPDATA%\Programs\InvestmentAuto\python\python.exe"
if not exist "%hostPython%" (
  echo Install AI Trading Automation v2.4.0 under this Windows account first.
  pause
  exit /b 1
)
"%hostPython%" -s -u "%~dp0host.py" %*
if errorlevel 1 pause
