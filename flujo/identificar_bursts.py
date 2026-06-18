"""
Identifica automáticamente el sub-swath y el rango de bursts que cubren el
AOI (Valle de Toluca) leyendo los XML de anotación dentro de un .zip SLC,
sin abrir SNAP Desktop (zipfile + xml de la stdlib).

Uso:
    python -m flujo.identificar_bursts                  # usa el primer zip del catálogo
    python -m flujo.identificar_bursts D:\\data\\raw\\S1A_..._.zip
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from . import configuracion as cfg


def analizar_zip(ruta_zip: Path) -> dict[str, tuple[list[int], float]]:
    """Por sub-swath: (bursts 1-based que tocan el AOI, área de solape con el AOI)."""
    resultado: dict[str, tuple[list[int], float]] = {}
    with zipfile.ZipFile(ruta_zip) as z:
        anotaciones = [
            n for n in z.namelist()
            if "/annotation/" in n and n.endswith(".xml")
            and "/calibration/" not in n and "/rfi/" not in n
            and f"-{cfg.POLARIZACION.lower()}-" in n
        ]
        if not anotaciones:
            raise FileNotFoundError("No hay XML de anotación VV en el zip")

        for nombre in sorted(anotaciones):
            raiz = ET.fromstring(z.read(nombre))
            swath = raiz.findtext(".//adsHeader/swath")           # IW1/IW2/IW3
            lineas_por_burst = int(raiz.findtext(".//swathTiming/linesPerBurst"))
            n_bursts = int(raiz.find(".//swathTiming/burstList").get("count"))

            # Puntos de la rejilla de geolocalización: (línea, lat, lon)
            puntos = [
                (int(p.findtext("line")), float(p.findtext("latitude")),
                 float(p.findtext("longitude")))
                for p in raiz.iter("geolocationGridPoint")
            ]

            bursts_aoi = []
            bbox = None  # bbox conjunto de los bursts que tocan el AOI
            for b in range(n_bursts):
                l0, l1 = b * lineas_por_burst, (b + 1) * lineas_por_burst
                pts = [(la, lo) for ln, la, lo in puntos if l0 <= ln <= l1]
                if not pts:
                    continue
                lats = [p[0] for p in pts]
                lons = [p[1] for p in pts]
                # ¿el bbox del burst intersecta el AOI?
                if (min(lats) <= cfg.LAT_MAX and max(lats) >= cfg.LAT_MIN
                        and min(lons) <= cfg.LON_MAX and max(lons) >= cfg.LON_MIN):
                    bursts_aoi.append(b + 1)        # 1-based como en SNAP
                    bbox = (
                        min(lats) if bbox is None else min(bbox[0], min(lats)),
                        max(lats) if bbox is None else max(bbox[1], max(lats)),
                        min(lons) if bbox is None else min(bbox[2], min(lons)),
                        max(lons) if bbox is None else max(bbox[3], max(lons)),
                    )
            area = 0.0
            if bbox:
                dlat = min(bbox[1], cfg.LAT_MAX) - max(bbox[0], cfg.LAT_MIN)
                dlon = min(bbox[3], cfg.LON_MAX) - max(bbox[2], cfg.LON_MIN)
                area = max(dlat, 0) * max(dlon, 0)
            resultado[swath] = (bursts_aoi, area)
    return resultado


def main() -> None:
    if len(sys.argv) > 1:
        ruta = Path(sys.argv[1])
    else:
        zips = sorted(cfg.RAW_DIR.glob("S1*_IW_SLC_*.zip"))
        if not zips:
            sys.exit(f"No hay imágenes en {cfg.RAW_DIR}")
        ruta = zips[0]

    print(f"Analizando: {ruta.name}")
    print(f"AOI: {cfg.LAT_MIN}-{cfg.LAT_MAX} N, {cfg.LON_MIN}-{cfg.LON_MAX} E\n")
    resultado = analizar_zip(ruta)

    area_aoi = (cfg.LAT_MAX - cfg.LAT_MIN) * (cfg.LON_MAX - cfg.LON_MIN)
    mejor = None
    for swath, (bursts, area) in sorted(resultado.items()):
        pct = 100.0 * area / area_aoi
        print(f"  {swath}: bursts que tocan el AOI -> {bursts or 'ninguno'} "
              f"(cobertura del AOI ~ {pct:.0f}%)")
        if bursts and (mejor is None or area > mejor[2]):
            mejor = (swath, bursts, area)

    if mejor is None:
        sys.exit("\nNingún burst cubre el AOI: ¿es la órbita correcta?")
    swath, bursts, area = mejor
    if area / area_aoi < 0.95:
        print("\nAVISO: el mejor sub-swath no cubre todo el AOI; el cubo "
              "quedará recortado a la zona cubierta (o procese también el "
              "sub-swath vecino en otra corrida).")
    print(f"\nRecomendado para flujo/configuracion.py:")
    print(f'  SUBSWATH = "{swath}"')
    print(f'  BURSTS   = "{bursts[0]},{bursts[-1]}"')


if __name__ == "__main__":
    main()

