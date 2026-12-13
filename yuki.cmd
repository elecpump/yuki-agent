@echo off
setlocal
pushd "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m yuki.supervisor.launcher %*
) else (
    python -m yuki.supervisor.launcher %*
)
set "result=%errorlevel%"
popd
exit /b %result%
