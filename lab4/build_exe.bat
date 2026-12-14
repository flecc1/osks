@echo off
cd /d "%~dp0"
python -m pip install pyserial==3.5 pyinstaller || exit /b 1
python -m PyInstaller --onefile --windowed --clean --noconfirm --name SerialLink_LR4 main_lr4.py || exit /b 1
echo Built dist\SerialLink_LR4.exe
