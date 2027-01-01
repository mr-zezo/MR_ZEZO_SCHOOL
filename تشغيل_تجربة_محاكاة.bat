@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

where python >nul 2>&1
if %errorlevel%==0 (
    set "PY_CMD=python"
) else (
    where py >nul 2>&1
    if %errorlevel%==0 (
        set "PY_CMD=py -3"
    ) else (
        echo [خطأ] لم يتم العثور على Python 3 على هذا الجهاز.
        echo يرجى تثبيت Python 3 من https://www.python.org/downloads/
        pause
        exit /b 1
    )
)

echo جاري تشغيل بيئة الاختبار الآمنة: سحب حقيقي (قراءة فقط) + مزامنة محاكاة...
%PY_CMD% "%~dp0scripts\sandbox_real_pull.py"
pause
