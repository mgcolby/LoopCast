@echo off
rem Dev launcher: run LoopCast from the venv without a console window.
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0loopcast.py"
