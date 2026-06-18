"""
Enganche de reparación de "frames incorrectos" — aplica el fix hallado por el
autodiagnóstico (`diagnostico_carta`).

Para cada fecha listada en `redescargar_frame525.csv`:
  1. Asegura el granule CORRECTO (Path 41, Frame 525) en RAW_DIR. Si ya está en
     disco, no descarga nada; si falta, lo descarga de CDSE reutilizando el
     descargador existente (`download_sentinel1_orbit41`), tomando el Product_ID
     de `descargas.csv`.
  2. Mueve el `.zip` INCORRECTO (frame equivocado) a una carpeta de CUARENTENA
     dentro de RAW_DIR (reversible; no se borra nada).
  3. Registra la acción en el log de auditoría (`auditoria_cartas.log`).

Después re-escanea el catálogo (para que cada fecha apunte ya al frame correcto)
y, opcionalmente, deja en PENDIENTE los pares que estaban en ERROR por esas
imágenes, listos para reprocesar.

Causa de fondo: `catalogo.escanear_raw` registra con
`ON CONFLICT(fecha) DO UPDATE`, de modo que entre los dos slices de la misma
fecha (ambos órbita 41) prevalece el último en orden alfabético — el de hora de
adquisición mayor, que resultó ser el frame equivocado. Sacar el malo del
directorio deja al correcto como única opción del escaneo.

Uso:
    python -m flujo.direccional.reparar_frames            # aplica el fix
    python -m flujo.direccional.reparar_frames --dry-run  # solo muestra el plan
    python -m flujo.direccional.reparar_frames --reset-errores  # + ERROR→PENDIENTE
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import shutil
import sys
from pathlib import Path

from .. import catalogo, configuracion as cfg
from . import diagnostico_carta

REDESCARGA_CSV = Path(__file__).with_name("redescargar_frame525.csv")
DESCARGAS_CSV = cfg.BASE_DIR / "descargas.csv"
CUARENTENA = cfg.RAW_DIR / "_frame_incorrecto"


def _indice_descargas() -> dict[str, dict]:
    """Mapa nombre_granule(sin .SAFE) → fila de descargas.csv (Product_ID, etc.)."""
    idx: dict[str, dict] = {}
    if not DESCARGAS_CSV.exists():
        return idx
    with open(DESCARGAS_CSV, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            nombre = r.get("Filename", "").replace(".SAFE", "")
            if nombre:
                idx[nombre] = r
    return idx


def _audit(accion: str, fecha: str, malo: str, correcto: str, detalle: str) -> None:
    diagnostico_carta.AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
    ts = _dt.datetime.now().isoformat(timespec="seconds")
    with open(diagnostico_carta.AUDIT_LOG, "a", encoding="utf-8") as f:
        f.write(f"{ts}\t{accion}\tfecha={fecha}\tmalo={malo}\t"
                f"correcto={correcto}\t{detalle}\n")


def reparar_fecha(fecha: str, granule_correcto: str, zip_malo: Path | None,
                  descargar: bool = True) -> dict:
    """
    Aplica el fix de UNA sola fecha (lo usa el autodiagnóstico del procesador):
      1. Asegura el granule correcto en RAW_DIR (lo descarga de CDSE si falta y
         `descargar`), tomando el Product_ID de descargas.csv.
      2. Pone el `.zip` incorrecto en cuarentena (solo si ya hay correcto).
      3. Actualiza el catálogo para que esa fecha apunte al correcto.
    Best-effort: nunca lanza. Deja rastro en el log de auditoría. Devuelve
    {'estado': ...} con uno de: reparado | pendiente_descarga | sin_product_id |
    fallo_descarga.
    """
    zip_correcto = cfg.RAW_DIR / f"{granule_correcto}.zip"
    malo_nombre = zip_malo.name if zip_malo else "-"

    # 1) asegurar el correcto en disco
    if not zip_correcto.exists():
        if not descargar:
            _audit("FIX_PENDIENTE", fecha, malo_nombre, granule_correcto,
                   "correcto no está en disco y AUTODIAGNOSTICO_DESCARGA=False")
            return {"estado": "pendiente_descarga"}
        fila = _indice_descargas().get(granule_correcto)
        if not fila:
            _audit("FIX_PENDIENTE", fecha, malo_nombre, granule_correcto,
                   "correcto no está en descargas.csv (sin Product_ID)")
            return {"estado": "sin_product_id"}
        try:
            import download_sentinel1_orbit41 as dl
            tok = {"token": dl.get_token(dl.EMAIL, dl.PASSWORD)}
            ok = dl.download_product(fila["Product_ID"], granule_correcto, tok)
        except Exception:                                        # noqa: BLE001
            ok = False
        if not ok or not zip_correcto.exists():
            _audit("FIX_PENDIENTE", fecha, malo_nombre, granule_correcto,
                   "falló la descarga del frame correcto")
            return {"estado": "fallo_descarga"}

    # 2) cuarentena del incorrecto (solo si ya tenemos el correcto)
    movido = False
    if zip_malo and zip_malo.exists():
        try:
            CUARENTENA.mkdir(parents=True, exist_ok=True)
            shutil.move(str(zip_malo), str(CUARENTENA / zip_malo.name))
            movido = True
        except OSError:
            pass

    # 3) actualizar el catálogo: la fecha apunta ya al frame correcto
    actualizado = False
    try:
        con = catalogo.conectar()
        con.execute(
            "INSERT INTO imagenes(fecha, ruta, tamano) VALUES(?,?,?) "
            "ON CONFLICT(fecha) DO UPDATE SET ruta=excluded.ruta, "
            "tamano=excluded.tamano",
            (fecha, str(zip_correcto), zip_correcto.stat().st_size))
        con.commit()
        con.close()
        actualizado = True
    except Exception:                                            # noqa: BLE001
        pass

    _audit("FIX_APLICADO_AUTO", fecha, malo_nombre, granule_correcto,
           f"cuarentena={movido}; catalogo_actualizado={actualizado}")
    return {"estado": "reparado", "movido": movido, "catalogo": actualizado}


def reparar(dry_run: bool = False, reset_errores: bool = False) -> dict:
    if not REDESCARGA_CSV.exists():
        sys.exit(f"No existe {REDESCARGA_CSV}. Genera la lista primero "
                 "(auditar_cobertura / el autodiagnóstico).")
    casos = list(csv.DictReader(open(REDESCARGA_CSV, encoding="utf-8")))
    idx = _indice_descargas()

    token_container = None
    descargados = movidos = ya_ok = faltan = 0
    fechas_reparadas: list[str] = []

    for c in casos:
        fecha = c["fecha"]
        malo = c["archivo_en_disco_INCORRECTO"]
        correcto = c["granule_CORRECTO_frame525_path41"]
        zip_correcto = cfg.RAW_DIR / f"{correcto}.zip"
        zip_malo = cfg.RAW_DIR / malo if malo and malo != "(no en catalogo)" else None

        # 1) asegurar el correcto en disco
        if zip_correcto.exists():
            estado_dl = "correcto YA en disco"
            ya_ok += 1
        else:
            fila = idx.get(correcto)
            if not fila:
                print(f"  [{fecha}] FALTA el correcto y no está en descargas.csv "
                      f"({correcto}); se omite.")
                faltan += 1
                continue
            if dry_run:
                estado_dl = f"DESCARGARÍA {fila.get('Size_GB','?')} GB "\
                            f"(ID {fila['Product_ID'][:8]}…)"
            else:
                import download_sentinel1_orbit41 as dl
                if token_container is None:
                    token_container = {"token": dl.get_token(dl.EMAIL, dl.PASSWORD)}
                print(f"  [{fecha}] Descargando frame correcto "
                      f"({fila.get('Size_GB','?')} GB)…")
                if not dl.download_product(fila["Product_ID"], correcto,
                                           token_container):
                    print(f"  [{fecha}] FALLÓ la descarga; se omite.")
                    faltan += 1
                    continue
                estado_dl = "DESCARGADO"
                descargados += 1

        # 2) cuarentena del incorrecto
        estado_mv = "sin malo en disco"
        if zip_malo and zip_malo.exists():
            if dry_run:
                estado_mv = "MOVERÍA a cuarentena"
            else:
                CUARENTENA.mkdir(parents=True, exist_ok=True)
                shutil.move(str(zip_malo), str(CUARENTENA / zip_malo.name))
                estado_mv = "movido a cuarentena"
                movidos += 1

        fechas_reparadas.append(fecha)
        print(f"  [{fecha}] {estado_dl}; {estado_mv}.")
        if not dry_run:
            _audit("FIX_APLICADO", fecha, malo, correcto,
                   f"{estado_dl}; {estado_mv}")

    print(f"\nResumen: {ya_ok} correctos ya estaban · {descargados} descargados · "
          f"{movidos} malos en cuarentena · {faltan} sin resolver.")

    if dry_run:
        print("\n(DRY-RUN: no se movió ni descargó nada.)")
        return {"fechas": fechas_reparadas, "dry_run": True}

    # 3) re-escanear el catálogo → cada fecha apunta ya al frame correcto
    con = catalogo.conectar()
    n_img = catalogo.escanear_raw(con)
    print(f"Catálogo re-escaneado: {n_img} imágenes.")

    reseteados = 0
    if reset_errores:
        fset = set(fechas_reparadas)
        for par in catalogo.pares_por_estado(con, "ERROR"):
            if par["fecha_m"] in fset or par["fecha_s"] in fset:
                catalogo.actualizar_par(con, par["id"], "PENDIENTE")
                reseteados += 1
        print(f"Pares ERROR→PENDIENTE (de fechas reparadas): {reseteados}")

    return {"fechas": fechas_reparadas, "descargados": descargados,
            "movidos": movidos, "reseteados": reseteados}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dry-run", action="store_true",
                   help="muestra el plan sin mover ni descargar nada")
    p.add_argument("--reset-errores", action="store_true",
                   help="tras reparar, deja en PENDIENTE los pares en ERROR de "
                        "esas fechas (listos para --reintentar)")
    args = p.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
    reparar(args.dry_run, args.reset_errores)


if __name__ == "__main__":
    main()
