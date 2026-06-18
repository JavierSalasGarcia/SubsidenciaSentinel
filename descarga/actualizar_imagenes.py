"""
actualizar_imagenes.py — Mantiene al día las imágenes Sentinel-1 (órbita 41)
de ESTA computadora para el monitoreo continuo de subsidencia del Valle de Toluca.

Qué hace, de forma simple y en un solo paso:
  1. Pregunta a Copernicus (CDSE) por TODAS las imágenes IW SLC de la órbita
     relativa 41 (descendente) que cruzan el AOI de Toluca, desde 2014 hasta
     HOY — así detecta automáticamente las adquisiciones NUEVAS.
  2. Revisa qué imágenes ya tienes, válidas (ZIP > 1 GB), en cualquiera de tus
     carpetas locales (D:\\data\\raw y C:\\raw12jun26).
  3. Descarga a D:\\data\\raw únicamente las que FALTAN o están CORRUPTAS
     (incompletas / truncadas), verificando la integridad de cada ZIP.

Reutiliza la autenticación y la descarga ya probadas de
download_sentinel1_orbit41.py (no duplica credenciales ni lógica de red).

Uso (desde D:\\Toluca):
    python actualizar_imagenes.py                 # detecta y descarga lo que falte
    python actualizar_imagenes.py --solo-listar   # solo reporta qué falta (no descarga)
    python actualizar_imagenes.py --desde 20250101  # acota la consulta a partir de esa fecha
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

import descargador_cdse as dl  # reutiliza get_token / download_product / etc.

# Consolas Windows con cp1252: no fallar al imprimir la barra de progreso (█) ni símbolos.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, OSError):
    pass

# Carpetas locales donde puede estar una imagen ya descargada (todas se revisan).
# La descarga de lo que falte va SIEMPRE a la primera (D:\data\raw).
CARPETAS_LOCALES = [
    Path("D:/data/raw"),
    Path("C:/data/raw"),
    Path("F:/data/raw"),    # disco externo con copias de PC-Omar/Micho-lap/Micha_lap
]
DESTINO_DESCARGA = CARPETAS_LOCALES[0]

TAMANO_MIN_VALIDO = 1_000_000_000   # < 1 GB se considera corrupto/incompleto
MIN_LIBRE_GB = 20.0                 # no iniciar una descarga si el destino baja de esto
_RE_FECHA = re.compile(r"_(\d{8})T\d{6}_")


def fecha_de_nombre(nombre: str) -> str:
    m = _RE_FECHA.search(nombre)
    return m.group(1) if m else ""


def fechas_presentes_validas() -> set[str]:
    """Fechas (YYYYMMDD) con un ZIP válido (>1 GB) en alguna carpeta local."""
    presentes: set[str] = set()
    for carpeta in CARPETAS_LOCALES:
        if not carpeta.exists():
            continue
        for zp in carpeta.glob("S1*_IW_SLC_*.zip"):
            try:
                if zp.stat().st_size >= TAMANO_MIN_VALIDO:
                    presentes.add(fecha_de_nombre(zp.name))
            except OSError:
                continue
    presentes.discard("")
    return presentes


def consultar_cdse(token: dict, desde: str) -> list[dict]:
    """Lista (online) las imágenes IW SLC de la órbita 41 sobre el AOI desde
    `desde` (YYYYMMDD) hasta hoy. Devuelve [{'Name','Id'}...]."""
    d0 = f"{desde[:4]}-{desde[4:6]}-{desde[6:8]}T00:00:00.000Z"
    url = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products"
    params = {
        "$filter": (
            "Collection/Name eq 'SENTINEL-1' "
            "and Attributes/OData.CSC.StringAttribute/any("
            "  att:att/Name eq 'productType' "
            "  and att/OData.CSC.StringAttribute/Value eq 'IW_SLC__1S') "
            f"and OData.CSC.Intersects(area=geography'SRID=4326;{dl.AOI_WKT}') "
            f"and ContentDate/Start gt {d0}"
        ),
        "$orderby": "ContentDate/Start asc",
        "$expand": "Attributes",
        "$top": 100,
    }
    headers = {"Authorization": f"Bearer {token['token']}"}
    productos: list[dict] = []
    while url:
        r = requests.get(url, params=params, headers=headers, timeout=60)
        if r.status_code == 401:
            token["token"] = dl.get_token(dl.EMAIL, dl.PASSWORD)
            headers = {"Authorization": f"Bearer {token['token']}"}
            continue
        r.raise_for_status()
        data = r.json()
        for p in data.get("value", []):
            if dl.get_attribute(p, "relativeOrbitNumber") == dl.TARGET_ORBIT:
                productos.append({"Name": p["Name"].replace(".SAFE", ""), "Id": p["Id"]})
        url = data.get("@odata.nextLink")
        params = None
    return productos


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Actualiza las imágenes Sentinel-1 (órbita 41) de esta PC.")
    ap.add_argument("--solo-listar", action="store_true",
                    help="solo reporta qué falta; no descarga nada")
    ap.add_argument("--desde", default="20140403",
                    help="fecha inicial de la consulta (YYYYMMDD); por defecto 2014-04-03. "
                         "Para monitoreo continuo, usa una fecha reciente y solo bajará lo nuevo.")
    ap.add_argument("--dias-atras", type=int, default=None,
                    help="consulta desde hoy menos N días (sobrescribe --desde). "
                         "Ideal para la tarea programada, p. ej. --dias-atras 120.")
    ap.add_argument("--fechas", default=None,
                    help="descargar SOLO estas fechas (YYYYMMDD separadas por coma), "
                         "p. ej. 20200708,20211206. Ignora el resto de faltantes.")
    ap.add_argument("--max", type=int, default=None,
                    help="máximo de imágenes a descargar en esta corrida (protege el disco)")
    args = ap.parse_args()

    desde = args.desde
    if args.dias_atras is not None:
        from datetime import timedelta
        desde = (datetime.now(timezone.utc) - timedelta(days=args.dias_atras)).strftime("%Y%m%d")

    print("Autenticando en CDSE…")
    token = {"token": dl.get_token(dl.EMAIL, dl.PASSWORD)}

    print(f"Consultando catálogo CDSE (órbita {dl.TARGET_ORBIT}) desde {desde}…")
    productos = consultar_cdse(token, desde)
    print(f"  CDSE reporta {len(productos)} imágenes de la órbita {dl.TARGET_ORBIT} sobre el AOI.")

    presentes = fechas_presentes_validas()
    print(f"  Ya tienes válidas localmente: {len(presentes)} fechas "
          f"(en {', '.join(str(c) for c in CARPETAS_LOCALES)}).")

    faltantes = [p for p in productos if fecha_de_nombre(p["Name"]) not in presentes]
    if args.fechas:
        objetivo = {f.strip() for f in args.fechas.split(",") if f.strip()}
        faltantes = [p for p in faltantes if fecha_de_nombre(p["Name"]) in objetivo]
    hoy = datetime.now(timezone.utc).strftime("%Y%m%d")
    print(f"\nFaltan o están corruptas: {len(faltantes)} imágenes "
          f"(consulta al {hoy}).")
    for p in faltantes:
        print(f"  [FALTA] {fecha_de_nombre(p['Name'])}  {p['Name']}")

    if args.solo_listar:
        print("\n(--solo-listar: no se descargó nada.)")
        return
    if not faltantes:
        print("\nNada que descargar: tu serie local está completa. ✔")
        return

    if args.max:
        faltantes = faltantes[:args.max]
        print(f"\n(--max {args.max}: se descargarán solo las primeras {len(faltantes)}.)")

    DESTINO_DESCARGA.mkdir(parents=True, exist_ok=True)
    ok = 0
    for i, p in enumerate(faltantes, 1):
        libre_gb = shutil.disk_usage(DESTINO_DESCARGA).free / 1024**3
        if libre_gb < MIN_LIBRE_GB:
            print(f"\n⚠️  Espacio en {DESTINO_DESCARGA.drive} bajó a {libre_gb:.0f} GB "
                  f"(< {MIN_LIBRE_GB:.0f} GB). Se detiene para no llenar el disco. "
                  f"Libera espacio o copia el resto desde otra PC.")
            break
        print(f"\n[{i}/{len(faltantes)}] Descargando a {DESTINO_DESCARGA} "
              f"(libre: {libre_gb:.0f} GB): {p['Name']}")
        # download_product escribe en dl.RAW_DIR; lo apuntamos al destino elegido.
        dl.RAW_DIR = DESTINO_DESCARGA
        if dl.download_product(p["Id"], p["Name"], token):
            ok += 1
            print(f"  ✔ {p['Name']} descargada y validada.")
        else:
            print(f"  ✗ No se pudo descargar {p['Name']} (se reintentará en la próxima corrida).")

    print(f"\nListo: {ok}/{len(faltantes)} descargadas. "
          f"Ahora corre el orquestador para procesarlas:\n"
          f"  python -m flujo.orquestador")


if __name__ == "__main__":
    main()
