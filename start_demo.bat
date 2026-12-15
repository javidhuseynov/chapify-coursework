@echo off
setlocal
rem Starts the whole demonstration in separate windows:
rem   Chapify            http://127.0.0.1:8000
rem   Chapify Pay        http://127.0.0.1:8001   (test payment gateway)
rem   Printer hub        simulates the devices of all printers (switch them on in Chapify)
rem   Print station      only if CHAPIFY_STATION_KEY is set (a printer on another computer)
rem Run from Command Prompt in the project folder:  start_demo.bat

cd /d "%~dp0"
if not exist venv\Scripts\activate.bat (
    echo Create the virtual environment first:  python -m venv venv
    exit /b 1
)
call venv\Scripts\activate.bat

python manage.py migrate --noinput || exit /b 1
pushd gateway_service
python manage.py migrate --noinput || (popd & exit /b 1)
start "Chapify Pay - port 8001" cmd /k python manage.py runserver 127.0.0.1:8001
popd

start "Chapify - port 8000" cmd /k python manage.py runserver 127.0.0.1:8000

rem Optional: a separate print station with a key from the Printers page.
rem It starts first, so the hub sees its printer is taken and leaves it alone.
if defined CHAPIFY_STATION_KEY (
    start "Chapify Print Station" cmd /k python -m print_station
)

rem The printer hub simulates the devices next to all other printers and pairs
rem them automatically. Every printer is off until an administrator switches it
rem on on the Printers page. Give Chapify a moment to start first.
timeout /t 5 /nobreak >nul
start "Chapify Printer Hub" cmd /k python manage.py run_printer_hub
echo.
echo Chapify:      http://127.0.0.1:8000
echo Chapify Pay:  http://127.0.0.1:8001
echo Printers are off until you switch them on: log in as an administrator, open Printers.
