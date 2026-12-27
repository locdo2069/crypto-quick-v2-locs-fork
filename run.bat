@echo off
rem Crypto Quick v2 (paper). Results go to the data folder; stop with Ctrl+C or by creating data\STOP.
cd /d "%~dp0"
if not exist data mkdir data
for /f "usebackq eol=# tokens=1* delims==" %%a in ("settings.env") do set "%%a=%%b"
set "PYTHONPATH=%~dp0src"
if exist data\STOP del data\STOP
cd data
if exist "..\.venv\Scripts\python.exe" ("..\.venv\Scripts\python.exe" -m kbot.v2bal) else (python -m kbot.v2bal)
cd ..
