"""
Configuración centralizada del flujo consolidado InSAR – Valle de Toluca.

Único archivo que el usuario necesita editar. Todos los demás módulos del
paquete `flujo` leen sus parámetros de aquí.

Filosofía del flujo:
  - Solo dos herramientas externas imprescindibles: ESA SNAP (gpt.exe) y
    SNAPHU. Todo lo demás es Python puro (numpy, h5py, psutil).
  - Procesamiento por lotes de 2 imágenes (un par interferométrico) a la vez,
    cada par en un subproceso gpt independiente para que la RAM se libere
    completamente entre pares (crítico con 32 GB de RAM).
  - Los resultados se van escribiendo de forma incremental en una base
    consolidada (SQLite + HDF5), de modo que el proceso es reanudable en
    cualquier momento.
"""

from pathlib import Path

# ---------------------------------------------------------------------------
# Rutas principales
# ---------------------------------------------------------------------------
RAW_DIR = Path("D:/data/raw")                 # destino de descargas NUEVAS (.zip SLC)
# Carpetas donde el catálogo busca imágenes ya descargadas (todas se escanean;
# una carpeta que no exista o no esté conectada se omite sin error). Las
# descargas nuevas siguen yendo a RAW_DIR.
RAW_DIRS = [
    RAW_DIR,
    Path("C:/data/raw"),                      # imágenes movidas para liberar D:
    Path("F:/data/raw"),                      # disco externo: copias de PC-Omar/Micho-lap/Micha_lap
]
BASE_DIR = Path("D:/Toluca")
TRABAJO_DIR = BASE_DIR / "flujo_trabajo"      # intermedios por par (se borran)
SALIDA_DIR = BASE_DIR / "hipercubo"           # productos consolidados
EXPORT_DIR = SALIDA_DIR / "exportaciones"     # mapas exportados (shp/asc/csv)

DB_PATH = SALIDA_DIR / "catalogo.db"          # catálogo SQLite (estado de pares)
STACK_H5 = SALIDA_DIR / "interferogramas.h5"  # stack consolidado de pares
CUBO_H5 = SALIDA_DIR / "cubo_subsidencia.h5"  # hipercubo final (t, lat, lon)
LOG_PATH = BASE_DIR / "flujo_pipeline.log"

# ---------------------------------------------------------------------------
# Herramientas externas (las únicas dos del flujo)
# ---------------------------------------------------------------------------
# Ruta al gpt.exe de ESA SNAP. Ajustar si SNAP está en otra carpeta.
GPT_BIN = r"C:\Program Files\esa-snap\bin\gpt.exe"
# Binario de SNAPHU (en PATH o ruta absoluta).
SNAPHU_BIN = r"D:\Toluca\herramientas\snaphu\snaphu-v2.0.4_win64\bin\snaphu.exe"
SNAPHU_TIMEOUT_SEC = 7200

# Recursos para gpt (JVM de SNAP). Con 32 GB de RAM totales se recomienda
# dejar la mitad al sistema:  -c = caché de tiles, -q = hilos en paralelo.
# Nota: el tope de memoria de la JVM se fija en <SNAP>/bin/gpt.vmoptions
# (línea -Xmx). Se recomienda -Xmx14G en esta máquina.
GPT_CACHE = "4G"
GPT_HILOS = 6

# ---------------------------------------------------------------------------
# Área de interés – Valle de Toluca (WGS-84)
# ---------------------------------------------------------------------------
LAT_MIN, LAT_MAX = 19.050, 19.583
LON_MIN, LON_MAX = -99.900, -99.317

AOI_WKT = (
    f"POLYGON(({LON_MIN} {LAT_MIN}, {LON_MAX} {LAT_MIN}, "
    f"{LON_MAX} {LAT_MAX}, {LON_MIN} {LAT_MAX}, {LON_MIN} {LAT_MIN}))"
)

# ---------------------------------------------------------------------------
# Rejilla canónica del hipercubo
# ---------------------------------------------------------------------------
# Todos los pares se geocodifican a EPSG:4326 con este paso y alineados a la
# rejilla estándar de SNAP (alignToStandardGrid, origen 0,0), de modo que
# todos los productos comparten exactamente la misma rejilla. Los ejes
# lat/lon definitivos del hipercubo se fijan con el primer par ingerido y
# quedan guardados en interferogramas.h5; los siguientes pares se encajan
# por desplazamiento entero de filas/columnas (sin remuestreo).
PASO_GRADOS = 1.0e-4          # ~11 m en el ecuador, ~10.5 m en Toluca

# ---------------------------------------------------------------------------
# Parámetros Sentinel-1 (ajustar tras identificar la geometría con SNAP Desktop)
# ---------------------------------------------------------------------------
# Sub-swath que cubre el AOI (verificable con: python -m flujo.identificar_bursts)
# En la órbita 41 descendente, IW1 cubre el 100% del Valle de Toluca.
# El RANGO DE BURSTS se calcula automáticamente POR IMAGEN al procesar cada
# par (los frames no están anclados al mismo punto de la órbita en todo el
# catálogo, así que el rango cambia de una fecha a otra).
SUBSWATH = "IW1"
POLARIZACION = "VV"

# ---------------------------------------------------------------------------
# Red de pares interferométricos
# ---------------------------------------------------------------------------
# ENLACES_POR_IMAGEN = 1 → cadena simple (cada imagen con la siguiente: 504
# pares para 505 imágenes). Subir a 2 o 3 añade redundancia SBAS (mejor
# calidad de inversión) a costa de duplicar/triplicar el tiempo de proceso.
ENLACES_POR_IMAGEN = 2
PAR_MAX_DIAS = 90       # no formar pares con separación temporal mayor

# ---------------------------------------------------------------------------
# Parámetros de procesamiento SNAP (idénticos al pipeline original)
# ---------------------------------------------------------------------------
DEM = "SRTM 3Sec"
ML_RG_LOOKS = 4
ML_AZ_LOOKS = 1
GOLDSTEIN_ALPHA = 0.8

# ---------------------------------------------------------------------------
# Gestión de memoria y disco
# ---------------------------------------------------------------------------
MIN_RAM_LIBRE_GB = 6.0       # mínimo para arrancar un par
ESPERA_RAM_SEG = 60          # espera si no hay RAM y reintenta una vez

# Pausa térmica entre pares: tras cada par, el flujo descansa estos segundos
# para que la CPU se enfríe en sesiones largas (0 = sin pausa). Se puede
# sobrescribir en cada corrida con  --descanso SEG.
DESCANSO_ENTRE_PARES_SEG = 0
BORRAR_INTERMEDIOS = True    # borrar wrapped/snaphu tras ingesta correcta
CONSERVAR_DIM_FINAL = False  # True conserva el *_Disp_TC.dim de cada par
                             # (el dato ya queda dentro de interferogramas.h5)

# Archivado de imágenes SLC ya consumidas (para liberar D:, que no alcanza para
# las 505 imágenes). Una imagen se archiva SOLO cuando TODOS sus pares están
# INGERIDOS (así respeta automáticamente ENLACES_POR_IMAGEN). Se MUEVE (no se
# borra) a PROCESADOS_DIR y se actualiza su ruta en el catálogo, de modo que si
# el disco externo está conectado el pipeline puede leerla desde ahí sin
# restaurar. El respaldo a otro disco es un paso aparte (flujo.archivar --respaldar).
# Ponlo en True cuando tengas listo el disco externo para respaldar; mientras
# tanto queda DESACTIVADO para no mover imágenes antes de poder respaldarlas.
ARCHIVAR_IMAGENES_USADAS = False
PROCESADOS_DIR = Path("D:/data/procesados")

# ---------------------------------------------------------------------------
# Calidad / inversión SBAS
# ---------------------------------------------------------------------------
COH_REFERENCIA = 0.6     # píxeles con coh >= este valor definen la referencia
                         # espacial (se resta la mediana de cada interferograma)
COH_MASCARA = 0.30       # coherencia media mínima para considerar un píxel válido
FRAC_PARES_VALIDOS = 0.90  # fracción mínima de pares con dato en el píxel
BLOQUE_FILAS = 128       # filas procesadas por bloque en la inversión

# Inversión robusta a errores de desenrollado de fase (cycle slips). Combina:
#  1) corrección por FASE DE CIERRE: usa la inconsistencia del sistema
#     sobredeterminado (residuo = A·u − d) para "resnappear" cada par al entero
#     de ciclos más cercano (solo desvíos ≥ ½ ciclo; el ruido sub-ciclo no se toca);
#  2) IRLS L1 por interferograma: baja el peso de los pares crónicamente malos.
# REQUIERE redundancia (ENLACES_POR_IMAGEN ≥ 2). Sobre una red en cadena (sin
# lazos) es un no-op automático, así que es seguro dejarlo activo siempre.
INVERSION_ROBUSTA = True
SLIP_ITER = 8            # iteraciones de corrección de slips (greedy: corrige el
                         # par de mayor residuo por píxel en cada una)
IRLS_ITER = 4            # iteraciones de IRLS L1 por par

# ---------------------------------------------------------------------------
# Autodiagnóstico y autorreparación de "frames incorrectos"
# ---------------------------------------------------------------------------
# Cuando un par falla porque una imagen no cubre el AOI (slice/frame equivocado),
# el procesador busca la carta correcta y, si esto está activo, la repara solo
# (pone el slice malo en cuarentena, descarga el correcto si falta y actualiza el
# catálogo). Todo queda en el log de auditoría D:/Toluca/auditoria_cartas.log.
AUTODIAGNOSTICO_REPARA = True     # reparar automáticamente al detectar el error
AUTODIAGNOSTICO_DESCARGA = True   # permitir descargar el frame correcto si falta
                                  # (un SLC pesa ~7.5 GB; ponlo en False para que
                                  #  solo repare con lo ya descargado)

# ---------------------------------------------------------------------------
# Servidor de consulta local
# ---------------------------------------------------------------------------
WEB_PUERTO = 8765
