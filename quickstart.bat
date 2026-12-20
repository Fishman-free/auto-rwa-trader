@echo off
rem 双击打开看板：起本地服务并在浏览器打开 http://127.0.0.1:8788/
rem 如果已经在跑，会直接打开页面（端口占用无影响）。
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (set PY=py -3) else (set PY=python)
if exist "%USERPROFILE%\scoop\apps\python\current\python.exe" set PY="%USERPROFILE%\scoop\apps\python\current\python.exe"
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
start "" /b %PY% scripts\serve_dashboard.py --port 8788
timeout /t 2 /nobreak >nul
start "" http://127.0.0.1:8788/
endlocal
