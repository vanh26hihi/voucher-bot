@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if "%~1"=="" goto :run_daemon
if /I "%~1"=="demo" (
  py voucher_bot.py --demo
  goto :eof
)
if /I "%~1"=="once" (
  py voucher_bot.py --once
  goto :eof
)
if /I "%~1"=="test-notify" (
  py voucher_bot.py --test-notify
  goto :eof
)
if /I "%~1"=="stats" (
  py voucher_bot.py --stats
  goto :eof
)
if /I "%~1"=="test" (
  py -m unittest discover -s tests -v
  goto :eof
)

py voucher_bot.py %*
goto :eof

:run_daemon
py voucher_bot.py
