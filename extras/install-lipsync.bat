@echo off
rem Installs the LoopCast lip-sync userscript into Edge (or Chrome) via Tampermonkey.
echo Step 1: Edge is opening the Tampermonkey add-on page. Click "Get", then "Add extension".
start msedge "https://microsoftedge.microsoft.com/addons/search/tampermonkey"
echo.
pause
echo Step 2: Edge is opening the script. Tampermonkey will show an Install button - click it.
start msedge "https://github.com/mgcolby/LoopCast/raw/main/extras/video-delay.user.js"
echo.
echo Done. Play a YouTube video with LoopCast streaming and press Ctrl+Shift+Up until the lips match.
echo Ctrl+Shift+Down steps back, Ctrl+Shift+D turns it off and on.
pause
