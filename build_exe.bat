@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    set "PY=py"
) else (
    set "PY=python"
)

echo [1/2] Installing/updating PyInstaller...
%PY% -m pip install -U pyinstaller
if errorlevel 1 goto :fail

echo [2/2] Building Windows EXE...
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "WeReadDownloader" ^
  --icon "app_icon.ico" ^
  --add-data "app_icon.ico;." ^
  --add-data "app_icon.png;." ^
  --add-data "note_icon.png;." ^
  "WeReadDownloader_GUI.py"
if errorlevel 1 goto :fail

echo.
echo Build complete:
echo   %CD%\dist\WeReadDownloader.exe
echo.
pause
exit /b 0

:fail
echo.
echo Build failed. Please review the messages above.
pause
exit /b 1
