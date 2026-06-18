"""
Procesamiento de UN par interferométrico (2 imágenes SLC) con SNAP gpt + SNAPHU.

Cada par se ejecuta en subprocesos gpt independientes, de modo que toda la
memoria de la JVM se libera al terminar — esencial en una máquina de 32 GB.

Etapas:
  Grafo A (gpt): Read×2 → Split → Orbit → Back-Geocoding → ESD →
                 Interferogram → Deburst → TopoPhaseRemoval → Multilook →
                 Goldstein → Subset(AOI) → Write wrapped + SnaphuExport
  SNAPHU (subprocess): desenrollado de fase
  Grafo B (gpt): SnaphuImport → PhaseToDisplacement (+coherencia) →
                 Terrain-Correction (EPSG:4326, rejilla estándar) → Write .dim
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from collections import deque
from pathlib import Path

from . import configuracion as cfg
from . import lector_dimap

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Plantillas de grafos gpt
# ---------------------------------------------------------------------------

_GRAFO_A = """<graph id="ParInterferograma">
  <version>1.0</version>
  <node id="ReadM"><operator>Read</operator><sources/>
    <parameters><file>{master}</file></parameters></node>
  <node id="ReadS"><operator>Read</operator><sources/>
    <parameters><file>{slave}</file></parameters></node>
  <node id="SplitM"><operator>TOPSAR-Split</operator>
    <sources><sourceProduct refid="ReadM"/></sources>
    <parameters><subswath>{subswath}</subswath>
      <selectedPolarisations>{pol}</selectedPolarisations>
      <firstBurstIndex>{burst_ini_m}</firstBurstIndex>
      <lastBurstIndex>{burst_fin_m}</lastBurstIndex></parameters></node>
  <node id="SplitS"><operator>TOPSAR-Split</operator>
    <sources><sourceProduct refid="ReadS"/></sources>
    <parameters><subswath>{subswath}</subswath>
      <selectedPolarisations>{pol}</selectedPolarisations>
      <firstBurstIndex>{burst_ini_s}</firstBurstIndex>
      <lastBurstIndex>{burst_fin_s}</lastBurstIndex></parameters></node>
  <node id="OrbitM"><operator>Apply-Orbit-File</operator>
    <sources><sourceProduct refid="SplitM"/></sources>
    <parameters><orbitType>Sentinel Precise (Auto Download)</orbitType>
      <polyDegree>3</polyDegree><continueOnFail>false</continueOnFail></parameters></node>
  <node id="OrbitS"><operator>Apply-Orbit-File</operator>
    <sources><sourceProduct refid="SplitS"/></sources>
    <parameters><orbitType>Sentinel Precise (Auto Download)</orbitType>
      <polyDegree>3</polyDegree><continueOnFail>false</continueOnFail></parameters></node>
{eap_m}{eap_s}  <node id="Stack"><operator>Back-Geocoding</operator>
    <sources><sourceProduct refid="{fuente_m}"/><sourceProduct.1 refid="{fuente_s}"/></sources>
    <parameters><demName>{dem}</demName>
      <demResamplingMethod>BILINEAR_INTERPOLATION</demResamplingMethod>
      <resamplingType>BILINEAR_INTERPOLATION</resamplingType>
      <maskOutAreaWithoutElevation>true</maskOutAreaWithoutElevation></parameters></node>
  <node id="ESD"><operator>Enhanced-Spectral-Diversity</operator>
    <sources><sourceProduct refid="Stack"/></sources>
    <parameters><cohThreshold>0.3</cohThreshold></parameters></node>
  <node id="Ifg"><operator>Interferogram</operator>
    <sources><sourceProduct refid="ESD"/></sources>
    <parameters><subtractFlatEarthPhase>true</subtractFlatEarthPhase>
      <srpPolynomialDegree>5</srpPolynomialDegree>
      <srpNumberPoints>501</srpNumberPoints><orbitDegree>3</orbitDegree>
      <includeCoherence>true</includeCoherence>
      <cohWinAz>10</cohWinAz><cohWinRg>10</cohWinRg>
      <squarePixel>true</squarePixel></parameters></node>
  <node id="Deburst"><operator>TOPSAR-Deburst</operator>
    <sources><sourceProduct refid="Ifg"/></sources>
    <parameters><selectedPolarisations>{pol}</selectedPolarisations></parameters></node>
  <node id="Tpr"><operator>TopoPhaseRemoval</operator>
    <sources><sourceProduct refid="Deburst"/></sources>
    <parameters><demName>{dem}</demName><orbitDegree>3</orbitDegree>
      <tileExtensionPercent>100</tileExtensionPercent></parameters></node>
  <node id="Ml"><operator>Multilook</operator>
    <sources><sourceProduct refid="Tpr"/></sources>
    <parameters><nRgLooks>{rg_looks}</nRgLooks><nAzLooks>{az_looks}</nAzLooks>
      <outputIntensity>false</outputIntensity><grSquarePixel>true</grSquarePixel></parameters></node>
  <node id="Flt"><operator>GoldsteinPhaseFiltering</operator>
    <sources><sourceProduct refid="Ml"/></sources>
    <parameters><alpha>{alpha}</alpha><FFTSizeString>32</FFTSizeString>
      <windowSizeString>3</windowSizeString>
      <useCoherenceMask>true</useCoherenceMask>
      <coherenceThreshold>0.2</coherenceThreshold></parameters></node>
  <node id="Sub"><operator>Subset</operator>
    <sources><sourceProduct refid="Flt"/></sources>
    <parameters><geoRegion>{aoi}</geoRegion><copyMetadata>true</copyMetadata></parameters></node>
  <node id="WriteWrapped"><operator>Write</operator>
    <sources><sourceProduct refid="Sub"/></sources>
    <parameters><file>{wrapped}</file><formatName>BEAM-DIMAP</formatName></parameters></node>
  <node id="ExpSnaphu"><operator>SnaphuExport</operator>
    <sources><sourceProduct refid="Sub"/></sources>
    <parameters><targetFolder>{snaphu_dir}</targetFolder>
      <statCostMode>DEFO</statCostMode><initMethod>MCF</initMethod>
      <!-- Mosaico 4x4: el desenrollado por mosaicos es mucho más rápido y
           usa menos memoria que un solo mosaico de ~19 Mpx. La coherencia
           se sanea (sin NaN) antes de llamar a SNAPHU. -->
      <numberOfTileRows>4</numberOfTileRows><numberOfTileCols>4</numberOfTileCols>
      <numberOfProcessors>4</numberOfProcessors>
      <rowOverlap>150</rowOverlap><colOverlap>150</colOverlap>
      <tileCostThreshold>500</tileCostThreshold></parameters></node>
</graph>
"""

# Notas de diseño del grafo B (validadas con SNAP 13):
#  - SnaphuImport con doNotKeepWrapped=true descarta la coherencia, así que la
#    coherencia se toma directamente del producto wrapped (misma geometría
#    radar) por una rama BandSelect independiente y se une con BandMerge.
#  - La proyección DEBE indicarse como 'WGS84(DD)'; con 'EPSG:4326' el
#    Terrain-Correction lanza ArithmeticException (/ by zero).
#  - alignToStandardGrid alinea TODOS los pares a la misma rejilla global, de
#    modo que la ingesta encaja por desplazamiento entero (sin remuestreo).
_GRAFO_B_BASE = """<graph id="PostSnaphu">
  <version>1.0</version>
  <node id="ReadWrapped"><operator>Read</operator><sources/>
    <parameters><file>{wrapped}</file></parameters></node>
  <node id="ReadUnw"><operator>Read</operator><sources/>
    <parameters><file>{unw_hdr}</file></parameters></node>
  <node id="Import"><operator>SnaphuImport</operator>
    <sources><sourceProduct refid="ReadWrapped"/><sourceProduct.1 refid="ReadUnw"/></sources>
    <parameters><doNotKeepWrapped>true</doNotKeepWrapped></parameters></node>
  <node id="Disp"><operator>PhaseToDisplacement</operator>
    <sources><sourceProduct refid="Import"/></sources>
    <parameters/></node>
{nodo_coherencia}
  <node id="TC"><operator>Terrain-Correction</operator>
    <sources><sourceProduct refid="{fuente_tc}"/></sources>
    <parameters><demName>{dem}</demName>
      <demResamplingMethod>BILINEAR_INTERPOLATION</demResamplingMethod>
      <imgResamplingMethod>BILINEAR_INTERPOLATION</imgResamplingMethod>
      <pixelSpacingInDegree>{paso}</pixelSpacingInDegree>
      <mapProjection>WGS84(DD)</mapProjection>
      <alignToStandardGrid>true</alignToStandardGrid>
      <standardGridOriginX>0.0</standardGridOriginX>
      <standardGridOriginY>0.0</standardGridOriginY>
      <nodataValueAtSea>false</nodataValueAtSea>
      <saveSelectedSourceBand>true</saveSelectedSourceBand></parameters></node>
  <node id="WriteFinal"><operator>Write</operator>
    <sources><sourceProduct refid="TC"/></sources>
    <parameters><file>{final}</file><formatName>BEAM-DIMAP</formatName></parameters></node>
</graph>
"""

_NODO_COHERENCIA = """  <node id="SelCoh"><operator>BandSelect</operator>
    <sources><sourceProduct refid="ReadWrapped"/></sources>
    <parameters><sourceBands>{banda_coh}</sourceBands></parameters></node>
  <node id="Merge"><operator>BandMerge</operator>
    <sources><sourceProduct refid="Disp"/><sourceProduct.1 refid="SelCoh"/></sources>
    <parameters/></node>
"""


# ---------------------------------------------------------------------------
# Ejecución
# ---------------------------------------------------------------------------

_EAP_NODO = (
    '  <node id="{nid}"><operator>EAP-Phase-Correction</operator>'
    '<sources><sourceProduct refid="{src}"/></sources><parameters/></node>\n')

# Las imágenes Sentinel-1 procesadas con IPF < 2.43 (nov-2014 a abr-2015) NO
# llevan la corrección del patrón de antena (EAP); las posteriores sí. No se
# puede interferir una con EAP y otra sin él, así que a las "viejas" se les
# aplica EAP-Phase-Correction tras Apply-Orbit y antes del Back-Geocoding.
_IPF_UMBRAL_EAP = 2.43


def _ipf_version(zip_slc: Path) -> float:
    """Versión del procesador IPF con que se generó la imagen (del manifest)."""
    import re
    import zipfile
    try:
        with zipfile.ZipFile(zip_slc) as z:
            man = next(n for n in z.namelist() if n.endswith("manifest.safe"))
            txt = z.read(man).decode("utf-8", "replace")
        m = (re.search(r'IPF.{0,40}?version="?([0-9.]+)', txt)
             or re.search(r'software.{0,80}?version="?([0-9.]+)', txt))
        return float(m.group(1)) if m else 99.0
    except Exception:                                         # noqa: BLE001
        return 99.0   # ante la duda, asumir moderna (no aplica EAP)


def _necesita_eap(zip_slc: Path) -> bool:
    return _ipf_version(zip_slc) < _IPF_UMBRAL_EAP


def _bursts_para(zip_slc: Path) -> tuple[int, int]:
    """
    Rango de bursts (primero, último) del sub-swath configurado que cubren el
    AOI en ESTA imagen. Los frames Sentinel-1 no están anclados al mismo punto
    de la órbita en todo el catálogo, así que el rango varía entre fechas y
    debe calcularse por imagen (leyendo la anotación XML dentro del zip).
    """
    from . import identificar_bursts
    bursts, _area = identificar_bursts.analizar_zip(zip_slc).get(
        cfg.SUBSWATH, ([], 0.0))
    if not bursts:
        raise ValueError(
            f"Ningún burst de {cfg.SUBSWATH} cubre el AOI en {zip_slc.name}")
    return bursts[0], bursts[-1]


def _bursts_con_diagnostico(zip_slc: Path, par_id: str) -> tuple[int, int]:
    """
    Como `_bursts_para`, pero si la imagen no cubre el AOI (frame/slice
    incorrecto), dispara el AUTODIAGNÓSTICO: busca la carta correcta en ASF y la
    registra en el log de auditoría antes de re-lanzar el error. Best-effort: el
    diagnóstico nunca cambia el control del pipeline (el par sigue a ERROR).
    """
    try:
        return _bursts_para(zip_slc)
    except ValueError as exc:
        try:
            from .direccional import diagnostico_carta
            diagnostico_carta.diagnosticar_y_registrar(par_id, zip_slc, exc)
        except Exception:                                        # noqa: BLE001
            pass
        raise


def _ejecutar(cmd: list[str], etiqueta: str, timeout: int | None = None,
              cwd: Path | None = None) -> None:
    log.info("Ejecutando %s: %s", etiqueta, " ".join(map(str, cmd[:3])) + " ...")
    res = subprocess.run(
        [str(c) for c in cmd], capture_output=True, text=True, timeout=timeout,
        cwd=str(cwd) if cwd else None,
    )
    if res.returncode != 0:
        log.error("%s stderr (últimas líneas):\n%s",
                  etiqueta, "\n".join(res.stderr.splitlines()[-25:]))
        raise RuntimeError(f"{etiqueta} terminó con código {res.returncode}")
    log.info("%s completado.", etiqueta)


def _gpt(grafo_xml: Path) -> None:
    """Ejecuta gpt mostrando una barra de avance en vivo (gpt imprime
    '....10%....20%...' en su salida estándar)."""
    cmd = [str(cfg.GPT_BIN), str(grafo_xml),
           "-c", cfg.GPT_CACHE, "-q", str(cfg.GPT_HILOS), "-e"]
    log.info("Ejecutando gpt %s ...", grafo_xml.name)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True,
                            errors="replace")
    cola: deque[str] = deque(maxlen=50)   # últimas líneas para diagnóstico
    buf, ultimo = "", -1
    while True:
        ch = proc.stdout.read(1)
        if ch == "" and proc.poll() is not None:
            break
        if ch in ("\n", "\r", ""):
            if buf.strip():
                cola.append(buf.strip())
            buf = ""
            continue
        buf += ch
        if ch == "%":
            m = re.search(r"(\d{1,3})%$", buf)
            if m and int(m.group(1)) != ultimo:
                ultimo = int(m.group(1))
                barra = "#" * (ultimo // 5)
                print(f"\r    [{barra:<20}] {ultimo:3d}%  {grafo_xml.stem}",
                      end="", flush=True)
    print(flush=True)  # cerrar la línea de la barra
    if proc.returncode != 0:
        log.error("gpt %s falló. Últimas líneas:\n%s",
                  grafo_xml.name, "\n".join(cola))
        raise RuntimeError(f"gpt {grafo_xml.name} terminó con código "
                           f"{proc.returncode}")
    log.info("gpt %s completado.", grafo_xml.name)


def _preparar_corrfile(conf: Path, wrapped: Path) -> None:
    """
    SNAP 13 a veces deja CORRFILE apuntando a un archivo inexistente.
    Si la banda de coherencia existe en el producto wrapped, la exportamos
    nosotros (float32 little-endian, como espera SNAPHU); si no, se elimina
    la línea CORRFILE del conf para que SNAPHU trabaje solo con la fase.
    """
    lineas = conf.read_text().splitlines()
    idx = next((i for i, l in enumerate(lineas)
                if l.split() and l.split()[0] == "CORRFILE"), None)
    if idx is None:
        return
    destino = conf.parent / lineas[idx].split()[1]
    if destino.exists():
        return

    try:
        prod = lector_dimap.abrir(wrapped)
        b_coh = prod.banda_por_clave("coh")
        if b_coh is None:
            raise FileNotFoundError("sin banda de coherencia")
        import numpy as np
        coh = prod.leer(b_coh)
        # SNAPHU aborta si hay NaN/Inf en la correlación: sanear a [0, 1]
        coh = np.clip(np.nan_to_num(coh, nan=0.0, posinf=1.0, neginf=0.0), 0.0, 1.0)
        corr = conf.parent / "coherencia.img"
        coh.astype("<f4").tofile(corr)
        lineas[idx] = f"CORRFILE\t{corr.name}"
        log.info("CORRFILE regenerado desde el producto wrapped (%s)", corr.name)
    except Exception as exc:                                  # noqa: BLE001
        lineas[idx] = "# CORRFILE eliminado (no disponible)"
        log.warning("Sin archivo de coherencia para SNAPHU (%s); "
                    "se desenrolla solo con la fase.", exc)
    conf.write_text("\n".join(lineas) + "\n")


def _correr_snaphu(snaphu_dir: Path, wrapped: Path) -> Path:
    """Localiza el .conf generado por SnaphuExport, ejecuta SNAPHU y devuelve
    la ruta del .hdr del resultado desenrollado."""
    confs = list(snaphu_dir.rglob("snaphu.conf"))
    if not confs:
        raise FileNotFoundError(f"No hay snaphu.conf bajo {snaphu_dir}")
    conf = confs[0]

    # SNAP 13 no escribe INFILE: el archivo de fase y su ancho van en la
    # línea de comando sugerida (comentario "# snaphu -f snaphu.conf <img> <ancho>")
    fase = ancho = salida = None
    for linea in conf.read_text().splitlines():
        partes = linea.split()
        if not partes:
            continue
        if partes[0] == "#" and "snaphu" in partes[1:2] and len(partes) >= 5:
            fase, ancho = partes[-2], partes[-1]
        elif partes[0] == "INFILE":
            fase = partes[1]
        elif partes[0] == "OUTFILE":
            salida = conf.parent / partes[1]
    if fase is None or salida is None:
        raise ValueError(f"No se pudo leer la fase/OUTFILE de {conf}")
    if ancho is None:
        # ancho desde el .hdr ENVI de la fase
        hdr_fase = (conf.parent / fase).with_suffix(".hdr")
        for l in hdr_fase.read_text().splitlines():
            if l.lower().startswith("samples"):
                ancho = l.split("=")[1].strip()

    _preparar_corrfile(conf, wrapped)

    # SNAPHU se ejecuta mostrando su avance línea a línea (es la etapa más
    # larga y silenciosa; sin esto parece que el programa está colgado)
    cmd = [str(cfg.SNAPHU_BIN), "-f", conf.name, str(fase), str(ancho)]
    log.info("Ejecutando SNAPHU (etapa larga: puede tardar 15-60 min y no "
             "escribe al log mientras calcula) ...")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True,
                            errors="replace", cwd=str(conf.parent))
    cola: deque[str] = deque(maxlen=40)
    for linea in proc.stdout:
        linea = linea.strip()
        if linea:
            cola.append(linea)
            print(f"    [snaphu] {linea[:110]}", flush=True)
    proc.wait(timeout=cfg.SNAPHU_TIMEOUT_SEC)
    if proc.returncode != 0:
        log.error("SNAPHU falló. Últimas líneas:\n%s", "\n".join(cola))
        raise RuntimeError(f"SNAPHU terminó con código {proc.returncode}")
    log.info("SNAPHU completado.")
    # SnaphuExport genera el cabecero del resultado como <OUTFILE sin .img>.hdr
    hdr = salida.with_suffix(".hdr")
    if not hdr.exists():
        candidatos = list(conf.parent.glob("UnwPhase*.hdr")) or [salida]
        hdr = candidatos[0]
    return hdr


def procesar(par_id: str, master_zip: Path, slave_zip: Path) -> Path:
    """
    Procesa un par completo. Devuelve la ruta del .dim final
    (desplazamiento LOS en metros + coherencia, EPSG:4326, rejilla estándar).
    """
    trabajo = cfg.TRABAJO_DIR / par_id
    trabajo.mkdir(parents=True, exist_ok=True)

    wrapped = trabajo / f"{par_id}_wrapped.dim"
    snaphu_dir = trabajo / "snaphu"
    final = trabajo / f"{par_id}_Disp_TC.dim"

    if final.exists():
        log.info("Par %s ya tiene .dim final; se reutiliza.", par_id)
        return final

    # ── Grafo A: interferograma envuelto + exportación SNAPHU ──────────────
    # Reanudación robusta: el grafo A se da por hecho SOLO si dejó sus dos
    # productos completos — el .dim envuelto y el snaphu.conf de SnaphuExport.
    # Un intento previo interrumpido pudo crear la carpeta `snaphu` vacía; en
    # ese caso se limpian los restos y se rehace el grafo A desde cero.
    conf_ok = snaphu_dir.exists() and any(snaphu_dir.rglob("snaphu.conf"))
    if not (wrapped.exists() and conf_ok):
        shutil.rmtree(snaphu_dir, ignore_errors=True)
        shutil.rmtree(wrapped.with_suffix(".data"), ignore_errors=True)
        wrapped.unlink(missing_ok=True)
        bm = _bursts_con_diagnostico(master_zip, par_id)
        bs = _bursts_con_diagnostico(slave_zip, par_id)
        log.info("Bursts %s sobre el AOI: master %s-%s, slave %s-%s",
                 cfg.SUBSWATH, bm[0], bm[1], bs[0], bs[1])

        # Corrección EAP solo para la(s) imagen(es) con IPF < 2.43, de modo que
        # master y slave queden en el mismo estado antes del interferograma.
        eap_m = _necesita_eap(master_zip)
        eap_s = _necesita_eap(slave_zip)
        if eap_m or eap_s:
            log.info("Corrección EAP: master=%s, slave=%s "
                     "(imágenes IPF<%.2f, transición Sentinel-1 de abr-2015)",
                     eap_m, eap_s, _IPF_UMBRAL_EAP)
        nodo_eap_m = _EAP_NODO.format(nid="EapM", src="OrbitM") if eap_m else ""
        nodo_eap_s = _EAP_NODO.format(nid="EapS", src="OrbitS") if eap_s else ""

        xml_a = trabajo / "grafo_a.xml"
        xml_a.write_text(_GRAFO_A.format(
            master=master_zip, slave=slave_zip,
            subswath=cfg.SUBSWATH, pol=cfg.POLARIZACION,
            burst_ini_m=bm[0], burst_fin_m=bm[1],
            burst_ini_s=bs[0], burst_fin_s=bs[1],
            eap_m=nodo_eap_m, eap_s=nodo_eap_s,
            fuente_m="EapM" if eap_m else "OrbitM",
            fuente_s="EapS" if eap_s else "OrbitS",
            dem=cfg.DEM, rg_looks=cfg.ML_RG_LOOKS, az_looks=cfg.ML_AZ_LOOKS,
            alpha=cfg.GOLDSTEIN_ALPHA, aoi=cfg.AOI_WKT,
            wrapped=wrapped, snaphu_dir=snaphu_dir,
        ), encoding="utf-8")
        _gpt(xml_a)

    # ── SNAPHU: desenrollado de fase ────────────────────────────────────────
    unw_hdr = _correr_snaphu(snaphu_dir, wrapped)

    # ── Grafo B: importación + desplazamiento + terrain correction ─────────
    nodo_coh, fuente_tc = "", "Disp"
    prod_wrapped = lector_dimap.abrir(wrapped)
    banda_coh = prod_wrapped.banda_por_clave("coh")
    if banda_coh is not None:
        nodo_coh = _NODO_COHERENCIA.format(banda_coh=banda_coh.nombre)
        fuente_tc = "Merge"

    xml_b = trabajo / "grafo_b.xml"
    xml_b.write_text(_GRAFO_B_BASE.format(
        wrapped=wrapped, unw_hdr=unw_hdr,
        nodo_coherencia=nodo_coh, fuente_tc=fuente_tc,
        dem=cfg.DEM, paso=cfg.PASO_GRADOS, final=final,
    ), encoding="utf-8")
    try:
        _gpt(xml_b)
    except RuntimeError:
        if fuente_tc == "Merge":
            # Reintento sin banda de coherencia (nombres de banda varían entre
            # versiones de SNAP); el flujo continúa solo con desplazamiento.
            log.warning("Grafo B falló con coherencia; reintentando sin ella.")
            xml_b.write_text(_GRAFO_B_BASE.format(
                wrapped=wrapped, unw_hdr=unw_hdr,
                nodo_coherencia="", fuente_tc="Disp",
                dem=cfg.DEM, paso=cfg.PASO_GRADOS, final=final,
            ), encoding="utf-8")
            _gpt(xml_b)
        else:
            raise

    if not final.exists():
        raise RuntimeError(f"gpt no produjo el archivo final {final}")
    return final


def limpiar_intermedios(par_id: str, conservar_final: bool) -> None:
    """Borra wrapped/snaphu (y opcionalmente el .dim final) de un par."""
    trabajo = cfg.TRABAJO_DIR / par_id
    if not trabajo.exists():
        return
    if conservar_final:
        for sub in ("snaphu",):
            shutil.rmtree(trabajo / sub, ignore_errors=True)
        for patron in ("*_wrapped.dim", "grafo_*.xml"):
            for p in trabajo.glob(patron):
                p.unlink(missing_ok=True)
        shutil.rmtree(trabajo / f"{par_id}_wrapped.data", ignore_errors=True)
    else:
        shutil.rmtree(trabajo, ignore_errors=True)
