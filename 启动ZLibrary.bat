@echo off
rem Z-Library downloader Windows launcher
cd /d "%~dp0"
if exist "ZLibraryDownloader.exe" (
    start "" "%~dp0ZLibraryDownloader.exe"
    exit /b 0
)
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "ZLibraryDownloader_GUI.pyw"
) else (
    python "ZLibraryDownloader_GUI.py"
)
