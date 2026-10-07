@echo off
rem Python 3.14.5 x64; isolated ZLibrary build directories
setlocal
cd /d "%~dp0"
echo [1/2] Installing locked dependencies...
python -m pip install -r requirements-zlib-build.txt || goto :error
echo [2/2] Building ZLibrary only...
python -m PyInstaller --noconfirm --clean --workpath zlib-build --distpath zlib-dist ZLibraryDownloader.spec || goto :error
echo.
echo Finished: zlib-dist\ZLibraryDownloader.exe
pause
exit /b 0

:error
echo.
echo Build failed. Please check the error above.
pause
exit /b 1
