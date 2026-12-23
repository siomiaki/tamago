@echo off
chcp 65001 >nul
set PYTHONUTF8=1
title Nomikurabe BOT
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" py -3 -m venv .venv
".venv\Scripts\python.exe" -c "import discord, yaml" 2>nul || ".venv\Scripts\python.exe" -m pip install -r requirements.txt
:run
".venv\Scripts\python.exe" bot.py
if errorlevel 2 goto stopped
if errorlevel 1 (
  echo Restarting in 15 seconds...
  ping -n 16 127.0.0.1 >nul
  goto run
)
:stopped
pause
