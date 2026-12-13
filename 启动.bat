@echo off
chcp 65001 >nul
title 股基盯盘
cd /d "%~dp0"

set PORT=8765
set PY=

where python >nul 2>nul
if not errorlevel 1 set PY=python

if "%PY%"=="" (
  where py >nul 2>nul
  if not errorlevel 1 set PY=py
)

if "%PY%"=="" (
  for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    "C:\Python313\python.exe"
    "C:\Python312\python.exe"
    "C:\Python311\python.exe"
  ) do if exist %%P if "%PY%"=="" set PY=%%~P
)

if "%PY%"=="" (
  echo.
  echo   没找到 Python，无法启动。
  echo   请先安装 Python 3.8 以上版本：https://www.python.org/downloads/
  echo   安装时记得勾选 "Add python.exe to PATH"。
  echo.
  pause
  exit /b 1
)

echo 正在启动，请稍候…（浏览器会自动打开）
"%PY%" server.py
pause
