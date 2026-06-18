"""
Archivado de imágenes SLC ya consumidas y respaldo a otro disco.

Motivación: el disco D: no tiene capacidad para las ~505 imágenes SLC
(~7.5 GB c/u). Para poder avanzar hay que ir liberando espacio moviendo las
imágenes que ya no se necesitan.

Regla de seguridad: una imagen se archiva SOLO cuando TODOS sus pares están
INGERIDOS. Así respeta automáticamente `ENLACES_POR_IMAGEN` (con 1 enlace son 2
pares; con 2 enlaces, ~4) y nunca quita una imagen que un par pendiente todavía
necesita. Se MUEVE (no se borra) a `cfg.PROCESADOS_DIR` y se actualiza su ruta en
el catálogo, de modo que si el disco externo sigue conectado el pipeline puede
leerla desde ahí sin restaurar nada.

Flujo de dos pasos (lo que eligió el usuario):
  1) Archivar  : D:/data/raw  →  D:/data/procesados   (instantáneo, mismo disco)
  2) Respaldar : D:/data/procesados  →  disco externo  (robocopy; con --mover
                 libera el espacio de D: al borrar el origen tras copiar)

Uso:
    python -m flujo.archivar --archivar                 # mover consumidas a procesados
    python -m flujo.archivar --respaldar E:\\respaldo     # copiar procesados → externo
    python -m flujo.archivar --respaldar E:\\respaldo --mover   # MOVER (libera D:)
    python -m flujo.archivar --archivar --dry-run        # ver qué se movería

El archivado también ocurre solo tras cada par si
`cfg.ARCHIVAR_IMAGENES_USADAS = True` (lo llama el orquestador).
"""

from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from . import catalogo, configuracion as cfg

log = logging.getLogger(__name__)

# Imágenes con ≥1 par y TODOS sus pares en INGERIDO.
_SQL_ARCHIVABLES = """
SELECT i.fecha, i.ruta FROM imagenes i
WHERE EXISTS (SELECT 1 FROM pares p
              WHERE p.fecha_m = i.fecha OR p.fecha_s = i.fecha)
  AND NOT EXISTS (SELECT 1 FROM pares p
                  WHERE (p.fecha_m = i.fecha OR p.fecha_s = i.fecha)
                    AND p.estado != 'INGERIDO')
ORDER BY i.fecha
"""


def _en_raw(ruta: Path) -> bool:
    try:
        return ruta.parent == cfg.RAW_DIR
    except Exception:                                            # noqa: BLE001
        return False


def archivar_consumidas(con, dry_run: bool = False) -> list[tuple[str, Path]]:
    """
    Mueve a `cfg.PROCESADOS_DIR` las imágenes cuyos pares están todos INGERIDOS y
    que aún viven en RAW_DIR; actualiza su ruta en el catálogo. Best-effort: los
    errores por archivo se registran y no detienen el proceso.
    """
    filas = con.execute(_SQL_ARCHIVABLES).fetchall()
    movidas: list[tuple[str, Path]] = []
    if not dry_run:
        cfg.PROCESADOS_DIR.mkdir(parents=True, exist_ok=True)
    for fecha, ruta_s in filas:
        ruta = Path(ruta_s)
        if not _en_raw(ruta) or not ruta.exists():
            continue                       # ya archivada o ausente
        dest = cfg.PROCESADOS_DIR / ruta.name
        if dry_run:
            movidas.append((fecha, dest))
            continue
        try:
            shutil.move(str(ruta), str(dest))
        except OSError as exc:
            log.warning("No se pudo archivar %s: %s", ruta.name, exc)
            continue
        con.execute("UPDATE imagenes SET ruta=? WHERE fecha=?",
                    (str(dest), fecha))
        movidas.append((fecha, dest))
        log.info("Archivada %s → %s", ruta.name, cfg.PROCESADOS_DIR)
    if not dry_run:
        con.commit()
    return movidas


def respaldar(con, destino: Path, mover: bool = False,
              dry_run: bool = False) -> dict:
    """
    Copia (o MUEVE, con `mover`) `cfg.PROCESADOS_DIR` al disco externo `destino`
    con robocopy (reanudable). Con `mover` (robocopy /MOV) se borra el origen
    tras copiar, liberando el espacio de D:, y se actualiza la ruta de esas
    imágenes en el catálogo al destino externo.
    """
    origen = cfg.PROCESADOS_DIR
    if not origen.exists() or not any(origen.iterdir()):
        log.info("Nada que respaldar: %s está vacío o no existe.", origen)
        return {"copiados": 0, "movidos": mover, "destino": str(destino)}
    destino.mkdir(parents=True, exist_ok=True)
    flags = ["/E", "/Z", "/R:2", "/W:5", "/NFL", "/NDL", "/NP"]
    if mover:
        flags.append("/MOV")               # mover archivos (borra origen)
    if dry_run:
        flags.append("/L")                 # solo listar
    cmd = ["robocopy", str(origen), str(destino), *flags]
    log.info("Respaldo%s: %s → %s", " (MOVER)" if mover else "", origen, destino)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        log.error("No se encontró 'robocopy' (¿no es Windows?).")
        return {"error": "robocopy no disponible"}
    # robocopy: códigos < 8 son éxito (0=sin cambios, 1=copiados, etc.)
    ok = res.returncode < 8
    if not ok:
        log.error("robocopy devolvió código %d:\n%s",
                  res.returncode, res.stdout[-800:])
        return {"error": f"robocopy código {res.returncode}"}

    if mover and not dry_run:
        # actualizar el catálogo: las imágenes que estaban en procesados ahora
        # viven en el disco externo.
        n = 0
        for fecha, ruta_s in con.execute("SELECT fecha, ruta FROM imagenes"):
            p = Path(ruta_s)
            if p.parent == origen and (destino / p.name).exists():
                con.execute("UPDATE imagenes SET ruta=? WHERE fecha=?",
                            (str(destino / p.name), fecha))
                n += 1
        con.commit()
        log.info("Catálogo actualizado: %d imágenes ahora en %s", n, destino)
    return {"ok": True, "movidos": mover, "destino": str(destino),
            "salida": res.stdout[-400:]}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--archivar", action="store_true",
                   help="mover a procesados las imágenes con todos sus pares ingeridos")
    p.add_argument("--respaldar", type=Path, metavar="DESTINO",
                   help="copiar procesados al disco externo DESTINO (robocopy)")
    p.add_argument("--mover", action="store_true",
                   help="con --respaldar: MUEVE (libera el espacio de D:)")
    p.add_argument("--dry-run", action="store_true",
                   help="mostrar qué se haría sin tocar archivos")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
    if not (args.archivar or args.respaldar):
        p.error("indica --archivar y/o --respaldar DESTINO")

    con = catalogo.conectar()
    if args.archivar:
        mov = archivar_consumidas(con, args.dry_run)
        gb = 0.0
        for _f, d in mov:
            try:
                gb += (d if d.exists() else cfg.RAW_DIR / d.name).stat().st_size / 1024**3
            except OSError:
                pass
        verbo = "Se archivarían" if args.dry_run else "Archivadas"
        print(f"{verbo} {len(mov)} imágenes (~{gb:.0f} GB) → {cfg.PROCESADOS_DIR}")
    if args.respaldar:
        r = respaldar(con, args.respaldar, args.mover, args.dry_run)
        print(f"Respaldo: {r}")


if __name__ == "__main__":
    main()
