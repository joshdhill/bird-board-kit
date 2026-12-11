@echo off
rem Rebuilds board-live.html from today's BirdNET detections, then (only if
rem github-publish.txt exists) updates the public copy on GitHub Pages.
rem "run_board.bat auto" is for Task Scheduler: it never waits at the end.
rem The result of each run is saved in last-run.txt next to this file
rem (the public copy writes publish-log.txt).
set "LOG=%~dp0last-run.txt"
set "PYX="
where py >nul 2>nul
if not errorlevel 1 set "PYX=py"
if defined PYX goto build
where python >nul 2>nul
if not errorlevel 1 set "PYX=python"
if defined PYX goto build
echo Python was not found. Install it from https://www.python.org/downloads/> "%LOG%"
echo and tick "Add python.exe to PATH" during setup, then run this again.>> "%LOG%"
goto show
:build
%PYX% "%~dp0build_live_board.py" > "%LOG%" 2>&1
if exist "%~dp0github-publish.txt" %PYX% "%~dp0publish_to_github.py" >nul 2>&1
:show
type "%LOG%"
if /i "%~1"=="auto" exit /b
timeout /t 10
