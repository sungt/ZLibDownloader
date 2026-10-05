@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    set "PY=py"
) else (
    set "PY=python"
)

rem Stop early if the old EXE is still running (Windows cannot overwrite a running EXE).
tasklist /FI "IMAGENAME eq WeReadDownloader.exe" 2>nul | find /I "WeReadDownloader.exe" >nul
if %errorlevel%==0 goto :running

echo [1/4] Running tests...
%PY% run_tests.py
if errorlevel 1 goto :testfail

echo [2/4] Installing/updating PyInstaller...
%PY% -m pip install -U pyinstaller
if errorlevel 1 goto :fail

echo [3/4] Building Windows EXE from WeReadDownloader.spec (UPX disabled)...
%PY% -m PyInstaller --noconfirm --clean WeReadDownloader.spec
if errorlevel 1 goto :fail

echo [4/4] Cleaning temporary build files...
if exist build rmdir /s /q build
for /d /r %%d in (__pycache__) do @if exist "%%d" rmdir /s /q "%%d"

echo.
echo Build complete:
echo   %CD%\dist\WeReadDownloader.exe
echo.
pause
exit /b 0

:running
echo.
echo WeReadDownloader.exe is still running, so dist\WeReadDownloader.exe cannot be replaced.
echo Please close the program (also check the system tray icon), then run build_exe.bat again.
pause
exit /b 1

:testfail
echo.
echo Tests failed - build aborted. See the messages above.
pause
exit /b 1

:fail
echo.
echo Build failed. Please review the messages above.
echo If it says "PermissionError ... dist\WeReadDownloader.exe": the old EXE is in use
echo (still running, or being scanned by antivirus). Close it and try again.
pause
exit /b 1
