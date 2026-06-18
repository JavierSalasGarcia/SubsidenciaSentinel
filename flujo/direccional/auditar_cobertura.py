"""
Auditoría de cobertura del AOI por imagen — detecta "frames equivocados".

Recorre TODAS las imágenes registradas en el catálogo (RAW_DIR) y, leyendo solo
los XML de anotación (rápido, no descomprime la imagen), calcula qué porcentaje
del Valle de Toluca cubre cada sub-swath. Marca como problemáticas las imágenes
cuyo IW1 no alcanza el AOI (slice/frame equivocado descargado), que son las que
hacen fallar pares con "Ningún burst de IW1 cubre el AOI".

Genera/actualiza un CSV con el inventario, de modo que el archivo de "fechas
malas" se va construyendo solo a medida que se descargan más imágenes.

Uso:
    python -m flujo.direccional.auditar_cobertura
    python -m flujo.direccional.auditar_cobertura --umbral 50 --salida ruta.csv

Python puro: zipfile + xml.etree + el módulo identificar_bursts. Sin internet.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import zipfile
from pathlib import Path

from .. import catalogo, configuracion as cfg
from ..identificar_bursts import analizar_zip

_AREA_AOI = (cfg.LAT_MAX - cfg.LAT_MIN) * (cfg.LON_MAX - cfg.LON_MIN)


def _manifest_orbita(zp: Path) -> tuple[str, str]:
    """(órbita relativa, dirección de paso) leídas del manifest.safe."""
    try:
        with zipfile.ZipFile(zp) as z:
            nm = next(n for n in z.namelist() if n.endswith("manifest.safe"))
            t = z.read(nm).decode("utf-8", "replace")
        orb = re.search(r"relativeOrbitNumber[^>]*>(\d+)", t)
        pas = re.search(r"pass>(\w+)<", t)
        return (orb.group(1) if orb else "?"), (pas.group(1) if pas else "?")
    except Exception:
        return "?", "?"


def auditar(umbral_iw1: float = 50.0, salida: Path | None = None) -> dict:
    salida = salida or (cfg.SALIDA_DIR / "cobertura_imagenes.csv")
    con = catalogo.conectar()
    catalogo.escanear_raw(con)
    imgs = list(con.execute("SELECT fecha, ruta FROM imagenes ORDER BY fecha"))

    filas, malas, ilegibles = [], [], []
    for i, (fecha, ruta) in enumerate(imgs, 1):
        ruta = Path(ruta)
        try:
            cov = analizar_zip(ruta)
            iw = {sw: 100.0 * cov.get(sw, ([], 0.0))[1] / _AREA_AOI
                  for sw in ("IW1", "IW2", "IW3")}
            orb, pas = _manifest_orbita(ruta)
            estado = "OK" if iw["IW1"] >= umbral_iw1 else "FRAME_INCORRECTO"
            if estado != "OK":
                malas.append(fecha)
        except Exception as exc:                       # noqa: BLE001
            iw = {"IW1": float("nan"), "IW2": float("nan"), "IW3": float("nan")}
            orb = pas = "?"
            estado = "ILEGIBLE"
            ilegibles.append(fecha)
        filas.append({
            "fecha": fecha, "archivo": ruta.name,
            "orbita_rel": orb, "pass": pas,
            "iw1_pct": round(iw["IW1"], 1), "iw2_pct": round(iw["IW2"], 1),
            "iw3_pct": round(iw["IW3"], 1), "estado": estado,
        })
        print(f"\r  {i}/{len(imgs)} imágenes auditadas…", end="", flush=True)
    print()

    salida.parent.mkdir(parents=True, exist_ok=True)
    with open(salida, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(filas[0].keys()) if filas else
                           ["fecha", "archivo", "orbita_rel", "pass",
                            "iw1_pct", "iw2_pct", "iw3_pct", "estado"])
        w.writeheader()
        w.writerows(filas)

    print(f"\nImágenes auditadas : {len(filas)}")
    print(f"FRAME_INCORRECTO   : {len(malas)}  (IW1 < {umbral_iw1:.0f}% del AOI)")
    print(f"ILEGIBLES          : {len(ilegibles)}  (zip dañado/incompleto)")
    if malas:
        print("Fechas problemáticas:")
        for fch in malas:
            print(f"   {fch}")
    print(f"\nInventario CSV: {salida}")
    return {"total": len(filas), "malas": malas, "ilegibles": ilegibles,
            "salida": str(salida)}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--umbral", type=float, default=50.0,
                   help="IW1%% mínimo del AOI para considerar la imagen OK")
    p.add_argument("--salida", type=Path, default=None)
    args = p.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
    auditar(args.umbral, args.salida)


if __name__ == "__main__":
    main()
