@echo off
rem Python 3.14.5 x64; isolated ZLibrary build directories
setlocal
cd /d "%~dp0"
rem A running ZLibraryDownloader.exe locks _internal files and breaks PyInstaller COLLECT.
%SystemRoot%\System32\tasklist.exe /FI "IMAGENAME eq ZLibraryDownloader.exe" 2>nul | %SystemRoot%\System32\find.exe /I "ZLibraryDownloader.exe" >nul
if not errorlevel 1 (
    echo.
    echo [ERROR] ZLibraryDownloader.exe is still running. Close it, then build again.
    echo Reason: rebuilding zlib-dist\ZLibraryDownloader needs to delete _internal files
    echo that the running app keeps locked, which causes WinError 5 access-denied.
    pause
    exit /b 1
)
echo [1/4] Installing locked dependencies...
python -m pip install -r requirements-zlib-build.txt || goto :error
echo [2/4] Running ZLibrary regression tests...
rem Stop here if any test fails, so a broken build never ships.
rem Tests run in parallel processes; failures are re-run once in a single process before the build is stopped.
rem Set ZLIB_SERIAL_TESTS=1 to run everything in one process (slowest, most conservative).
if not exist zlib-build mkdir zlib-build
if "%ZLIB_SERIAL_TESTS%"=="1" (
    python -m unittest discover -s tests/zlib -t . > zlib-build\test-log.txt 2>&1
) else (
    python run_tests.py --parallel > zlib-build\test-log.txt 2>&1
)
if errorlevel 1 goto :testfail
echo Tests passed. Log: zlib-build\test-log.txt
echo [3/4] Building ZLibrary only (onedir)...
python -m PyInstaller --noconfirm --clean --workpath zlib-build --distpath zlib-dist ZLibraryDownloader.spec || goto :error
echo [4/4] Creating versioned release folder, zip and sha256...
python make_release.py || goto :error
echo.
echo Finished: zlib-dist\ZLibraryDownloader\ZLibraryDownloader.exe
python -c "import json;print('Built version: v'+json.load(open(r'docs\version.json',encoding='utf-8'))['version'])"
echo Versioned copy and zip: zlib-dist\ZLibraryDownloader-v^<version^> and ...-Windows-x64.zip
echo Share the zip or a whole folder, not the EXE alone.
pause
exit /b 0

:testfail
echo.
echo ===== Failed tests =====
findstr /B /C:"FAIL:" /C:"ERROR:" /C:"AssertionError" /C:"Ran " zlib-build\test-log.txt
echo.
echo Tests failed. Build stopped. Full log: zlib-build\test-log.txt
echo NOTE: no new EXE was built. zlib-dist still holds the OLD version:
if exist "zlib-dist\ZLibraryDownloader\_internal\version.json" python -c "import json;print('  old version in zlib-dist: v'+json.load(open(r'zlib-dist\ZLibraryDownloader\_internal\version.json',encoding='utf-8'))['version'])"
python -c "import json;print('  source version (not built): v'+json.load(open(r'docs\version.json',encoding='utf-8'))['version'])"
pause
exit /b 1

:error
echo.
echo Build failed. Please check the error above.
pause
exit /b 1
