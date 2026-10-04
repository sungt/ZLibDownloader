@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    start "" pyw "WeReadDownloader_GUI.pyw"
) else (
    start "" pythonw "WeReadDownloader_GUI.pyw"
)
