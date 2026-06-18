"""
Catálogo SQLite del flujo: imágenes crudas, pares planificados y su estado.

Estados de un par:
  PENDIENTE  – planificado, sin procesar
  PROCESADO  – gpt+snaphu terminados, .dim final generado
  INGERIDO   – desplazamiento/coherencia escritos en interferogramas.h5
  ERROR      – falló (el mensaje queda registrado); se reintenta con --reintentar
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from . import configuracion as cfg

log = logging.getLogger(__name__)

# Fecha de adquisición dentro del nombre estándar ESA: ..._YYYYMMDDTHHMMSS_...
_RE_FECHA = re.compile(r"_(\d{8})T\d{6}_")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS imagenes (
    fecha   TEXT PRIMARY KEY,          -- YYYYMMDD
    ruta    TEXT NOT NULL,
    tamano  INTEGER
);
CREATE TABLE IF NOT EXISTS pares (
    id          TEXT PRIMARY KEY,      -- YYYYMMDD_YYYYMMDD
    fecha_m     TEXT NOT NULL,
    fecha_s     TEXT NOT NULL,
    dias        INTEGER NOT NULL,
    estado      TEXT NOT NULL DEFAULT 'PENDIENTE',
    ruta_dim    TEXT,
    mediana_ref REAL,
    actualizado TEXT,
    mensaje     TEXT
);
"""


def conectar() -> sqlite3.Connection:
    cfg.SALIDA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(cfg.DB_PATH)
    con.executescript(_SCHEMA)
    return con


def fecha_de_nombre(nombre: str) -> str | None:
    m = _RE_FECHA.search(nombre)
    return m.group(1) if m else None


def _cobertura_subswath(zp: Path) -> float:
    """
    Área del AOI cubierta por el sub-swath configurado (cfg.SUBSWATH) en esta
    imagen; -1.0 si la imagen es ilegible. Solo se usa para DESEMPATAR fechas con
    más de un slice, por lo que su coste (abrir el zip y leer la anotación XML)
    se paga únicamente en esas fechas, no en toda la serie.
    """
    try:
        from . import identificar_bursts
        _bursts, area = identificar_bursts.analizar_zip(zp).get(
            cfg.SUBSWATH, ([], 0.0))
        return float(area)
    except Exception:                                            # noqa: BLE001
        return -1.0


def escanear_raw(con: sqlite3.Connection) -> int:
    """
    Registra en el catálogo las imágenes .zip de RAW_DIR (una por fecha).

    Cuando hay MÁS DE UN slice para la misma fecha —dos frames de la misma pasada
    que intersectan el AOI, lo que ocurre cuando el valle cae sobre el borde
    entre slices— se elige el que **realmente cubre el AOI** en el sub-swath
    configurado, no el que quede último por orden alfabético. Esto evita de raíz
    el bug de "frame incorrecto" (un slice contiguo que solo roza el AOI y hace
    fallar todos sus pares con "Ningún burst de IW1 cubre el AOI").

    El chequeo de cobertura (caro) se hace SOLO en las fechas con slice
    duplicado; las fechas con un único slice se registran directo, sin coste
    extra, así que el escaneo sigue siendo barato en el caso normal.
    """
    # 1) Agrupar los .zip válidos por fecha de adquisición, revisando todas las
    #    carpetas configuradas (D:, C:, disco externo E:…). Las que no existan
    #    o no estén conectadas se omiten silenciosamente.
    raw_dirs = getattr(cfg, "RAW_DIRS", [cfg.RAW_DIR])
    zips_todos: list[Path] = []
    for d in raw_dirs:
        try:
            if d.exists():
                zips_todos.extend(d.glob("S1*_IW_SLC_*.zip"))
        except OSError:
            continue
    candidatos: dict[str, list[tuple[Path, int]]] = {}
    for zp in sorted(zips_todos):
        fecha = fecha_de_nombre(zp.name)
        if not fecha:
            continue
        try:
            tamano = zp.stat().st_size
        except OSError:
            # El descargador puede estar corriendo en paralelo y mover/borrar
            # un .zip entre el glob y el stat: se ignora esta vuelta.
            continue
        # Descartar descargas a medias (un SLC IW completo pesa varios GB).
        if tamano < 1_000_000_000:
            continue
        candidatos.setdefault(fecha, []).append((zp, tamano))

    # 2) Registrar una imagen por fecha, resolviendo duplicados por cobertura.
    n = 0
    for fecha, zips in candidatos.items():
        if len(zips) == 1:
            elegido, tamano = zips[0]
        else:
            # Desempate: el slice que MÁS cubre el AOI en el sub-swath
            # configurado (y, a igualdad, el archivo más grande).
            cobertura = {zp: _cobertura_subswath(zp) for zp, _ in zips}
            elegido, tamano = max(
                zips, key=lambda zt: (cobertura[zt[0]], zt[1]))
            descartados = ", ".join(zp.name for zp, _ in zips if zp is not elegido)
            log.info(
                "Fecha %s con %d slices: se elige %s (cobertura %s del AOI=%.2e); "
                "se ignora(n) %s.",
                fecha, len(zips), elegido.name, cfg.SUBSWATH,
                cobertura[elegido], descartados)
        con.execute(
            "INSERT INTO imagenes(fecha, ruta, tamano) VALUES(?,?,?) "
            "ON CONFLICT(fecha) DO UPDATE SET ruta=excluded.ruta, "
            "tamano=excluded.tamano",
            (fecha, str(elegido), tamano),
        )
        n += 1
    con.commit()
    return n


def sincronizar_fuentes(con: sqlite3.Connection) -> dict:
    """
    Sincroniza el catálogo con TODAS las carpetas fuente (cfg.RAW_DIRS) ANTES de
    planear los pares. Pensada para invocarse al inicio de cada sesión:

      1. escanea las carpetas y registra imágenes nuevas (escanear_raw);
      2. RE-APUNTA las imágenes que cambiaron de carpeta (movidas para liberar u
         ordenar disco): escanear_raw ya actualiza la ruta por fecha, y aquí se
         reconcilian además las rutas muertas buscando el mismo archivo por
         nombre en cualquier fuente;
      3. AVISA de las imágenes del catálogo cuyo archivo ya no está físicamente
         en ninguna fuente (se omitirán al procesar; no se borra la fila).

    Devuelve {'imagenes', 'reapuntadas', 'perdidas'}.
    """
    n_img = escanear_raw(con)            # registra/actualiza por fecha (re-apunta movidas)

    # Índice nombre_de_archivo -> ruta actual, sobre todas las fuentes conectadas.
    raw_dirs = getattr(cfg, "RAW_DIRS", [cfg.RAW_DIR])
    en_disco: dict[str, Path] = {}
    for d in raw_dirs:
        try:
            if d.exists():
                for zp in d.glob("S1*_IW_SLC_*.zip"):
                    en_disco.setdefault(zp.name, zp)
        except OSError:
            continue

    reapuntadas = 0
    perdidas: list[str] = []
    for fecha, ruta in con.execute("SELECT fecha, ruta FROM imagenes").fetchall():
        if ruta and Path(ruta).exists():
            continue                      # ruta viva, nada que hacer
        nombre = Path(ruta).name if ruta else None
        nueva = en_disco.get(nombre) if nombre else None
        if nueva is not None:
            con.execute("UPDATE imagenes SET ruta=?, tamano=? WHERE fecha=?",
                        (str(nueva), nueva.stat().st_size, fecha))
            reapuntadas += 1
        else:
            perdidas.append(fecha)
    con.commit()

    if reapuntadas:
        log.info("Sincronización: %d imágenes re-apuntadas a su carpeta actual.",
                 reapuntadas)
    if perdidas:
        log.warning("Sincronización: %d imágenes del catálogo sin archivo físico "
                    "en ninguna fuente (se omitirán al procesar): %s",
                    len(perdidas), ", ".join(sorted(perdidas)[:10]))
    return {"imagenes": n_img, "reapuntadas": reapuntadas, "perdidas": len(perdidas)}


def planear_pares(con: sqlite3.Connection) -> int:
    """
    Genera la red de pares: cada imagen con las ENLACES_POR_IMAGEN siguientes
    (si la separación temporal no excede PAR_MAX_DIAS). Idempotente.
    """
    fechas = [r[0] for r in con.execute("SELECT fecha FROM imagenes ORDER BY fecha")]
    nuevos = 0
    for i, fm in enumerate(fechas):
        dm = datetime.strptime(fm, "%Y%m%d")
        for k in range(1, cfg.ENLACES_POR_IMAGEN + 1):
            if i + k >= len(fechas):
                break
            fs = fechas[i + k]
            dias = (datetime.strptime(fs, "%Y%m%d") - dm).days
            if dias > cfg.PAR_MAX_DIAS:
                break
            cur = con.execute(
                "INSERT OR IGNORE INTO pares(id, fecha_m, fecha_s, dias) VALUES(?,?,?,?)",
                (f"{fm}_{fs}", fm, fs, dias),
            )
            nuevos += cur.rowcount
    con.commit()
    return nuevos


def pares_por_estado(con: sqlite3.Connection, *estados: str) -> list[sqlite3.Row]:
    con.row_factory = sqlite3.Row
    marca = ",".join("?" * len(estados))
    return list(
        con.execute(
            f"SELECT * FROM pares WHERE estado IN ({marca}) ORDER BY id", estados
        )
    )


def ruta_imagen(con: sqlite3.Connection, fecha: str) -> Path:
    fila = con.execute("SELECT ruta FROM imagenes WHERE fecha=?", (fecha,)).fetchone()
    if fila is None:
        raise FileNotFoundError(f"Imagen con fecha {fecha} no está en el catálogo")
    return Path(fila[0])


def actualizar_par(
    con: sqlite3.Connection,
    par_id: str,
    estado: str,
    ruta_dim: str | None = None,
    mensaje: str | None = None,
    mediana_ref: float | None = None,
) -> None:
    con.execute(
        "UPDATE pares SET estado=?, ruta_dim=COALESCE(?, ruta_dim), "
        "mensaje=?, mediana_ref=COALESCE(?, mediana_ref), actualizado=? WHERE id=?",
        (estado, ruta_dim, mensaje, mediana_ref,
         datetime.now().isoformat(timespec="seconds"), par_id),
    )
    con.commit()


def resumen(con: sqlite3.Connection) -> dict[str, int]:
    return {
        estado: n
        for estado, n in con.execute(
            "SELECT estado, COUNT(*) FROM pares GROUP BY estado"
        )
    }
