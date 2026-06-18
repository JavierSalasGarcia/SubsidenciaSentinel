"""
Ingesta incremental: vuelca cada par procesado (.dim) al stack consolidado
interferogramas.h5, sobre la rejilla canónica del hipercubo.

Como todos los pares se geocodifican con Terrain-Correction a EPSG:4326,
mismo paso y alineados a la rejilla estándar de SNAP, el encaje entre
productos es un desplazamiento entero de filas/columnas: no hay remuestreo.

Estructura de interferogramas.h5:
  /lat                (ny,)  float64   latitudes (norte → sur)
  /lon                (nx,)  float64   longitudes (oeste → este)
  /pares/<id>/disp    (ny, nx) float32  desplazamiento LOS [m], NaN = sin dato
  /pares/<id>/coh     (ny, nx) uint8    coherencia ×250 (255 = sin dato)
"""

from __future__ import annotations

import logging
from pathlib import Path

import h5py
import numpy as np

from . import configuracion as cfg
from . import lector_dimap

log = logging.getLogger(__name__)

_COH_ESCALA = 250.0
_COH_NODATA = 255


def _crear_rejilla(hf: h5py.File, prod: lector_dimap.ProductoDimap) -> None:
    """Define los ejes lat/lon del stack a partir del primer producto."""
    lats_prod = prod.uly - np.arange(prod.nrows) * prod.ydim
    lons_prod = prod.ulx + np.arange(prod.ncols) * prod.xdim
    sel_lat = (lats_prod >= cfg.LAT_MIN) & (lats_prod <= cfg.LAT_MAX)
    sel_lon = (lons_prod >= cfg.LON_MIN) & (lons_prod <= cfg.LON_MAX)
    if not sel_lat.any() or not sel_lon.any():
        raise ValueError("El primer producto no intersecta el AOI configurado")
    hf.create_dataset("lat", data=lats_prod[sel_lat])
    hf.create_dataset("lon", data=lons_prod[sel_lon])
    hf.attrs["paso_grados"] = cfg.PASO_GRADOS
    hf.attrs["epsg"] = 4326
    log.info("Rejilla canónica creada: %d × %d píxeles",
             int(sel_lat.sum()), int(sel_lon.sum()))


def _offset(valor_rejilla: float, valor_prod: float, paso: float, eje: str) -> int:
    """Desplazamiento entero entre rejillas; valida que estén alineadas."""
    frac = (valor_rejilla - valor_prod) / paso
    ent = int(round(frac))
    if abs(frac - ent) > 0.05:
        raise ValueError(
            f"Rejilla del producto desalineada en {eje} "
            f"(residuo {abs(frac - ent):.3f} píxeles). "
            "¿Se cambió PASO_GRADOS o la versión de SNAP a mitad de proceso?"
        )
    return ent


def ingestar_par(par_id: str, dim_path: Path) -> float:
    """
    Lee el .dim final de un par, lo encaja en la rejilla canónica, le resta la
    mediana de referencia (píxeles coherentes) y lo escribe en STACK_H5.
    Devuelve la mediana restada (trazabilidad).
    """
    prod = lector_dimap.abrir(dim_path)
    b_disp = prod.banda_por_clave("displacement", "disp", "unw")
    if b_disp is None:
        raise ValueError(f"Sin banda de desplazamiento en {dim_path}")
    b_coh = prod.banda_por_clave("coh")

    disp_prod = prod.leer(b_disp)
    coh_prod = prod.leer(b_coh) if b_coh is not None else None
    # Terrain-Correction marca sin-dato con 0.0 exacto en zonas enmascaradas;
    # un desplazamiento de exactamente 0.0 real es despreciable a esta escala.
    disp_prod[disp_prod == 0.0] = np.nan

    cfg.SALIDA_DIR.mkdir(parents=True, exist_ok=True)
    with h5py.File(cfg.STACK_H5, "a") as hf:
        if "lat" not in hf:
            _crear_rejilla(hf, prod)
        lat, lon = hf["lat"][:], hf["lon"][:]
        ny, nx = lat.size, lon.size

        # Encaje por desplazamiento entero (rejillas alineadas por SNAP)
        r0 = _offset(lat[0], prod.uly, -prod.ydim, "lat")   # fila del prod ↔ lat[0]
        c0 = _offset(lon[0], prod.ulx, prod.xdim, "lon")

        disp = np.full((ny, nx), np.nan, dtype=np.float32)
        coh = np.full((ny, nx), np.nan, dtype=np.float32)

        # Intersección rejilla canónica ∩ producto
        pf0, pf1 = max(r0, 0), min(r0 + ny, prod.nrows)
        pc0, pc1 = max(c0, 0), min(c0 + nx, prod.ncols)
        if pf1 <= pf0 or pc1 <= pc0:
            raise ValueError(f"El producto {dim_path.name} no intersecta la rejilla")
        gf0, gc0 = pf0 - r0, pc0 - c0
        disp[gf0:gf0 + (pf1 - pf0), gc0:gc0 + (pc1 - pc0)] = \
            disp_prod[pf0:pf1, pc0:pc1]
        if coh_prod is not None:
            coh[gf0:gf0 + (pf1 - pf0), gc0:gc0 + (pc1 - pc0)] = \
                coh_prod[pf0:pf1, pc0:pc1]
        del disp_prod, coh_prod

        # Referencia espacial: restar la mediana sobre píxeles coherentes
        # (elimina el sesgo orbital/atmosférico constante de cada par)
        ref = coh >= cfg.COH_REFERENCIA if np.isfinite(coh).any() else np.isfinite(disp)
        ref &= np.isfinite(disp)
        mediana = float(np.median(disp[ref])) if ref.any() else 0.0
        disp -= np.float32(mediana)

        grp = hf.require_group("pares")
        if par_id in grp:
            del grp[par_id]
        g = grp.create_group(par_id)
        g.create_dataset(
            "disp", data=disp, compression="gzip", compression_opts=4,
            chunks=(min(cfg.BLOQUE_FILAS, ny), nx),
        )
        coh_u8 = np.where(
            np.isfinite(coh), np.clip(coh * _COH_ESCALA, 0, 250), _COH_NODATA
        ).astype(np.uint8)
        g.create_dataset(
            "coh", data=coh_u8, compression="gzip", compression_opts=4,
            chunks=(min(cfg.BLOQUE_FILAS, ny), nx),
        )
        g.attrs["mediana_referencia_m"] = mediana
        g.attrs["origen"] = dim_path.name

    log.info("Par %s ingerido (mediana de referencia: %+.4f m)", par_id, mediana)
    return mediana


def leer_coh(dset: h5py.Dataset, f0: int, f1: int) -> np.ndarray:
    """Decodifica un bloque de coherencia uint8 a float32 con NaN."""
    bloque = dset[f0:f1, :].astype(np.float32)
    bloque[bloque == _COH_NODATA] = np.nan
    return bloque / _COH_ESCALA
