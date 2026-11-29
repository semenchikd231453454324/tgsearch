@echo off
chcp 65001 >nul
rem Двойной щелчок открывает окно поиска по переписке Telegram в браузере.
cd /d "%~dp0"

where py >nul 2>nul
if not errorlevel 1 (
    py -3 tgsearch.py --gui
    goto end
)
where python >nul 2>nul
if not errorlevel 1 (
    python tgsearch.py --gui
    goto end
)

echo.
echo Не найден Python 3.
echo Установите его с сайта https://www.python.org/downloads/
echo и при установке отметьте галочку "Add python.exe to PATH".
echo Потом запустите этот файл ещё раз.
echo.
echo Python 3 was not found.
echo Install it from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" during installation.
echo Then run this file again.
echo.

:end
pause
