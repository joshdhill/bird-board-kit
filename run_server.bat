@echo off
rem Shares board-live.html on your home network (see serve_board.py).
rem Normally started for you at login. Output goes to server-log.txt.
set "LOG=%~dp0server-log.txt"
where py >nul 2>nul
if not errorlevel 1 goto runpy
where python >nul 2>nul
if not errorlevel 1 goto runpython
echo Python was not found. Install it from https://www.python.org/downloads/> "%LOG%"
exit /b 1
:runpy
py "%~dp0serve_board.py" > "%LOG%" 2>&1
exit /b
:runpython
python "%~dp0serve_board.py" > "%LOG%" 2>&1
exit /b
