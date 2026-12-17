@echo off
rem Windows: sets up a private Python environment on first run, then starts the app.
rem Double-click it, or run it with arguments:  run.bat scan --top 50   or   run.bat report
setlocal
cd /d "%~dp0"

rem A setup made with a Python older than 3.11 is rebuilt.
if not exist ".venv\Scripts\python.exe" goto setup
".venv\Scripts\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1 && goto install
echo Rebuilding the Python environment with a newer Python
rmdir /s /q .venv

:setup
set "PY="
py -3 -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1 && set "PY=python"
if not defined PY goto nopython
echo Setting up, first run only. This takes a minute.
%PY% -m venv .venv
if errorlevel 1 goto failed

:install
fc /b requirements.txt .venv\installed.txt >nul 2>&1 && goto run
".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto failed
copy /y requirements.txt .venv\installed.txt >nul

:run
".venv\Scripts\python.exe" -m app %*
if errorlevel 1 pause
exit /b

:nopython
echo Python 3.11 or newer is needed. Get it from https://www.python.org/downloads/
echo When installing, tick "Add python.exe to PATH", then run this again.
pause
exit /b 1

:failed
echo Setup didn't finish. Check your internet connection and run this again.
pause
exit /b 1
