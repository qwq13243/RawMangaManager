@echo off
chcp 65001 >nul
if exist "%~dp0.venv_rocm\Scripts\python.exe" (
    "%~dp0.venv_rocm\Scripts\python.exe" "%~dp0main.py"
) else (
    python "%~dp0main.py"
)
