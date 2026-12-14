@echo off
setlocal
pushd "%~dp0" || exit /b 1

if not exist ".venv\Scripts\python.exe" goto missing_python
if not exist "ui\dist-agents\index.html" (
    where npm.cmd >nul 2>&1
    if errorlevel 1 goto missing_node
    call npm.cmd ci --prefix ui
    if errorlevel 1 goto failed
    call npm.cmd run build --prefix ui
    if errorlevel 1 goto failed
)

".venv\Scripts\python.exe" gui.py %*
if errorlevel 1 goto failed
popd
exit /b 0

:missing_python
echo RepoCoder's .venv was not found. Create the environment and install requirements.txt first.
goto failed

:missing_node
echo Node.js and npm are needed to build the workbench for its first launch.

:failed
echo RepoCoder could not start. See docs\gui.md for setup instructions.
popd
pause
exit /b 1
