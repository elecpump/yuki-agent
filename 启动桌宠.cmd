@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "python=python"
if exist ".venv\Scripts\python.exe" set "python=.venv\Scripts\python.exe"
"%python%" scripts\desktop_pet.py start
set "result=%errorlevel%"
popd
if not "%result%"=="0" pause
exit /b %result%
