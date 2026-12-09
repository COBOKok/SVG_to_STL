@echo off
chcp 65001 >nul
rem ============================================================
rem  SVG -> STL konverter (EasyEDA PCB)
rem  Peretashchite .svg na etot .bat -> ryadom poyavitsya <imya>.stl
rem ============================================================
setlocal

if "%~1"=="" goto ask
set "SVG=%~1"
goto run

:ask
echo.
echo Peretashchite SVG-fayl v eto okno i nazhmite Enter,
echo libo vvedite polnyy put k .svg
echo.
set /p "SVG=SVG: "
if not defined SVG goto end
set "SVG=%SVG:"=%"

:run
if not exist "%SVG%" (
    echo [ERROR] Fayl ne nayden: "%SVG%"
    goto end
)

for %%F in ("%SVG%") do set "OUT=%%~dpnF.stl"

echo.
echo Konvertaciya: "%SVG%"
echo            -^> "%OUT%"
echo.

python "%~dp0svg2stl.py" "%SVG%" "%OUT%"
if errorlevel 1 (
    echo.
    echo [ERROR] Konvertaciya ne udalas.
    goto end
)

echo.
echo Gotovo: "%OUT%"

:end
echo.
pause
