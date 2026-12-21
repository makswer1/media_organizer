@echo off
setlocal
cd /d "%~dp0"

set "CFG=config.yaml"
set "EXTRA="
if "%~1"=="" goto after_args
set "FIRST=%~1"
if "%FIRST:~0,1%"=="-" goto collect_args
set "CFG=%~1"
shift

:collect_args
if "%~1"=="" goto after_args
set "EXTRA=%EXTRA% %1"
shift
goto collect_args

:after_args
if exist "%~dp0tools\ffmpeg" set "PATH=%~dp0tools\ffmpeg;%PATH%"
if exist "%~dp0tools\exiftool" set "PATH=%~dp0tools\exiftool;%PATH%"

if /I "%CFG%"=="config.yaml" if not exist "%~dp0config.yaml" if exist "%~dp0config.example.yaml" (
    echo [INFO] config.yaml not found. Creating from config.example.yaml...
    copy /Y "%~dp0config.example.yaml" "%~dp0config.yaml" >nul
)

set "PY="
if exist "%~dp0.venv\Scripts\python.exe" if exist "%~dp0.venv\pyvenv.cfg" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY (
    echo [ERROR] Valid Python venv not found.
    echo Expected: %~dp0.venv\Scripts\python.exe with pyvenv.cfg
    pause
    exit /b 1
)

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONPATH=%~dp0src"

echo Starting Media Organizer v2 (%CFG%)...
"%PY%" -m media_organizer_v2 ui --config "%CFG%" --port 8010%EXTRA%
if errorlevel 1 (
    echo.
    echo [ERROR] Media Organizer v2 exited with an error.
    pause
    exit /b 1
)
pause
