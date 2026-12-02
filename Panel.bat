@echo off
rem Doble clic para abrir el panel de la practica (tools\panel.py).
rem No hace falta instalar librerias: el tema visual y el USB van en tools\vendor.
cd /d "%~dp0"

rem 1) Lanzador "py" de Python (instalacion normal de python.org)
where py >nul 2>nul && py -3 -c "import tkinter" >nul 2>nul && (
    py -3 tools\panel.py
    goto fin
)
rem 2) "python" en el PATH (si no es el acceso directo vacio de la Microsoft Store)
python -c "import tkinter" >nul 2>nul && (
    python tools\panel.py
    goto fin
)
rem 3) Instalaciones de usuario habituales
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%D\python.exe" (
        "%%D\python.exe" tools\panel.py
        goto fin
    )
)

echo.
echo  No se ha encontrado Python 3 en este ordenador.
echo  Instalalo desde https://www.python.org/downloads/ (marca "Add python.exe to PATH")
echo  y vuelve a hacer doble clic en Panel.bat.
echo.
pause
exit /b 1

:fin
if errorlevel 1 pause
