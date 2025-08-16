@echo off
REM Build Drapp.exe with PyInstaller (onefile, icon, no console)
set ICON_FILE=drapp.ico

echo Building Drapp.exe...
pyinstaller "%~dp0Drapp.py" ^
    --name "Drapp" ^
    --onefile ^
    --noconsole ^
    --icon "%~dp0%ICON_FILE%" ^
    --add-data "%~dp0%ICON_FILE%;."

echo.
echo Build complete. The EXE is in the "dist" folder.
pause
