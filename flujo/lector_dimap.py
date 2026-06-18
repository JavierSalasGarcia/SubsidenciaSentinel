"""
Lector de productos BEAM-DIMAP (.dim + .data) en Python puro (numpy + stdlib).

Un producto BEAM-DIMAP consta de un XML (.dim) y una carpeta .data con un
ráster ENVI por banda (<banda>.img + <banda>.hdr). Esto permite leer las
salidas de SNAP sin GDAL ni snappy.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

_DTYPES = {
    "float32": "f4", "float64": "f8",
    "int8": "i1", "int16": "i2", "int32": "i4",
    "uint8": "u1", "uint16": "u2", "uint32": "u4",
}


@dataclass
class Banda:
    nombre: str
    img: Path
    dtype: str = "f4"
    nodata: float | None = None


@dataclass
class ProductoDimap:
    ruta: Path
    ncols: int
    nrows: int
    ulx: float = np.nan      # coordenada X (lon) del centro del píxel (0,0)
    uly: float = np.nan
    xdim: float = np.nan     # paso en X (positivo)
    ydim: float = np.nan     # paso en Y (positivo; las filas van norte→sur)
    epsg: str = ""
    bandas: dict[str, Banda] = field(default_factory=dict)

    def banda_por_clave(self, *claves: str) -> Banda | None:
        """Primera banda cuyo nombre contenga alguna de las claves (sin caso)."""
        for clave in claves:
            for nombre, banda in self.bandas.items():
                if clave.lower() in nombre.lower():
                    return banda
        return None

    def leer(self, banda: Banda, fila0: int = 0, fila1: int | None = None) -> np.ndarray:
        """Lee [fila0:fila1) de una banda como float32 con NaN en nodata."""
        fila1 = self.nrows if fila1 is None else fila1
        orden, dtype = _leer_hdr(banda.img.with_suffix(".hdr"), banda.dtype)
        itemsize = np.dtype(dtype).itemsize
        nfilas = fila1 - fila0
        with open(banda.img, "rb") as f:
            f.seek(fila0 * self.ncols * itemsize)
            datos = np.fromfile(f, dtype=orden + dtype, count=nfilas * self.ncols)
        arr = datos.reshape(nfilas, self.ncols).astype(np.float32)
        if banda.nodata is not None:
            arr[arr == np.float32(banda.nodata)] = np.nan
        return arr


def _leer_hdr(hdr_path: Path, dtype_defecto: str) -> tuple[str, str]:
    """Devuelve (prefijo_orden_bytes, dtype) a partir del .hdr ENVI."""
    orden = ">"  # SNAP escribe big-endian por defecto
    dtype = dtype_defecto
    envi_tipos = {"1": "u1", "2": "i2", "3": "i4", "4": "f4", "5": "f8",
                  "12": "u2", "13": "u4"}
    if hdr_path.exists():
        for linea in hdr_path.read_text(errors="ignore").splitlines():
            clave, _, valor = linea.partition("=")
            clave, valor = clave.strip().lower(), valor.strip()
            if clave == "byte order":
                orden = ">" if valor == "1" else "<"
            elif clave == "data type" and valor in envi_tipos:
                dtype = envi_tipos[valor]
    return orden, dtype


def abrir(dim_path: Path) -> ProductoDimap:
    """Parsea el XML .dim y localiza bandas y georreferenciación."""
    raiz = ET.parse(str(dim_path)).getroot()
    data_dir = dim_path.with_suffix(".data")

    ncols = int(raiz.findtext(".//Raster_Dimensions/NCOLS"))
    nrows = int(raiz.findtext(".//Raster_Dimensions/NROWS"))
    prod = ProductoDimap(ruta=dim_path, ncols=ncols, nrows=nrows)

    # --- bandas -----------------------------------------------------------
    for info in raiz.iter("Spectral_Band_Info"):
        nombre = info.findtext("BAND_NAME", "").strip()
        if not nombre:
            continue
        dtype = _DTYPES.get(info.findtext("DATA_TYPE", "float32").lower(), "f4")
        nodata = None
        if (info.findtext("NO_DATA_VALUE_USED", "false").lower() == "true"
                and info.findtext("NO_DATA_VALUE") is not None):
            nodata = float(info.findtext("NO_DATA_VALUE"))
        img = data_dir / f"{nombre}.img"
        if img.exists():
            prod.bandas[nombre] = Banda(nombre, img, dtype, nodata)

    # --- georreferenciación -----------------------------------------------
    ins = raiz.find(".//Geoposition/Geoposition_Insert")
    if ins is not None:
        prod.ulx = float(ins.findtext("ULXMAP"))
        prod.uly = float(ins.findtext("ULYMAP"))
        prod.xdim = float(ins.findtext("XDIM"))
        prod.ydim = abs(float(ins.findtext("YDIM")))
    else:
        # Transformación afín imagen→modelo: m00 m10 m01 m11 m02 m12
        txt = raiz.findtext(".//IMAGE_TO_MODEL_TRANSFORM")
        if txt:
            a, b, c, d, e, f = (float(v) for v in txt.replace(",", " ").split())
            prod.ulx, prod.uly = e, f
            prod.xdim, prod.ydim = abs(a), abs(d)

    for cs in raiz.iter("Horizontal_CS_Code"):
        prod.epsg = (cs.text or "").replace("EPSG:", "").strip() or prod.epsg
    return prod
