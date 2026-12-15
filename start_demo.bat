@echo off
setlocal
rem Starts the whole demonstration in separate windows:
rem   Chapify            http://127.0.0.1:8000
rem   Chapify Pay        http://127.0.0.1:8001   (test payment gateway)
rem   Print station      for Library Printer 1 (a new key is created each time),
rem                      or for the printer whose key is in CHAPIFY_STATION_KEY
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

rem Every printer prints through its print station. Start one for Library
rem Printer 1 unless a key was given; other printers stay offline until a
rem station is started for them (see README).
if not defined CHAPIFY_STATION_KEY (
    for /f "usebackq delims=" %%k in (`python manage.py printer_station_key "Library Printer 1" --key-only 2^>nul`) do set "CHAPIFY_STATION_KEY=%%k"
)

if defined CHAPIFY_STATION_KEY (
    rem Give Chapify a moment to start before the station connects.
    timeout /t 3 /nobreak >nul
    start "Chapify Print Station" cmd /k python -m print_station
) else (
    echo.
    echo No print station started: there is no printer called "Library Printer 1".
    echo Connect a printer on the Printers page, then in a new window:
    echo     set CHAPIFY_STATION_KEY=^<key^>
    echo     python -m print_station
)
echo.
echo Chapify:      http://127.0.0.1:8000
echo Chapify Pay:  http://127.0.0.1:8001
