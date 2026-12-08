@echo off
chcp 65001 >nul
set "ROOT=%~dp0"
set "PY_GPU=%ROOT%.venv_rocm\Scripts\python.exe"
set "PYW_GPU=%ROOT%.venv_rocm\Scripts\pythonw.exe"

if /i "%~1"=="--console" (
    if exist "%PY_GPU%" (
        "%PY_GPU%" "%ROOT%main.py"
    ) else (
        python "%ROOT%main.py"
    )
    goto :eof
)

if exist "%PYW_GPU%" (
    start "" "%PYW_GPU%" "%ROOT%main.py"
) else if exist "%PY_GPU%" (
    start "" "%PY_GPU%" "%ROOT%main.py"
) else (
    where pythonw >nul 2>&1
    if %errorlevel%==0 (
        start "" pythonw "%ROOT%main.py"
    ) else (
        python "%ROOT%main.py"
    )
)
