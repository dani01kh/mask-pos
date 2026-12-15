@echo off
setlocal
if exist "%~dp0MaskPOS.exe" (
    start "" "%~dp0MaskPOS.exe"
    exit /b
)
if exist "%~dp0start_pos.bat" (
    call "%~dp0start_pos.bat"
    exit /b
)
echo MaskPOS.exe is missing. Open the launcher in the installed Mask POS folder.
pause
exit /b 1
