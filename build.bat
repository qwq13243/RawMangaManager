@echo off
chcp 65001 >nul
setlocal

pushd "%~dp0"

python -m PyInstaller --noconfirm manga_manager.spec
set result=%ERRORLEVEL%

popd

endlocal & exit /b %result%
