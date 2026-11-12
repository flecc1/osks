@echo off
rem Build SerialLink_LR3.exe (run on a Windows PC with Python installed)
cd /d "%~dp0"
python -m pip install pyserial pyinstaller
python -m PyInstaller --onefile --windowed --clean --name SerialLink_LR3 main_lr3.py
echo.
echo Done: dist\SerialLink_LR3.exe
pause
