"""
Autodiagnóstico de "carta/frame incorrecto" + búsqueda de la carta correcta.

Cuando un par falla porque una imagen no cubre el AOI en el sub-swath
configurado (error "Ningún burst de … cubre el AOI"), esta rutina:

  1. Confirma que es el error de cobertura documentado (no otra cosa).
  2. Mide qué porcentaje del AOI cubre realmente esa imagen (IW1/IW2/IW3).
  3. **Busca en línea (ASF) la carta correcta** que SÍ intersecta el Valle de
     Toluca en esa misma fecha (el "fix" hallado: mismo track 41, Frame 525).
  4. Lo **reporta en un log de auditoría** (`auditoria_cartas.log`) y lo añade,
     sin duplicar, a la lista de re-descarga `redescargar_frame525.csv`.

Es **best-effort**: nunca lanza ni cambia el control del pipeline (el par sigue
yendo a ERROR porque no puede procesarse sin la imagen correcta), solo deja un
rastro automático para auditoría y reparación. Solo usa la stdlib (urllib).
"""

from __future__ import annotations

import csv
import datetime as _dt
import logging
import re
import urllib.parse
import urllib.request
from pathlib import Path

from .. import configuracion as cfg

log = logging.getLogger(__name__)

AUDIT_LOG = cfg.BASE_DIR / "auditoria_cartas.log"
REDESCARGA_CSV = Path(__file__).with_name("redescargar_frame525.csv")
_ASF_API = "https://api.daac.asf.alaska.edu/services/search/param"


def es_error_de_cobertura(exc: BaseException) -> bool:
    """¿La excepción es el error documentado de frame/slice incorrecto?"""
    return isinstance(exc, ValueError) and "cubre el AOI" in str(exc)


def _fecha_de_zip(zip_slc: Path) -> str | None:
    m = re.search(r"_(\d{8})T\d{6}_", zip_slc.name)
    return m.group(1) if m else None


def _cobertura_iw(zip_slc: Path) -> float:
    """% del AOI que cubre el sub-swath configurado en esta imagen (NaN si falla)."""
    try:
        from ..identificar_bursts import analizar_zip
        area_aoi = (cfg.LAT_MAX - cfg.LAT_MIN) * (cfg.LON_MAX - cfg.LON_MIN)
        cov = analizar_zip(zip_slc)
        return 100.0 * cov.get(cfg.SUBSWATH, ([], 0.0))[1] / area_aoi
    except Exception:                                            # noqa: BLE001
        return float("nan")


def _col(fila: dict, *claves: str) -> str | None:
    """Busca un valor por subcadena de nombre de columna (robusto al header)."""
    for k, v in fila.items():
        kl = k.lower().strip()
        if any(c in kl for c in claves):
            return v
    return None


def buscar_carta_correcta(fecha_yyyymmdd: str, timeout: int = 30) -> dict | None:
    """
    Consulta el catálogo de ASF por el granule SLC IW que **intersecta el centro
    del AOI** en esa fecha (la carta correcta). Devuelve
    {'granule', 'path', 'frame'} o None si no hay internet / no se encuentra.
    """
    lon = (cfg.LON_MIN + cfg.LON_MAX) / 2.0
    lat = (cfg.LAT_MIN + cfg.LAT_MAX) / 2.0
    d = _dt.datetime.strptime(fecha_yyyymmdd, "%Y%m%d")
    params = {
        "platform": "SENTINEL-1",
        "intersectsWith": f"POINT({lon} {lat})",
        "start": d.strftime("%Y-%m-%dT00:00:00Z"),
        "end": d.strftime("%Y-%m-%dT23:59:59Z"),
        "processingLevel": "SLC",
        "beamMode": "IW",
        "output": "CSV",
    }
    url = _ASF_API + "?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Toluca-InSAR"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
    except Exception as exc:                                     # noqa: BLE001
        log.warning("Diagnóstico de carta: no se pudo consultar ASF (%s)", exc)
        return None
    for fila in csv.DictReader(txt.splitlines()):
        granule = _col(fila, "granule name", "granule")
        if granule and "_SLC_" in granule:
            return {"granule": granule,
                    "path": _col(fila, "path") or "?",
                    "frame": _col(fila, "frame") or "?"}
    return None


def _registrar_audit(par_id: str, fecha: str | None, zip_slc: Path,
                     iw_pct: float, carta: dict | None) -> None:
    AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
    ts = _dt.datetime.now().isoformat(timespec="seconds")
    estado = "FIX_HALLADO" if carta else "FIX_NO_HALLADO"
    linea = (
        f"{ts}\tFRAME_INCORRECTO\tpar={par_id}\tfecha={fecha}\t"
        f"archivo_malo={zip_slc.name}\t{cfg.SUBSWATH}={iw_pct:.0f}%\t"
        f"carta_correcta={(carta or {}).get('granule', '-')}\t"
        f"path={(carta or {}).get('path', '-')}\t"
        f"frame={(carta or {}).get('frame', '-')}\t{estado}\n"
    )
    with open(AUDIT_LOG, "a", encoding="utf-8") as f:
        f.write(linea)


def _anexar_redescarga(fecha: str, zip_slc: Path, carta: dict) -> None:
    existentes = set()
    nuevo = not REDESCARGA_CSV.exists()
    if not nuevo:
        try:
            with open(REDESCARGA_CSV, encoding="utf-8") as f:
                existentes = {r.get("fecha") for r in csv.DictReader(f)}
        except OSError:
            pass
    if fecha in existentes:
        return
    with open(REDESCARGA_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if nuevo:
            w.writerow(["fecha", "archivo_en_disco_INCORRECTO",
                        "granule_CORRECTO_frame525_path41", "accion"])
        w.writerow([fecha, zip_slc.name, carta["granule"],
                    "borrar el incorrecto y descargar el correcto"])


def diagnosticar_y_registrar(par_id: str, zip_slc: Path,
                             exc: BaseException) -> dict | None:
    """
    Punto de entrada llamado por el procesador cuando un par falla. Si el fallo
    es por cobertura (frame incorrecto), busca la carta correcta y lo registra
    para auditoría. Best-effort: devuelve el diagnóstico o None, nunca lanza.
    """
    try:
        if not es_error_de_cobertura(exc):
            return None
        fecha = _fecha_de_zip(zip_slc)
        iw_pct = _cobertura_iw(zip_slc)
        carta = buscar_carta_correcta(fecha) if fecha else None
        _registrar_audit(par_id, fecha, zip_slc, iw_pct, carta)
        if carta:
            if fecha:
                _anexar_redescarga(fecha, zip_slc, carta)
            log.warning(
                "AUTODIAGNÓSTICO: %s no cubre el AOI (%s=%.0f%%). Carta correcta "
                "en ASF: %s (Path %s, Frame %s). Registrado en %s y en %s.",
                zip_slc.name, cfg.SUBSWATH, iw_pct, carta["granule"],
                carta["path"], carta["frame"], AUDIT_LOG.name,
                REDESCARGA_CSV.name)
            # Autorreparación (si está activada en configuración).
            if fecha and getattr(cfg, "AUTODIAGNOSTICO_REPARA", False):
                from . import reparar_frames
                rep = reparar_frames.reparar_fecha(
                    fecha, carta["granule"], zip_slc,
                    descargar=getattr(cfg, "AUTODIAGNOSTICO_DESCARGA", False))
                log.warning("AUTO-REPARACIÓN de %s: %s "
                            "(se completará al reprocesar con --reintentar).",
                            fecha, rep.get("estado"))
        else:
            log.warning(
                "AUTODIAGNÓSTICO: %s no cubre el AOI (%s=%.0f%%). No se halló la "
                "carta correcta en ASF (¿sin internet?). Registrado en %s.",
                zip_slc.name, cfg.SUBSWATH, iw_pct, AUDIT_LOG.name)
        return {"fecha": fecha, "iw_pct": iw_pct, "carta": carta}
    except Exception as e:                                       # noqa: BLE001
        log.debug("Autodiagnóstico de carta falló en silencio: %s", e)
        return None
