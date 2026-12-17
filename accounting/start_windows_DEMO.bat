@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python is not installed. Install it from https://www.python.org/downloads/
  echo During install, tick "Add python.exe to PATH".
  pause
  exit /b 1
)
if not exist .venv (
  echo First run: preparing... please wait
  python -m venv .venv
)
call .venv\Scripts\activate.bat
python -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
  echo Installing requirements failed. Check your internet connection.
  pause
  exit /b 1
)
set HESAB_DB=data\demo.db
if not exist data\demo.db python seed_demo.py
start "" cmd /c "timeout /t 4 >nul & start http://127.0.0.1:5000"
echo DEMO data. Hesabyar is running at http://127.0.0.1:5000   (user: admin  password: admin)
echo Close this window to stop the program.
python run.py
pause
