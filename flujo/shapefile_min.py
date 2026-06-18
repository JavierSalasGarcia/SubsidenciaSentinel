"""
Escritor mínimo de shapefiles de puntos (SHP + SHX + DBF + PRJ) en Python
puro (solo stdlib + numpy). Suficiente para exportar mapas de subsidencia
consultables en QGIS/ArcGIS sin instalar GDAL ni pyshp.

Referencia de formato: "ESRI Shapefile Technical Description" (julio 1998).
"""

from __future__ import annotations

import struct
from datetime import date
from pathlib import Path

import numpy as np

_WGS84_PRJ = (
    'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",'
    'SPHEROID["WGS_1984",6378137.0,298.257223563]],'
    'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]'
)


def _cabecera_shp(longitud_palabras: int, bbox: tuple[float, float, float, float]) -> bytes:
    """Cabecera de 100 bytes común a .shp y .shx (shape type 1 = Point)."""
    cab = struct.pack(">i", 9994) + b"\x00" * 20    # código + reservados
    cab += struct.pack(">i", longitud_palabras)     # longitud en palabras de 16 bits
    cab += struct.pack("<ii", 1000, 1)              # versión, tipo Point
    cab += struct.pack("<4d", *bbox)                # xmin, ymin, xmax, ymax
    cab += struct.pack("<4d", 0.0, 0.0, 0.0, 0.0)   # zmin/zmax, mmin/mmax
    return cab


def _dbf(ruta: Path, campos: list[tuple[str, int, int]],
         registros: list[list[float]]) -> None:
    """Escribe un .dbf con campos numéricos ('N')."""
    hoy = date.today()
    n_reg = len(registros)
    tam_reg = 1 + sum(c[1] for c in campos)
    tam_cab = 32 + 32 * len(campos) + 1

    with open(ruta, "wb") as f:
        f.write(struct.pack("<B3BIHH20x", 3, hoy.year - 1900, hoy.month, hoy.day,
                            n_reg, tam_cab, tam_reg))
        for nombre, ancho, dec in campos:
            f.write(struct.pack("<11sc4xBB14x",
                                nombre.encode("ascii")[:11], b"N", ancho, dec))
        f.write(b"\x0d")
        for reg in registros:
            f.write(b" ")  # marca de registro no borrado
            for (nombre, ancho, dec), valor in zip(campos, reg):
                txt = f"{valor:>{ancho}.{dec}f}"[:ancho]
                f.write(txt.encode("ascii"))
        f.write(b"\x1a")


def escribir_puntos(
    ruta_shp: Path,
    lons: np.ndarray,
    lats: np.ndarray,
    valores: dict[str, np.ndarray],
    decimales: int = 3,
) -> None:
    """
    Crea <ruta>.shp/.shx/.dbf/.prj con un punto por elemento y un campo
    numérico DBF por cada entrada de `valores` (además de LON y LAT).
    """
    ruta_shp = ruta_shp.with_suffix(".shp")
    n = int(lons.size)
    bbox = (float(lons.min()), float(lats.min()),
            float(lons.max()), float(lats.max())) if n else (0, 0, 0, 0)

    # --- .shp ---------------------------------------------------------------
    # registro de punto: cabecera 8 bytes + contenido 20 bytes (10 palabras)
    long_shp = (100 + n * 28) // 2
    with open(ruta_shp, "wb") as f:
        f.write(_cabecera_shp(long_shp, bbox))
        for i in range(n):
            f.write(struct.pack(">ii", i + 1, 10))
            f.write(struct.pack("<idd", 1, float(lons[i]), float(lats[i])))

    # --- .shx ---------------------------------------------------------------
    with open(ruta_shp.with_suffix(".shx"), "wb") as f:
        f.write(_cabecera_shp((100 + n * 8) // 2, bbox))
        for i in range(n):
            f.write(struct.pack(">ii", (100 + i * 28) // 2, 10))

    # --- .dbf ---------------------------------------------------------------
    campos = [("LON", 12, 6), ("LAT", 11, 6)]
    campos += [(nombre[:11].upper(), 14, decimales) for nombre in valores]
    columnas = [lons, lats] + list(valores.values())
    registros = [[float(col[i]) for col in columnas] for i in range(n)]
    _dbf(ruta_shp.with_suffix(".dbf"), campos, registros)

    # --- .prj ---------------------------------------------------------------
    ruta_shp.with_suffix(".prj").write_text(_WGS84_PRJ, encoding="ascii")
