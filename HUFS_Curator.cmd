@echo off
chcp 65001 >nul
setlocal
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

pushd "%~dp0" || exit /b 1

:: 한글/비영문 경로 확인
powershell -NoProfile -Command "if ('%~dp0' -match '[^\x00-\x7F]') { exit 1 } else { exit 0 }" >nul 2>nul
if errorlevel 1 (
    echo [주의] 현재 폴더 경로에 한글 또는 특수문자가 포함되어 있습니다:
    echo        %~dp0
    echo        실행 중 오류가 나면 C:\HUFS_Curator 같은 영문 경로로 폴더를 옮겨 실행해 주세요.
    echo.
)

if exist ".venv\Scripts\python.exe" goto install
where py >nul 2>nul
if errorlevel 1 (
    python -m venv .venv
) else (
    py -3 -m venv .venv
)
if errorlevel 1 goto failed

:install
if exist ".venv\hufs-ready-onnx" goto run
echo [최초 1회] 필요한 파이썬 패키지를 설치 중입니다...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
type nul > ".venv\hufs-ready-onnx"

:run
if /i "%~1"=="--console" (
    ".venv\Scripts\python.exe" local_app.py
    if errorlevel 1 goto failed
    popd
    exit /b 0
)

if exist ".venv\Scripts\pythonw.exe" (
    start "" /D "%~dp0" ".venv\Scripts\pythonw.exe" local_app.py
    popd
    exit /b 0
)

".venv\Scripts\python.exe" local_app.py
if errorlevel 1 goto failed
popd
exit /b 0

:failed
echo Startup failed. See the message above.
pause
popd
exit /b 1
