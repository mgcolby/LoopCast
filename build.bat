@echo off
rem Build a single-file LoopCast.exe and LoopCast.zip for sharing.
rem Output goes to build_out\ first (a running LoopCast.exe locks dist\), then is copied to dist\ when possible.
cd /d "%~dp0"
rem 1) Regenerate the full third-party license texts that ship inside the exe and the zip.
.venv\Scripts\python.exe -m piplicenses --from=mixed --format=plain-vertical --with-license-file --no-license-path --ignore-packages pip setuptools wheel pip-licenses prettytable wcwidth tomli pyinstaller pyinstaller-hooks-contrib altgraph pefile pywin32-ctypes packaging playwright pyee greenlet typing_extensions pillow > THIRD_PARTY_LICENSES.txt
if errorlevel 1 exit /b 1
rem 2) Build. LICENSE, the notices and the license texts are bundled so the About dialog can show them.
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onefile --windowed --name LoopCast --distpath build_out ^
  --add-data "LICENSE;." --add-data "THIRD_PARTY_NOTICES.md;." --add-data "THIRD_PARTY_LICENSES.txt;." loopcast.py
if errorlevel 1 exit /b 1
rem 3) Zip for sharing.
copy /y README.md build_out\README.md >nul
copy /y LICENSE build_out\LICENSE >nul
copy /y THIRD_PARTY_NOTICES.md build_out\THIRD_PARTY_NOTICES.md >nul
copy /y THIRD_PARTY_LICENSES.txt build_out\THIRD_PARTY_LICENSES.txt >nul
powershell -NoProfile -Command "Compress-Archive -Force -Path build_out\LoopCast.exe, build_out\README.md, build_out\LICENSE, build_out\THIRD_PARTY_NOTICES.md, build_out\THIRD_PARTY_LICENSES.txt -DestinationPath build_out\LoopCast.zip"
if errorlevel 1 exit /b 1
rem 4) Publish into dist\ unless a running LoopCast.exe holds it.
if not exist dist mkdir dist
copy /y build_out\LoopCast.zip dist\LoopCast.zip >nul
copy /y build_out\LoopCast.exe dist\LoopCast.exe >nul 2>&1 && (echo Built build_out\LoopCast.exe, copied to dist\) || (echo Built build_out\LoopCast.exe; dist\LoopCast.exe is in use, copy it after closing the app)
echo Zip: dist\LoopCast.zip
