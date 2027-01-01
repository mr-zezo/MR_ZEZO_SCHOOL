@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"

title MR_ZEZO_SCHOOL - التشغيل المحلي

set "PY_CMD="
where python >nul 2>nul && (
    python -c "import sys; sys.exit(0 if sys.version_info[0] >= 3 else 1)" >nul 2>nul && set "PY_CMD=python"
)
if "%PY_CMD%"=="" (
    where py >nul 2>nul && (
        py -3 -c "import sys; sys.exit(0 if sys.version_info[0] >= 3 else 1)" >nul 2>nul && set "PY_CMD=py -3"
    )
)

if "%PY_CMD%"=="" (
    echo [خطأ] لم يتم العثور على Python 3 على هذا الجهاز.
    echo يرجى تثبيت Python 3 من https://www.python.org/downloads/
    echo مع تفعيل خيار "Add python.exe to PATH" ثم إعادة المحاولة.
    pause
    exit /b 1
)

set "PORT=3000"
for /f "usebackq delims=" %%P in (`%PY_CMD% -c "import json, pathlib; p=pathlib.Path('config.json'); e=pathlib.Path('config.example.json'); d=json.loads((p if p.exists() else e).read_text(encoding='utf-8')) if (p.exists() or e.exists()) else {}; print(int(d.get('port', 3000)))" 2^>nul`) do set "PORT=%%P"

set "HEALTH_URL=http://127.0.0.1:%PORT%/api/health?skip_online=1"
set "APP_URL=http://localhost:%PORT%/index.html"

call :CHECK_HEALTH
if "%SERVER_READY%"=="1" (
    echo الخادم المحلي يعمل بالفعل على المنفذ %PORT%. جاري فتح المتصفح...
    start "" "%APP_URL%"
    exit /b 0
)

echo جاري تشغيل الخادم المحلي لمنظومة MR_ZEZO_SCHOOL على المنفذ %PORT%...
start "MR_ZEZO_SCHOOL Local Server" /min %PY_CMD% "%~dp0scripts\local_server.py" --port %PORT%

set /a TRIES=0
:WAIT_LOOP
set /a TRIES+=1
timeout /t 1 /nobreak >nul
call :CHECK_HEALTH
if "%SERVER_READY%"=="1" (
    echo تم تشغيل الخادم بنجاح. جاري فتح المتصفح...
    start "" "%APP_URL%"
    exit /b 0
)
if %TRIES% LSS 15 goto WAIT_LOOP

echo [خطأ] لم يستجب الخادم المحلي على %HEALTH_URL%.
echo يرجى مراجعة سجل الأخطاء داخل مجلد logs\server.log
pause
exit /b 1

:CHECK_HEALTH
set "SERVER_READY=0"
%PY_CMD% -c "import urllib.request, json, sys; r=urllib.request.urlopen('%HEALTH_URL%', timeout=4.0); d=json.loads(r.read().decode('utf-8')); sys.exit(0 if d.get('ok') else 1)" >nul 2>nul
if %ERRORLEVEL%==0 set "SERVER_READY=1"
exit /b 0
