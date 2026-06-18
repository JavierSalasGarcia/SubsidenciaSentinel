"""
Orquestador del flujo consolidado InSAR – Valle de Toluca.

Procesa la serie completa de imágenes SLC de D:/data/raw en lotes de
2 imágenes (un par interferométrico) a la vez:

  1. Escanea D:/data/raw y planifica la red de pares (SQLite).
  2. Para cada par pendiente:
       a. verifica RAM libre,
       b. procesa con SNAP gpt + SNAPHU en subprocesos aislados,
       c. ingesta el resultado en interferogramas.h5,
       d. registra el estado y borra los intermedios.
  3. (--invertir) Inversión SBAS → cubo_subsidencia.h5.

El proceso es reanudable: puede interrumpirse en cualquier momento y al
relanzarlo continúa con los pares pendientes.

Uso (desde D:/Toluca):
    python -m flujo.orquestador                  # procesa todos los pendientes
    python -m flujo.orquestador --max-pares 5    # solo 5 pares en esta sesión
    python -m flujo.orquestador --reintentar     # reintenta los que dieron ERROR
    python -m flujo.orquestador --invertir       # construye el hipercubo
    python -m flujo.orquestador --estado         # muestra el avance y sale
"""

from __future__ import annotations

import argparse
import gc
import logging
import sys
import time
from pathlib import Path

import psutil

from . import archivar, catalogo, configuracion as cfg, ingestar, procesar_par

log = logging.getLogger("flujo")


def _configurar_log() -> None:
    # Consolas Windows con cp1252: no fallar por caracteres no representables
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(cfg.LOG_PATH, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def _esperar_ram() -> bool:
    """True si hay RAM suficiente (espera y reintenta una vez)."""
    for intento in range(2):
        libre = psutil.virtual_memory().available / 1024**3
        if libre >= cfg.MIN_RAM_LIBRE_GB:
            log.info("RAM libre: %.1f GB", libre)
            return True
        log.warning("RAM libre insuficiente (%.1f GB < %.0f GB); esperando %ds…",
                    libre, cfg.MIN_RAM_LIBRE_GB, cfg.ESPERA_RAM_SEG)
        if intento == 0:
            time.sleep(cfg.ESPERA_RAM_SEG)
    return False


def _mostrar_estado(con) -> None:
    res = catalogo.resumen(con)
    total = sum(res.values())
    n_img = con.execute("SELECT COUNT(*) FROM imagenes").fetchone()[0]
    print(f"\nImágenes en catálogo : {n_img}")
    print(f"Pares planificados   : {total}")
    for estado in ("PENDIENTE", "PROCESADO", "INGERIDO", "ERROR"):
        print(f"  {estado:<10}: {res.get(estado, 0)}")
    if cfg.CUBO_H5.exists():
        print(f"Hipercubo            : {cfg.CUBO_H5} "
              f"({cfg.CUBO_H5.stat().st_size / 1024**3:.1f} GB)")
    print()


def procesar_pendientes(max_pares: int | None, reintentar: bool,
                        descanso_seg: int = 0) -> None:
    con = catalogo.conectar()
    n_img = catalogo.sincronizar_fuentes(con)["imagenes"]
    n_nuevos = catalogo.planear_pares(con)
    log.info("Catálogo: %d imágenes, %d pares nuevos planificados", n_img, n_nuevos)

    estados = ["PENDIENTE", "PROCESADO"]   # PROCESADO = falta solo la ingesta
    if reintentar:
        estados.append("ERROR")
    pendientes = catalogo.pares_por_estado(con, *estados)
    if max_pares:
        pendientes = pendientes[:max_pares]
    log.info("Pares a procesar en esta sesión: %d", len(pendientes))

    ok = fallos = 0
    for n, par in enumerate(pendientes, 1):
        par_id = par["id"]
        log.info("=== Par %d/%d: %s (lote de 2 imagenes) ===",
                 n, len(pendientes), par_id)
        if not _esperar_ram():
            log.error("Sin RAM suficiente; se detiene la sesión. "
                      "Relanzar para continuar.")
            break
        try:
            master = catalogo.ruta_imagen(con, par["fecha_m"])
            slave = catalogo.ruta_imagen(con, par["fecha_s"])
            if not master.exists() or not slave.exists():
                log.warning("Par %s: falta una imagen en disco "
                            "(¿descarga incompleta?); se omite por ahora.", par_id)
                continue
            dim_final = procesar_par.procesar(par_id, master, slave)
            catalogo.actualizar_par(con, par_id, "PROCESADO",
                                    ruta_dim=str(dim_final))

            mediana = ingestar.ingestar_par(par_id, dim_final)
            catalogo.actualizar_par(con, par_id, "INGERIDO",
                                    mediana_ref=mediana)

            if cfg.BORRAR_INTERMEDIOS:
                procesar_par.limpiar_intermedios(par_id, cfg.CONSERVAR_DIM_FINAL)
                if not cfg.CONSERVAR_DIM_FINAL:
                    catalogo.actualizar_par(con, par_id, "INGERIDO",
                                            ruta_dim="(borrado tras ingesta)")
            # Liberar disco: archivar las imágenes cuyos pares ya están todos
            # ingeridos (se MUEVEN a PROCESADOS_DIR; respeta ENLACES_POR_IMAGEN).
            if cfg.ARCHIVAR_IMAGENES_USADAS:
                try:
                    archivadas = archivar.archivar_consumidas(con)
                    if archivadas:
                        log.info("Archivadas %d imágenes consumidas a %s "
                                 "(espacio liberado en D:).",
                                 len(archivadas), cfg.PROCESADOS_DIR)
                except Exception as exc:                          # noqa: BLE001
                    log.warning("Archivado de imágenes falló (no crítico): %s", exc)
            ok += 1
        except Exception as exc:                      # noqa: BLE001
            log.exception("Par %s falló: %s", par_id, exc)
            catalogo.actualizar_par(con, par_id, "ERROR", mensaje=str(exc)[:500])
            fallos += 1
        gc.collect()

        # Pausa térmica: deja enfriar la CPU entre pares (no tras el último).
        if descanso_seg > 0 and n < len(pendientes):
            log.info("Descanso térmico de %d s para enfriar la CPU "
                     "(RAM libre: %.1f GB)…",
                     descanso_seg, psutil.virtual_memory().available / 1024**3)
            time.sleep(descanso_seg)

    log.info("Sesión terminada: %d pares completados, %d fallidos.", ok, fallos)
    _mostrar_estado(con)
    con.close()


def _reparar_descargas_de_errores(forzar: bool) -> None:
    """Verifica la integridad de las imágenes de los pares en ERROR y
    re-descarga las corruptas; deja el par como PENDIENTE para reprocesarlo."""
    from . import reparar_descarga
    con = catalogo.conectar()
    catalogo.sincronizar_fuentes(con)
    catalogo.planear_pares(con)
    errores = catalogo.pares_por_estado(con, "ERROR")
    if not errores:
        log.info("No hay pares en ERROR que reparar.")
        con.close()
        return
    log.info("Verificando imágenes de %d pares en ERROR…", len(errores))
    for par in errores:
        estado = reparar_descarga.reparar_imagenes_de_par(
            con, par["id"], par["fecha_m"], par["fecha_s"], forzar)
        if estado == "reparado":
            catalogo.actualizar_par(con, par["id"], "PENDIENTE",
                                    mensaje="imagen re-descargada")
            log.info("Par %s: imagen reparada → listo para reprocesar.", par["id"])
        elif estado == "integras":
            log.info("Par %s: ambas imágenes íntegras; el fallo no fue por "
                     "corrupción (probable causa transitoria). Se reintentará.",
                     par["id"])
        else:
            log.error("Par %s: no se pudo reparar la descarga.", par["id"])
    con.close()


def main() -> None:
    p = argparse.ArgumentParser(
        description="Orquestador del flujo InSAR consolidado (Valle de Toluca)")
    p.add_argument("--max-pares", type=int, default=None,
                   help="máximo de pares a procesar en esta sesión")
    p.add_argument("--reintentar", action="store_true",
                   help="reintentar también los pares en estado ERROR")
    p.add_argument("--descanso", type=int, default=None,
                   help="segundos de pausa térmica entre pares para enfriar la "
                        "CPU (sobrescribe DESCANSO_ENTRE_PARES_SEG; p. ej. 120)")
    p.add_argument("--redescargar-corruptas", action="store_true",
                   help="antes de reintentar, verifica la integridad de las "
                        "imágenes de los pares en ERROR y re-descarga las "
                        "corruptas (implica --reintentar)")
    p.add_argument("--forzar-redescarga", action="store_true",
                   help="con --redescargar-corruptas, re-descarga las imágenes "
                        "aunque parezcan íntegras")
    p.add_argument("--invertir", action="store_true",
                   help="ejecutar la inversión SBAS y construir el hipercubo")
    p.add_argument("--estado", action="store_true",
                   help="mostrar el avance y salir")
    args = p.parse_args()

    cfg.TRABAJO_DIR.mkdir(parents=True, exist_ok=True)
    cfg.SALIDA_DIR.mkdir(parents=True, exist_ok=True)
    _configurar_log()

    if args.estado:
        con = catalogo.conectar()
        catalogo.sincronizar_fuentes(con)
        catalogo.planear_pares(con)
        _mostrar_estado(con)
        return

    if args.invertir:
        from . import inversion_sbas
        inversion_sbas.construir_cubo()
        return

    if not Path(cfg.GPT_BIN).exists():
        log.critical("No se encontró gpt.exe en %s. Ajustar GPT_BIN en "
                     "flujo/configuracion.py", cfg.GPT_BIN)
        sys.exit(1)

    if args.redescargar_corruptas:
        _reparar_descargas_de_errores(args.forzar_redescarga)

    descanso = (args.descanso if args.descanso is not None
                else cfg.DESCANSO_ENTRE_PARES_SEG)
    procesar_pendientes(args.max_pares,
                        args.reintentar or args.redescargar_corruptas,
                        descanso)
    log.info("Cuando todos los pares estén INGERIDOS, construir el cubo con: "
             "python -m flujo.orquestador --invertir")


if __name__ == "__main__":
    main()
