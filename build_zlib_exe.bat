@echo off
rem Python 3.14.5 x64; isolated ZLibrary build directories
setlocal
cd /d "%~dp0"
echo [1/3] Installing locked dependencies...
python -m pip install -r requirements-zlib-build.txt || goto :error
echo [2/3] Running ZLibrary regression tests...
rem Stop here if any test fails, so a broken build never ships.
python -m unittest discover -s tests/zlib -t . || goto :testfail
echo [3/3] Building ZLibrary only (onedir)...
python -m PyInstaller --noconfirm --clean --workpath zlib-build --distpath zlib-dist ZLibraryDownloader.spec || goto :error
echo.
echo Finished: zlib-dist\ZLibraryDownloader\ZLibraryDownloader.exe
echo Share the whole zlib-dist\ZLibraryDownloader folder, not the EXE alone.
pause
exit /b 0

:testfail
echo.
echo Tests failed. Build stopped; see the failures above.
pause
exit /b 1

:error
echo.
echo Build failed. Please check the error above.
pause
exit /b 1
