@echo off
title init.json Node Editor
rem Plain cmd launcher. --minimize drops this window to the taskbar as
rem soon as Python starts, before the browser opens. Keep it running while
rem editing; closing the browser page stops the server and closes this window.
rem Remove --minimize below if you want the console to stay visible.
cd /d "%~dp0"

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 "%~dp0node_editor.py" --minimize
) else (
    python "%~dp0node_editor.py" --minimize
)

if errorlevel 1 (
    echo.
    echo Startup failed. Make sure Python 3 is installed and init.json exists.
    pause
)
exit /b 0
