@echo off
REM Monitoreo continuo: descarga las imagenes nuevas (ultimos 120 dias).
REM ADAPTAR: ruta de python y del repo.
set "PY=python"
set "DIR=%~dp0"
set "LOG=%DIR%monitoreo_descargas.log"
echo ====================== %date% %time% ====================== >> "%LOG%"
"%PY%" "%DIR%actualizar_imagenes.py" --dias-atras 120 >> "%LOG%" 2>&1
