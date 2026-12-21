@echo off
chcp 65001 >nul
rem ============================================================
rem  SVG -> G-code dlya sverlovki na CNC (EasyEDA PCB)
rem  Peretashchite .svg na etot .bat ili zapustite bez argumenta
rem ============================================================
setlocal

if "%~1"=="" (
    python "%~dp0drill_svg.py"
) else (
    python "%~dp0drill_svg.py" "%~1"
)
if errorlevel 1 (
    echo.
    echo [ERROR] Ne udalos zapustit generator G-koda.
)
echo.
pause
