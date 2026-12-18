@echo off
cd /d "%~dp0"
rem Launch with pythonw.exe: no console window, no extra black taskbar button
set "PYW=pythonw"
if exist "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if /i "%PYW%"=="pythonw" (
  where pythonw >nul 2>nul || (
    echo pythonw.exe not found. Check Python install, or run "python main.py" to see errors.
    pause
    exit /b 1
  )
)
start "" "%PYW%" "%~dp0main.py"
