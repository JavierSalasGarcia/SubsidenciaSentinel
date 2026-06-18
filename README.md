# SubsidenciaSentinel

Flujo reproducible para medir **subsidencia del terreno con InSAR (Sentinel-1)**:
desde identificar qué imágenes descargar hasta construir el **hipercubo** de
desplazamiento (serie temporal LOS por píxel) mediante SBAS.

Configurado para la **órbita relativa 41 descendente, Valle de Toluca (México)**,
pero **adaptable a cualquier zona** editando un único archivo de configuración
(ver [§ Adaptar a otra zona](#adaptar-a-otra-zona)).

El análisis posterior del hipercubo (fracturas/grietas/subsidencia diferencial)
vive en el repo aparte **AnalisisHipercubo**.

---

## Arquitectura

```
   CDSE (Copernicus)                 ESA SNAP + SNAPHU              numpy/h5py
        │                                   │                          │
        ▼                                   ▼                          ▼
1. IDENTIFICAR  ───►  2. DESCARGAR  ───►  3. PROCESAR PARES  ───►  4. HIPERCUBO
   (qué falta)         (.zip SLC)          (interferogramas)        (cubo_subsidencia.h5)
```

- **Solo dos herramientas externas**: ESA SNAP (`gpt`) y SNAPHU. Todo lo demás es
  Python puro (`numpy`, `h5py`, `psutil`, `requests`).
- **Reanudable**: el proceso se puede interrumpir y relanzar; continúa donde quedó
  (estado en SQLite + HDF5 incrementales).
- **Procesa de a 2 imágenes** (un par interferométrico) por vez para liberar RAM
  entre pares (apto para 32 GB).

---

## Requisitos

- Python 3.10+ con `pip install -r requirements.txt`.
- **ESA SNAP** (incluye `gpt`) — https://step.esa.int/main/download/snap-download/
  (SNAP 11+ para soporte Sentinel-1C/1D).
- **SNAPHU** — https://web.stanford.edu/group/radar/softwareandlinks/sw/snaphu/
- Cuenta gratuita en **Copernicus Data Space Ecosystem** (CDSE).

### Configuración inicial
1. `pip install -r requirements.txt`
2. Copia `.env.ejemplo` a `.env` y pon tus credenciales CDSE (o expórtalas como
   variables de entorno `CDSE_USER`, `CDSE_PASS`).
3. Edita `flujo/configuracion.py`: rutas de `gpt`/SNAPHU (`GPT_BIN`, `SNAPHU_BIN`),
   carpetas de imágenes (`RAW_DIRS`) y, si cambias de zona, el AOI (ver abajo).

---

## Uso

> En los ejemplos, `python` es tu intérprete (p. ej. el de tu entorno conda).
> Ejecuta los módulos `flujo.*` desde la raíz del repo.

### 1. Identificar qué descargar
```bash
# Construir el catálogo maestro de la órbita desde CDSE (una vez):
python descarga/generate_descargas_csv.py        # -> descargas.csv

# Ver qué imágenes faltan localmente (sin descargar nada):
python descarga/actualizar_imagenes.py --solo-listar

# Reporte de avance (catálogo vs. ya descargado):
python descarga/progress_report.py
```

### 2. Descargar
```bash
# Descarga lo que falte o esté corrupto (incluye S1A/S1B/S1C/S1D):
python descarga/actualizar_imagenes.py

# Opciones:
python descarga/actualizar_imagenes.py --solo-listar     # solo reportar
python descarga/actualizar_imagenes.py --fechas 20240101,20240113
python descarga/actualizar_imagenes.py --desde 20240101  # acota la consulta
python descarga/actualizar_imagenes.py --dias-atras 120  # ventana de N días
python descarga/actualizar_imagenes.py --max 5           # tope por corrida (protege disco)
```
- Un `.zip` < 1 GB se trata como **corrupto** y se re-descarga.
- Se detiene si el disco destino baja de 20 GB libres.

**Descarga distribuida (opcional)** entre varias PCs vía un coordinador web: usa
`descarga/descargador_cdse.py` con `MODO_DESCARGA=CLOUD` y un servidor que exponga
la API de cola (no incluido aquí; ver el repo original). En modo `LOCAL`
(por defecto) descarga de forma autónoma desde `descargas.csv`/CDSE.

**Monitoreo continuo**: programa `descarga/monitoreo_sentinel.bat` (Windows Task
Scheduler) para que descargue lo nuevo periódicamente (`--dias-atras 120`).

### 3. Procesar los pares (genera interferogramas)
```bash
python -m flujo.orquestador                 # procesa todos los pendientes
python -m flujo.orquestador --estado        # solo muestra el avance
python -m flujo.orquestador --max-pares 50  # por tandas
python -m flujo.orquestador --reintentar    # reintenta los que dieron ERROR
python -m flujo.orquestador --descanso 120  # pausa térmica entre pares (s)
python -m flujo.orquestador --redescargar-corruptas  # repara descargas corruptas y reintenta
```
Al arrancar sincroniza el catálogo con todas las carpetas `RAW_DIRS`
(re-apunta imágenes movidas) y planea la red de pares según `ENLACES_POR_IMAGEN`
y `PAR_MAX_DIAS`.

### 4. Construir el hipercubo
```bash
python -m flujo.orquestador --invertir      # -> hipercubo/cubo_subsidencia.h5
```
Inversión SBAS por bloques. Datasets de salida: `/desplazamiento (t,y,x)`,
`/velocidad (y,x)` [mm/año], `/coh_media`, `/mascara`, `/fechas`, `/lat`, `/lon`.

**Inversión robusta a errores de desenrollado (cycle slips)** — activable en
`configuracion.py` (`INVERSION_ROBUSTA=True`): si la red tiene redundancia
(`ENLACES_POR_IMAGEN >= 2`) corrige slips por **fase de cierre** (greedy por
píxel) + **IRLS L1** por interferograma. Con red en cadena (`=1`) es un no-op
seguro (usa mínimos cuadrados L2 estándar).

---

## Referencia de scripts

| Script | Qué hace | Opciones clave |
|---|---|---|
| `descarga/generate_descargas_csv.py` | Cataloga la órbita desde CDSE a `descargas.csv` | — |
| `descarga/actualizar_imagenes.py` | Detecta y descarga faltantes/nuevas/corruptas | `--solo-listar` `--fechas` `--desde` `--dias-atras` `--max` |
| `descarga/progress_report.py` | Reporte de avance de descargas | — |
| `descarga/descargador_cdse.py` | Descargador base (LOCAL/CLOUD); usado por los anteriores | env: `CDSE_USER/PASS`, `MODO_DESCARGA` |
| `flujo/identificar_bursts.py` | Identifica sub-swath/bursts que cubren el AOI | — |
| `flujo/orquestador.py` | Orquesta proceso de pares e inversión | `--estado` `--max-pares` `--reintentar` `--descanso` `--invertir` |

(`flujo/` contiene además los módulos internos: catálogo, procesamiento por par,
ingesta HDF5, inversión SBAS, lectores DIMAP/GeoTIFF — no se invocan directamente.)

---

## Adaptar a otra zona

Edita **`flujo/configuracion.py`**:

| Parámetro | Qué cambiar |
|---|---|
| `LAT_MIN/LAT_MAX`, `LON_MIN/LON_MAX` | Bounding box del nuevo AOI (WGS-84). Define `AOI_WKT`. |
| `SUBSWATH`, `POLARIZACION` | Sub-swath IW que cubre el AOI (verifica con `identificar_bursts`) y polarización. |
| `RAW_DIR`, `RAW_DIRS` | Carpetas donde guardar/buscar los `.zip`. |
| `GPT_BIN`, `SNAPHU_BIN` | Rutas a tus binarios de SNAP y SNAPHU. |
| `ENLACES_POR_IMAGEN`, `PAR_MAX_DIAS` | Densidad de la red SBAS (2-3 recomendado). |
| `PASO_GRADOS`, `DEM`, `ML_RG_LOOKS`, `ML_AZ_LOOKS` | Rejilla y multilooking. |

Y en **`descarga/descargador_cdse.py`** ajusta `AOI_WKT`, `TARGET_ORBIT`
(órbita relativa) y `DATE_START` para la consulta a CDSE. Mantén el AOI
**consistente** entre ambos archivos.

Pasos: 1) define el AOI; 2) `python -m flujo.identificar_bursts` para confirmar
sub-swath/órbita; 3) `generate_descargas_csv.py`; 4) descarga; 5) procesa; 6) cubo.

---

## Salidas (no versionadas)

```
descargas.csv                 catálogo maestro de la órbita
data/raw/*.zip                imágenes SLC descargadas
hipercubo/catalogo.db         estado de pares (SQLite)
hipercubo/interferogramas.h5  stack de pares procesados
hipercubo/cubo_subsidencia.h5 HIPERCUBO final
```
Todo lo anterior está en `.gitignore` (datos, no código).
