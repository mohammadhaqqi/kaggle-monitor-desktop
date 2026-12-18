@echo off
rem Refresh the Kaggle monitor every 10 minutes, serve it on port 8765 for the phone
rem (through `tailscale serve`), and open it in the browser.
rem Python 3.11 has kaggle 2.x (token login); the "python" on PATH is 3.10 with an old kaggle.
py -3.11 "%~dp0kaggle_monitor.py" --watch 10 --serve 8765 --open
