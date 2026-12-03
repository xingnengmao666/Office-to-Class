@echo off
setlocal
where pyw.exe >nul 2>&1
if not errorlevel 1 (
    start "" pyw.exe -3 "%~dp0receiver.pyw"
    exit /b
)

where pythonw.exe >nul 2>&1
if not errorlevel 1 (
    start "" pythonw.exe "%~dp0receiver.pyw"
    exit /b
)

echo Install Python 3.11 or later with Tcl/Tk and the Python launcher.
pause
