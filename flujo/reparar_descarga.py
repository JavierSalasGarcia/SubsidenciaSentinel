"""
Verificación de integridad y re-descarga de imágenes SLC corruptas.

Reutiliza el descargador del proyecto (download_sentinel1_orbit41.py) para
volver a bajar una imagen cuyo .zip esté dañado, sin tocar el resto de la
serie. Se usa al reparar pares en ERROR: muchos fallos de SNAP se deben a un
.zip incompleto/corrupto, y re-descargarlo resuelve el problema.

Filosofía: NUNCA re-descargar a ciegas (un SLC pesa ~7.5 GB). Primero se
verifica la integridad con zipfile.testzip (Python puro, ~segundos); solo si
está corrupto se borra y se vuelve a bajar.
"""

from __future__ import annotations

import csv
import importlib
import logging
import sys
import zipfile
from pathlib import Path

from . import configuracion as cfg

log = logging.getLogger(__name__)

HISTORIAL = Path("D:/Toluca/downloaded_history.txt")
CSV_CATALOGO = Path("D:/Toluca/descargas.csv")


def integridad_zip(zip_path: Path) -> bool:
    """True si el .zip existe, tiene tamaño plausible y pasa el test de CRC."""
    try:
        if not zip_path.exists() or zip_path.stat().st_size < 1_000_000_000:
            return False
        with zipfile.ZipFile(zip_path) as zf:
            return zf.testzip() is None
    except Exception:                                         # noqa: BLE001
        return False


def _importar_descargador():
    """Importa download_sentinel1_orbit41.py (en la raíz del proyecto)."""
    raiz = Path(__file__).resolve().parent.parent
    if str(raiz) not in sys.path:
        sys.path.insert(0, str(raiz))
    return importlib.import_module("download_sentinel1_orbit41")


def _buscar_producto(fecha: str) -> tuple[str, str] | None:
    """
    Busca en descargas.csv el producto (órbita 41) cuya fecha de adquisición
    coincide. Devuelve (product_id, nombre_sin_extension) o None.
    """
    if not CSV_CATALOGO.exists():
        return None
    with open(CSV_CATALOGO, encoding="utf-8") as f:
        for fila in csv.DictReader(f):
            if fila.get("Relative_Orbit") != "41":
                continue
            nombre = fila["Filename"].replace(".SAFE", "")
            if f"_{fecha}T" in nombre:
                return fila["Product_ID"], nombre
    return None


def _quitar_de_historial(nombre: str) -> None:
    """Elimina la entrada del historial para que el descargador la re-baje."""
    if not HISTORIAL.exists():
        return
    lineas = [l for l in HISTORIAL.read_text(encoding="utf-8").splitlines()
              if l.strip() and l.strip() != nombre]
    HISTORIAL.write_text("\n".join(lineas) + ("\n" if lineas else ""),
                         encoding="utf-8")


def redescargar(fecha: str) -> bool:
    """
    Borra la copia local de la imagen de `fecha` y la vuelve a descargar con
    el descargador del proyecto. Devuelve True si la nueva copia es íntegra.
    """
    prod = _buscar_producto(fecha)
    if prod is None:
        log.error("No se encontró la imagen de %s en %s (órbita 41).",
                  fecha, CSV_CATALOGO.name)
        return False
    pid, nombre = prod
    zip_path = cfg.RAW_DIR / f"{nombre}.zip"

    log.info("Re-descargando imagen %s (%s)…", fecha, nombre)
    if zip_path.exists():
        zip_path.unlink()
    _quitar_de_historial(nombre)

    try:
        dl = _importar_descargador()
        token = {"token": dl.get_token(dl.EMAIL, dl.PASSWORD)}
        ok = dl.download_product(pid, nombre, token)
    except Exception as exc:                                  # noqa: BLE001
        log.error("Falló la re-descarga de %s: %s", fecha, exc)
        return False

    if ok:
        log.info("Imagen %s re-descargada e íntegra.", fecha)
    else:
        log.error("La re-descarga de %s no produjo un .zip íntegro.", fecha)
    return ok


def reparar_imagenes_de_par(con, par_id: str, fecha_m: str, fecha_s: str,
                            forzar: bool = False) -> str:
    """
    Verifica (y re-descarga si hace falta) las dos imágenes de un par en ERROR.
    Devuelve un diagnóstico: 'reparado' | 'integras' | 'fallo'.
    """
    estado = "integras"
    for fecha in (fecha_m, fecha_s):
        prod = _buscar_producto(fecha)
        nombre = prod[1] if prod else None
        zip_path = cfg.RAW_DIR / f"{nombre}.zip" if nombre else None

        intacta = zip_path is not None and integridad_zip(zip_path)
        if intacta and not forzar:
            log.info("Imagen %s: íntegra.", fecha)
            continue

        if not intacta:
            log.warning("Imagen %s: CORRUPTA o ausente → re-descargando.", fecha)
        else:
            log.info("Imagen %s: íntegra, pero se fuerza re-descarga.", fecha)

        if redescargar(fecha):
            estado = "reparado"
        else:
            return "fallo"
    return estado
