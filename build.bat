@echo off
rem Builds dist\Ableton Multiplayer.exe (close the app first, Windows locks a running .exe)
cd /d "%~dp0"
python -m PyInstaller --noconfirm --onefile --windowed --name "Ableton Multiplayer" --icon "%~dp0icon.ico" --add-data "%~dp0remote_script;remote_script" --add-data "%~dp0icon.png;." --workpath "%TEMP%\amp_build" --specpath "%TEMP%\amp_build" app.py
