@echo off
rem Build a single-file LoopCast.exe into dist\ and zip it with the README for sharing.
cd /d "%~dp0"
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onefile --windowed --name LoopCast loopcast.py
if errorlevel 1 exit /b 1
copy /y README.md dist\README.md >nul
powershell -NoProfile -Command "Compress-Archive -Force -Path dist\LoopCast.exe, dist\README.md -DestinationPath dist\LoopCast.zip"
echo Built dist\LoopCast.exe and dist\LoopCast.zip
