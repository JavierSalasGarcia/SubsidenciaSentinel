"""
Inversión SBAS en numpy puro (sin MintPy) y construcción del hipercubo.

Modelo: para cada píxel, el desplazamiento de un par (m, s) es
    d_par = u(s) − u(m)
donde u(t) es el desplazamiento LOS acumulado en la época t respecto a la
primera época (u(t0) = 0). Con la matriz de incidencia A (pares × épocas−1)
se resuelve por mínimos cuadrados:  u = pinv(A) · d.

El cálculo se hace por bloques de filas para no cargar nunca el stack
completo en RAM (apto para 32 GB).

Salida cubo_subsidencia.h5:
  /fechas         (nt,)  bytes 'YYYYMMDD'
  /dias           (nt,)  int32   días desde la primera época
  /lat, /lon      ejes de la rejilla
  /desplazamiento (nt, ny, nx) float32  LOS acumulado [m] (NaN = inválido)
  /velocidad      (ny, nx) float32  velocidad media LOS [mm/año]
  /coh_media      (ny, nx) float32  coherencia media del píxel
  /mascara        (ny, nx) uint8    1 = píxel válido
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime

import h5py
import numpy as np

from . import catalogo, configuracion as cfg, ingestar

log = logging.getLogger(__name__)

# Un cycle slip equivale a un número entero de ciclos de fase; en desplazamiento
# LOS un ciclo (2π) = media longitud de onda. Sentinel-1 banda C, 5.405 GHz.
_FREQ_HZ = 5.405e9
CICLO_LOS_M = (299_792_458.0 / _FREQ_HZ) / 2.0          # 0.027726 m por ciclo


def _invertir_robusta(A32: np.ndarray, pinv_a: np.ndarray, Y: np.ndarray,
                      validos: np.ndarray, ciclo: float,
                      slip_iter: int, irls_iter: int,
                      diag: list) -> np.ndarray:
    """
    Inversión robusta a cycle slips de un bloque Y (npares × npx). Modifica Y
    in situ (corrige los slips enteros) y devuelve U (nt-1 × npx).

    Requiere redundancia: si el sistema NO está sobredeterminado (red en cadena)
    el residuo de cierre es ≈ 0 y la función no cambia nada (no-op seguro).

    diag = [n_slips_corregidos(int), correcciones_por_par(array npares), pesos_irls].
    """
    U = pinv_a @ Y
    if A32.shape[0] <= A32.shape[1]:           # sin redundancia → nada que hacer
        return U

    # 1) Corrección por FASE DE CIERRE, greedy por píxel. El residuo r = Y − A·U
    #    solo es no nulo gracias a la redundancia (en una cadena sería 0). Un slip
    #    aparece como r ≈ entero·ciclo. En cada iteración se corrige SOLO el par
    #    de mayor residuo por píxel (matching pursuit): redondear todos a la vez
    #    falla porque L2 embarra un slip aislado entre varios pares. Iterando se
    #    van retirando los slips uno a uno sin tocar el ruido sub-ciclo.
    cols = np.arange(Y.shape[1])
    for _ in range(slip_iter):
        r = Y - A32 @ U
        r *= validos                            # ignora inválidos
        ncyc = np.round(r / ciclo)              # nº entero de ciclos por par/píxel
        mag = np.abs(r)
        mag[ncyc == 0] = 0.0                    # solo candidatos con ≥ ½ ciclo
        kstar = mag.argmax(axis=0)              # par de mayor residuo por píxel
        nsnap = ncyc[kstar, cols]
        nz = nsnap != 0
        if not nz.any():
            break
        diag[0] += int(nz.sum())
        np.add.at(diag[1], kstar[nz], 1)
        Y[kstar, cols] -= (nsnap * ciclo).astype(Y.dtype)
        U = pinv_a @ Y
        del r, ncyc, mag

    # 2) IRLS L1 por interferograma: peso escalar por par = 1/|residuo robusto|.
    #    Baja el peso de pares crónicamente inconsistentes (decorrelación, etc.).
    nt1, npares = A32.shape[1], A32.shape[0]
    w = np.ones(npares, dtype=np.float64)
    pinv_w = pinv_a
    for _ in range(irls_iter):
        r = Y - A32 @ U
        r *= validos
        nval = np.maximum(validos.sum(axis=1), 1)
        s = np.sqrt((r * r).sum(axis=1) / nval)         # escala robusta por par
        del r
        w = 1.0 / np.maximum(s.astype(np.float64), ciclo * 0.1)
        w /= w.mean()
        AtW = (A32.T * w.astype(np.float32))            # (nt-1, npares)
        M = AtW @ A32                                   # (nt-1, nt-1)
        M += np.eye(nt1, dtype=M.dtype) * (1e-6 * float(np.trace(M)) / nt1)
        pinv_w = (np.linalg.inv(M) @ AtW).astype(np.float32)
        U = pinv_w @ Y
    diag[2] = w
    return U


def _red_de_pares() -> list[str]:
    """IDs de pares ingeridos según el catálogo y presentes en el stack."""
    con = catalogo.conectar()
    ingeridos = {r["id"] for r in catalogo.pares_por_estado(con, "INGERIDO")}
    con.close()
    with h5py.File(cfg.STACK_H5, "r") as hf:
        en_h5 = set(hf["pares"].keys())
    pares = sorted(ingeridos & en_h5)
    perdidos = ingeridos ^ en_h5
    if perdidos:
        log.warning("Pares inconsistentes entre catálogo y HDF5 (se omiten): %s",
                    ", ".join(sorted(perdidos)[:10]))
    return pares


def _matriz_incidencia(pares: list[str], fechas: list[str]) -> np.ndarray:
    idx = {f: i for i, f in enumerate(fechas)}
    A = np.zeros((len(pares), len(fechas) - 1), dtype=np.float64)
    for k, par in enumerate(pares):
        fm, fs = par.split("_")
        if idx[fs] > 0:
            A[k, idx[fs] - 1] = 1.0
        if idx[fm] > 0:
            A[k, idx[fm] - 1] = -1.0
    return A


def construir_cubo() -> None:
    if not cfg.STACK_H5.exists():
        log.critical("No existe %s. Ejecutar primero el orquestador.", cfg.STACK_H5)
        sys.exit(1)

    pares = _red_de_pares()
    if len(pares) < 2:
        log.critical("Solo hay %d pares ingeridos; no hay red que invertir.", len(pares))
        sys.exit(1)

    fechas = sorted({f for p in pares for f in p.split("_")})
    nt, npares = len(fechas), len(pares)
    d0 = datetime.strptime(fechas[0], "%Y%m%d")
    dias = np.array(
        [(datetime.strptime(f, "%Y%m%d") - d0).days for f in fechas], dtype=np.int32
    )
    log.info("Red SBAS: %d pares, %d épocas (%s → %s)",
             npares, nt, fechas[0], fechas[-1])

    A = _matriz_incidencia(pares, fechas)
    rango = np.linalg.matrix_rank(A)
    if rango < nt - 1:
        log.warning("Red no conexa (rango %d < %d): habrá épocas indeterminadas. "
                    "Considere subir ENLACES_POR_IMAGEN o PAR_MAX_DIAS.", rango, nt - 1)
    pinv_a = np.linalg.pinv(A).astype(np.float32)          # (nt-1, npares)
    A32 = A.astype(np.float32)

    robusta = getattr(cfg, "INVERSION_ROBUSTA", False)
    lazos = npares - (nt - 1)                               # redundancia
    diag = [0, np.zeros(npares, dtype=np.int64), None]      # [slips, por_par, w]
    if robusta and lazos > 0:
        log.info("Inversión ROBUSTA activa: %d lazos de redundancia "
                 "(corrección de slips por fase de cierre + IRLS L1, ciclo=%.1f mm).",
                 lazos, CICLO_LOS_M * 1000.0)
    elif robusta:
        log.info("Inversión robusta solicitada pero la red no tiene redundancia "
                 "(%d pares ≤ %d incógnitas): se usa L2 estándar.", npares, nt - 1)

    # Ajuste lineal para la velocidad: u(t) ≈ v·t + b
    G = np.column_stack([dias.astype(np.float64), np.ones(nt)])
    pinv_g = np.linalg.pinv(G).astype(np.float32)          # (2, nt)

    with h5py.File(cfg.STACK_H5, "r") as hf_in:
        lat, lon = hf_in["lat"][:], hf_in["lon"][:]
        ny, nx = lat.size, lon.size
        grp = hf_in["pares"]

        # Pre-pasada: recalcular la referencia espacial de cada par con el
        # valor ACTUAL de COH_REFERENCIA. La ingesta ya restó una mediana
        # (guardada en el atributo 'mediana_referencia_m'); aquí la deshacemos
        # y volvemos a referenciar con el umbral vigente. Así COH_REFERENCIA es
        # reajustable reconstruyendo solo el cubo, sin reprocesar ni re-ingerir.
        log.info("Re-referenciando %d pares con COH_REFERENCIA=%.2f ...",
                 npares, cfg.COH_REFERENCIA)
        ajuste_ref: dict[str, float] = {}
        for par in pares:
            med_ingesta = float(grp[par].attrs.get("mediana_referencia_m", 0.0))
            disp_crudo = grp[par]["disp"][:] + np.float32(med_ingesta)
            coh = ingestar.leer_coh(grp[par]["coh"], 0, ny)
            ref = (coh >= cfg.COH_REFERENCIA) & np.isfinite(disp_crudo)
            med_nueva = float(np.median(disp_crudo[ref])) if ref.any() else 0.0
            # ajuste a sumar al disp guardado: deshacer la vieja, aplicar la nueva
            ajuste_ref[par] = med_ingesta - med_nueva
            del disp_crudo, coh

        log.info("Cubo destino: %d épocas × %d × %d píxeles", nt, ny, nx)
        try:
            hf_out = h5py.File(cfg.CUBO_H5, "w")
        except OSError as exc:
            log.critical(
                "No se pudo crear %s: el archivo está bloqueado por otro "
                "programa. Cierra la app de consulta web (Ctrl+C en su ventana) "
                "o QGIS si tiene el cubo abierto, y reintenta. Detalle: %s",
                cfg.CUBO_H5, exc)
            sys.exit(1)
        with hf_out:
            hf_out.create_dataset("fechas", data=np.array(fechas, dtype="S8"))
            hf_out.create_dataset("dias", data=dias)
            hf_out.create_dataset("lat", data=lat)
            hf_out.create_dataset("lon", data=lon)
            hf_out.attrs["unidad"] = "m (LOS, acumulado respecto a la primera época)"
            hf_out.attrs["generado"] = datetime.now().isoformat(timespec="seconds")
            hf_out.attrs["pares"] = npares

            d_cubo = hf_out.create_dataset(
                "desplazamiento", shape=(nt, ny, nx), dtype=np.float32,
                chunks=(min(16, nt), min(128, ny), min(128, nx)),
                compression="gzip", compression_opts=2, fillvalue=np.nan,
            )
            d_vel = hf_out.create_dataset("velocidad", shape=(ny, nx),
                                          dtype=np.float32, fillvalue=np.nan)
            d_coh = hf_out.create_dataset("coh_media", shape=(ny, nx),
                                          dtype=np.float32, fillvalue=np.nan)
            d_msk = hf_out.create_dataset("mascara", shape=(ny, nx), dtype=np.uint8)

            B = cfg.BLOQUE_FILAS
            for f0 in range(0, ny, B):
                f1 = min(f0 + B, ny)
                npx = (f1 - f0) * nx

                Y = np.empty((npares, npx), dtype=np.float32)
                coh_suma = np.zeros(npx, dtype=np.float32)
                coh_n = np.zeros(npx, dtype=np.int32)
                for k, par in enumerate(pares):
                    Y[k] = (grp[par]["disp"][f0:f1, :].ravel()
                            + np.float32(ajuste_ref[par]))
                    c = ingestar.leer_coh(grp[par]["coh"], f0, f1).ravel()
                    v = np.isfinite(c)
                    coh_suma[v] += c[v]
                    coh_n[v] += 1

                validos = np.isfinite(Y)
                frac_valida = validos.mean(axis=0)
                Y[~validos] = 0.0

                # Inversión del bloque: robusta (corrige slips) o L2 estándar.
                if robusta and lazos > 0:
                    U = _invertir_robusta(A32, pinv_a, Y, validos, CICLO_LOS_M,
                                          cfg.SLIP_ITER, cfg.IRLS_ITER, diag)
                else:
                    U = pinv_a @ Y                            # (nt-1, npx)
                serie = np.vstack([np.zeros((1, npx), np.float32), U])

                coh_media = np.where(coh_n > 0, coh_suma / np.maximum(coh_n, 1),
                                     np.nan)
                mascara = ((frac_valida >= cfg.FRAC_PARES_VALIDOS)
                           & (np.nan_to_num(coh_media) >= cfg.COH_MASCARA))
                serie[:, ~mascara] = np.nan

                vel = (pinv_g @ np.nan_to_num(serie))[0] * 365.25 * 1000.0  # mm/año
                vel[~mascara] = np.nan

                d_cubo[:, f0:f1, :] = serie.reshape(nt, f1 - f0, nx)
                d_vel[f0:f1, :] = vel.reshape(f1 - f0, nx)
                d_coh[f0:f1, :] = coh_media.reshape(f1 - f0, nx).astype(np.float32)
                d_msk[f0:f1, :] = mascara.reshape(f1 - f0, nx).astype(np.uint8)

                log.info("  Bloque de filas %d–%d / %d (%.0f%% píxeles válidos)",
                         f0, f1, ny, 100.0 * mascara.mean())
                del Y, U, serie

    if robusta and lazos > 0 and diag[0] > 0:
        por_par = diag[1]
        peores = np.argsort(por_par)[::-1][:5]
        log.info("Robustez: %d cycle-slips corregidos por fase de cierre. "
                 "Pares con más correcciones (candidatos a interferograma malo):",
                 int(diag[0]))
        for k in peores:
            if por_par[k] > 0:
                log.info("   %s : %d píxeles corregidos", pares[k], int(por_par[k]))
        if diag[2] is not None:
            w = diag[2]
            flojos = np.argsort(w)[:3]
            log.info("Pares con menor peso IRLS (más down-weighted): %s",
                     ", ".join(f"{pares[k]} (w={w[k]:.2f})" for k in flojos))

    log.info("Hipercubo construido: %s (%.1f GB)",
             cfg.CUBO_H5, cfg.CUBO_H5.stat().st_size / 1024**3)
    log.info("Consultas: python -m flujo.consulta web   (o ver --help)")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")
    construir_cubo()
