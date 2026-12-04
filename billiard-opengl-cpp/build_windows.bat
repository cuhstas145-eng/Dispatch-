@echo off
cmake -S . -B build
if errorlevel 1 pause & exit /b 1
cmake --build build --config Release
if errorlevel 1 pause & exit /b 1
echo Build finished. Run build\Release\billiards.exe
pause
