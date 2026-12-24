@echo off
cd /d "%~dp0"
where py >nul 2>nul && (py -3 -m aimix --demo & goto done)
where python >nul 2>nul && (python -m aimix --demo & goto done)
echo Python is not installed. Get it from https://www.python.org/downloads/
echo Tick "Add python.exe to PATH" in the installer, then open this file again.
:done
pause
