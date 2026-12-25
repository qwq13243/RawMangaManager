@echo off
chcp 65001 >nul
setlocal
pushd "%~dp0" || exit /b 1
set "CHECK=import PySide6.QtWidgets, bs4, PIL.Image, requests; from core.http import build_session; build_session().close()"
set "PY=%~dp0.venv_rocm\Scripts\python.exe"
set "FLAGS="
if exist "%PY%" (
    "%PY%" -c "%CHECK%" >nul 2>&1 && goto ready
    echo ROCm environment is missing desktop dependencies; checking other interpreters.
)
set "PY=%~dp0.venv\Scripts\python.exe"
if exist "%PY%" (
    "%PY%" -c "%CHECK%" >nul 2>&1 && goto ready
)
set "PY=py"
set "FLAGS=-3"
where py >nul 2>&1 && py -3 -c "%CHECK%" >nul 2>&1 && goto ready
set "PY=python"
set "FLAGS="
python -c "%CHECK%"
if not errorlevel 1 goto ready
echo.
echo Desktop dependencies could not be loaded. Install them into the Python used to run the app:
echo     py -3 -m pip install -r requirements-runtime.txt
echo For ROCm replace "py -3" with .venv_rocm\Scripts\python.exe to keep using that environment.
set "RMM_EXIT=1"
goto finish

:ready
if /i "%~1"=="--check" (
    "%PY%" %FLAGS% -c "import sys; from core.http import build_session; session = build_session(); print(sys.executable); print('TLS:', session.get_adapter('https://').tls_backend); session.close()"
    goto check_done
)
"%PY%" %FLAGS% "%~dp0main.py"
set "RMM_EXIT=%ERRORLEVEL%"
goto finish

:check_done
set "RMM_EXIT=%ERRORLEVEL%"

:finish
if not "%RMM_EXIT%"=="0" if /i not "%~1"=="--console" if /i not "%~1"=="--check" pause
popd
exit /b %RMM_EXIT%
