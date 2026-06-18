"""
Escritor mínimo de GeoTIFF (un ráster float32, EPSG:4326) en Python puro
(solo stdlib + numpy). Suficiente para exportar mapas de subsidencia como
mapa de bits georreferenciado, listo para visualizar e interpolar en
QGIS/ArcGIS sin GDAL.

Escribe un TIFF little-endian, una banda, IEEE float32, sin compresión, con
los tags GeoTIFF necesarios para coordenadas geográficas WGS-84 y el tag
GDAL_NODATA para que los huecos se traten como "sin dato".
"""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np


def escribir_geotiff(
    ruta: Path,
    arr: np.ndarray,
    lon_oeste_centro: float,
    lat_norte_centro: float,
    paso_lon: float,
    paso_lat: float,
    nodata: float = -9999.0,
) -> Path:
    """
    Escribe `arr` (ny, nx, float, fila 0 = norte) como GeoTIFF EPSG:4326.

    lon_oeste_centro / lat_norte_centro: centro del píxel (0,0).
    paso_lon / paso_lat: tamaño de píxel en grados (positivos).
    Los NaN se escriben como `nodata`.
    """
    ruta = ruta.with_suffix(".tif")
    arr = np.ascontiguousarray(arr, dtype="<f4")
    ny, nx = arr.shape
    datos = np.where(np.isfinite(arr), arr, np.float32(nodata)).astype("<f4")
    pixel_bytes = ny * nx * 4

    # Esquina superior-izquierda del píxel (0,0) (convención PixelIsArea)
    ulx = lon_oeste_centro - paso_lon / 2.0
    uly = lat_norte_centro + paso_lat / 2.0

    # --- bloques de datos externos a la IFD --------------------------------
    pixel_scale = struct.pack("<3d", paso_lon, paso_lat, 0.0)
    tiepoint = struct.pack("<6d", 0, 0, 0, ulx, uly, 0.0)
    # GeoKeyDirectory: cabecera (1,1,0,nkeys) + claves de 4 shorts
    geokeys = struct.pack(
        "<20H",
        1, 1, 0, 4,                 # versión, revisión, menor, nº de claves
        1024, 0, 1, 2,              # GTModelType = 2 (geográfico)
        1025, 0, 1, 1,              # GTRasterType = 1 (PixelIsArea)
        2048, 0, 1, 4326,          # GeographicType = WGS-84
        2054, 0, 1, 9102,          # GeogAngularUnits = grados
    )
    nd_txt = (str(int(nodata)) if float(nodata).is_integer()
              else repr(nodata)).encode("ascii") + b"\x00"
    if len(nd_txt) % 2:
        nd_txt += b"\x00"

    # --- distribución de offsets -------------------------------------------
    n_tags = 15
    ifd_offset = 8
    ifd_size = 2 + n_tags * 12 + 4
    off = ifd_offset + ifd_size
    ps_off = off;  off += len(pixel_scale)
    tp_off = off;  off += len(tiepoint)
    gk_off = off;  off += len(geokeys)
    nd_off = off;  off += len(nd_txt)
    pix_off = off

    def entrada(tag: int, tipo: int, count: int, valor: int) -> bytes:
        # tipo: 3=SHORT, 4=LONG, 12=DOUBLE, 2=ASCII. SHORT count<=1 va inline.
        campo = struct.pack("<HH", valor, 0) if tipo == 3 else struct.pack("<I", valor)
        return struct.pack("<HHI", tag, tipo, count) + campo

    entradas = b"".join([
        entrada(256, 4, 1, nx),          # ImageWidth
        entrada(257, 4, 1, ny),          # ImageLength
        entrada(258, 3, 1, 32),          # BitsPerSample
        entrada(259, 3, 1, 1),           # Compression = none
        entrada(262, 3, 1, 1),           # Photometric = BlackIsZero
        entrada(273, 4, 1, pix_off),     # StripOffsets
        entrada(277, 3, 1, 1),           # SamplesPerPixel
        entrada(278, 4, 1, ny),          # RowsPerStrip (una sola tira)
        entrada(279, 4, 1, pixel_bytes), # StripByteCounts
        entrada(284, 3, 1, 1),           # PlanarConfiguration
        entrada(339, 3, 1, 3),           # SampleFormat = IEEE float
        entrada(33550, 12, 3, ps_off),   # ModelPixelScaleTag
        entrada(33922, 12, 6, tp_off),   # ModelTiepointTag
        entrada(34735, 3, 20, gk_off),   # GeoKeyDirectoryTag
        entrada(42113, 2, len(nd_txt), nd_off),  # GDAL_NODATA
    ])
    ifd = struct.pack("<H", n_tags) + entradas + struct.pack("<I", 0)
    cabecera = b"II" + struct.pack("<HI", 42, ifd_offset)

    with open(ruta, "wb") as f:
        f.write(cabecera)
        f.write(ifd)
        f.write(pixel_scale)
        f.write(tiepoint)
        f.write(geokeys)
        f.write(nd_txt)
        f.write(datos.tobytes())
    return ruta
