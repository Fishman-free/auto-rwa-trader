@echo off
rem 注册两个 Windows 计划任务：
rem   RWA_Trader_Daily      每天 08:00 跑一次 run_daily.py（2027-01-01 起）
rem   RWA_Trader_Dashboard  每天 08:01 起看板 127.0.0.1:8788（登录后常驻等价；已开则端口占用无害）
setlocal
set ROOT=%~dp0..
for /f "delims=" %%p in ('where python') do set PY=%%p& goto :got
:got
if "%PY%"=="" (echo python not found & exit /b 1)
echo python = %PY%

schtasks /Create /F /TN "RWA_Trader_Daily" ^
  /TR "\"%PY%\" \"%ROOT%\scripts\run_daily.py\"" ^
  /SC DAILY /ST 08:00 /SD 2027/01/01
schtasks /Create /F /TN "RWA_Trader_Dashboard" ^
  /TR "\"%PY%\" \"%ROOT%\scripts\serve_dashboard.py\" --port 8788" ^
  /SC DAILY /ST 08:01 /SD 2027/01/01
endlocal
