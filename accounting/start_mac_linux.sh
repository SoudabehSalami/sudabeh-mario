#!/usr/bin/env bash
# Mac / Linux launcher.  Usage: ./start_mac_linux.sh        (real data)
#                                ./start_mac_linux.sh demo   (sample data)
cd "$(dirname "$0")"
command -v python3 >/dev/null || { echo "Install Python 3 from https://www.python.org/downloads/"; exit 1; }
[ -d .venv ] || { echo "First run: preparing..."; python3 -m venv .venv; }
. .venv/bin/activate
python -m pip install -q --disable-pip-version-check -r requirements.txt || { echo "Installing requirements failed"; exit 1; }
if [ "$1" = "demo" ]; then
  export HESAB_DB=data/demo.db
  [ -f data/demo.db ] || python seed_demo.py
fi
( sleep 4; (open http://127.0.0.1:5000 || xdg-open http://127.0.0.1:5000) >/dev/null 2>&1 ) &
echo "Hesabyar: http://127.0.0.1:5000  (user: admin  password: admin) - press Ctrl+C to stop"
python run.py
