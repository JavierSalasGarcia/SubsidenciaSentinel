"""
Descargador Resiliente de Imágenes Sentinel-1 SLC IW (Órbita 41) para Toluca.
Características:
- Soporte de Doble Modo de Trabajo:
  * "CLOUD": Coordinado centralmente vía API con Hostinger para descargar en paralelo en varias PCs sin duplicar.
  * "LOCAL": Comportamiento clásico offline usando archivos locales de catálogo e historial.
- Autenticación segura mediante OIDC Password Grant.
- Filtro estricto por Órbita Relativa 41 (Descendente).
- Verificación automática de integridad física de archivos ZIP (testzip).
"""
import json
import os
import sys
import time
import zipfile
import socket
from pathlib import Path
import requests


def _cargar_env() -> None:
    """Carga un archivo .env (clave=valor) de la carpeta del script o del repo,
    si existe, hacia las variables de entorno. Evita depender de python-dotenv.
    El .env NO se versiona (está en .gitignore); cada máquina pone el suyo."""
    aqui = Path(__file__).resolve()
    for d in (aqui.parent, aqui.parent.parent):
        f = d / ".env"
        if f.exists():
            for linea in f.read_text(encoding="utf-8").splitlines():
                linea = linea.strip()
                if linea and not linea.startswith("#") and "=" in linea:
                    k, v = linea.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
            break


_cargar_env()

# ===========================================================================
# 1. CONFIGURACIÓN DEL USUARIO
# ===========================================================================
EMAIL    = os.environ.get("CDSE_USER", "")   # ADAPTAR: usuario Copernicus
PASSWORD = os.environ.get("CDSE_PASS", "")   # ADAPTAR: contrasena Copernicus

# ---------------------------------------------------------------------------
# MODO DE TRABAJO (LOCAL o CLOUD)
# ---------------------------------------------------------------------------
# - "CLOUD": Se comunica en tiempo real con tu servidor web de Hostinger para pedir
#            e informar de las descargas en paralelo entre varias PCs.
# - "LOCAL": Comportamiento clásico aislado con archivo CSV e historial local.
MODE = os.environ.get("MODO_DESCARGA", "LOCAL") 

# Configuración del servidor de Hostinger (Requerido únicamente si MODE = os.environ.get("MODO_DESCARGA", "LOCAL"))
API_URL = "https://TU-DOMINIO/api.php" 
API_KEY = os.environ.get("COORD_API_KEY", "")

# Nombre identificador único de este ordenador para monitorearlo en el Dashboard
WORKER_NAME = os.environ.get("WORKER_NAME", "PC-1")

# ---------------------------------------------------------------------------
# CONFIGURACIÓN DE ALMACENAMIENTO LOCAL
# ---------------------------------------------------------------------------
RAW_DIR      = Path("D:/data/raw")
HISTORY_FILE = Path("D:/Toluca/downloaded_history.txt")

RAW_DIR.mkdir(parents=True, exist_ok=True)
HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)

# Parámetros de Toluca
AOI_WKT = "POLYGON((-99.90 19.05,-99.32 19.05,-99.32 19.58,-99.90 19.58,-99.90 19.05))"
DATE_START = "2014-04-03T00:00:00.000Z"
TARGET_ORBIT = 41
MAX_DOWNLOADS = 510  # Límite alto para descargas por sesión


# ===========================================================================
# 2. FUNCIONES DE APOYO Y AUTENTICACIÓN CDSE
# ===========================================================================

def load_history() -> set[str]:
    """Carga el historial de descargas validadas desde el archivo de texto (Solo en modo LOCAL)."""
    history = set()
    if HISTORY_FILE.exists():
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            for line in f:
                name = line.strip()
                if name:
                    history.add(name)
    print(f"Cargado historial de descargas local: {len(history)} archivos registrados.")
    return history


def record_to_history(filename: str):
    """Registra una descarga exitosa en el archivo de historial local (Solo en modo LOCAL)."""
    with open(HISTORY_FILE, "a", encoding="utf-8") as f:
        f.write(f"{filename}\n")
    print(f"  [HISTORIAL] Registrado en historial local: {filename}")


def get_token(email: str, password: str) -> str:
    """Obtiene un token de acceso OIDC mediante el flujo password."""
    url = "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
    data = {
        "grant_type": "password",
        "client_id": "cdse-public",
        "username": email,
        "password": password,
    }
    print("Autenticando en CDSE...")
    r = requests.post(url, data=data, timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


def get_attribute(product: dict, name: str):
    """Extrae el valor de un atributo expandido por su nombre."""
    for att in product.get("Attributes", []):
        if att.get("Name") == name:
            return att.get("Value")
    return None


def search_orbit_products(token_container: dict) -> list[dict]:
    """Busca imágenes de la Órbita 41 locales o en CDSE (Solo en modo LOCAL)."""
    csv_path = Path("D:/Toluca/descargas.csv")
    
    if csv_path.exists():
        print(f"Cargando catálogo local desde: {csv_path.name}...")
        all_products = []
        import csv
        with open(csv_path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get("Relative_Orbit") == str(TARGET_ORBIT):
                    name = row["Filename"].replace(".SAFE", "")
                    all_products.append({
                        "Name": name,
                        "Id": row["Product_ID"]
                    })
        print(f"¡Éxito! Se cargaron {len(all_products)} imágenes de la Órbita {TARGET_ORBIT} de forma instantánea.")
        return all_products
        
    print(f"Catálogo local no encontrado. Iniciando consulta online en CDSE...")
    url = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products"
    params = {
        "$filter": (
            "Collection/Name eq 'SENTINEL-1' "
            "and Attributes/OData.CSC.StringAttribute/any("
            "  att:att/Name eq 'productType' "
            "  and att/OData.CSC.StringAttribute/Value eq 'IW_SLC__1S') "
            f"and OData.CSC.Intersects(area=geography'SRID=4326;{AOI_WKT}') "
            f"and ContentDate/Start gt {DATE_START}"
        ),
        "$orderby": "ContentDate/Start asc",
        "$expand": "Attributes",
        "$top": 100
    }
    
    headers = {"Authorization": f"Bearer {token_container['token']}"}
    all_products = []
    
    while url:
        r = requests.get(url, params=params, headers=headers, timeout=60)
        r.raise_for_status()
        data = r.json()
        
        for p in data.get("value", []):
            rel_orbit = get_attribute(p, "relativeOrbitNumber")
            if rel_orbit == TARGET_ORBIT:
                all_products.append(p)
                
        url = data.get("@odata.nextLink")
        params = None
        
    return all_products


# ===========================================================================
# 3. VERIFICACIÓN Y DESCARGA FÍSICA
# ===========================================================================

def verify_zip_integrity(filepath: Path) -> bool:
    """Verifica si un archivo ZIP es íntegro mediante la lectura interna de checksums."""
    print(f"  [INTEGRIDAD] Verificando estructura física de: {filepath.name}...")
    try:
        if not filepath.exists():
            return False
        if filepath.stat().st_size < 100 * 1024 * 1024:
            print(f"  [INTEGRIDAD] Error: El archivo es demasiado pequeño ({filepath.stat().st_size / (1024**2):.1f} MB).")
            return False
            
        with zipfile.ZipFile(filepath) as zf:
            if zf.testzip() is None:
                print("  [INTEGRIDAD] ¡ÉXITO! El archivo ZIP es 100% válido y libre de corrupción.")
                return True
            else:
                print("  [INTEGRIDAD] ERROR: Checksum dañado o corrupción interna detectada en el ZIP.")
                return False
    except Exception as e:
        print(f"  [INTEGRIDAD] ERROR al abrir el archivo ZIP: {e}")
        return False


def download_product(product_id: str, filename: str, token_container: dict) -> bool:
    """Descarga un producto con reportes y verificación de integridad."""
    dest = RAW_DIR / f"{filename}.zip"
    print(f"  Iniciando descarga: {filename}")
    url = f"https://zipper.dataspace.copernicus.eu/odata/v1/Products({product_id})/$value"
    
    for attempt in range(4):
        try:
            if dest.exists():
                dest.unlink()
                
            with requests.get(
                url,
                headers={"Authorization": f"Bearer {token_container['token']}"},
                stream=True,
                timeout=300,
            ) as r:
                if r.status_code == 401:
                    print("    [401 Unauthorized] El token de CDSE ha expirado o es inválido. Renovando token...")
                    token_container["token"] = get_token(EMAIL, PASSWORD)
                    continue
                if r.status_code == 202:
                    print("    [OFFLINE] Producto offline, esperando restauración (60s)...")
                    time.sleep(60)
                    continue
                r.raise_for_status()
                
                total_size = int(r.headers.get('content-length', 0))
                downloaded = 0
                last_time = time.time()
                
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            
                            if downloaded % (10 * 1024 * 1024) < len(chunk) or (time.time() - last_time) > 0.5:
                                last_time = time.time()
                                done_mb = downloaded / (1024 * 1024)
                                if total_size > 0:
                                    total_mb = total_size / (1024 * 1024)
                                    percent = (downloaded / total_size) * 100
                                    bar_length = 30
                                    filled_length = int(round(bar_length * downloaded / float(total_size)))
                                    bar = '█' * filled_length + '-' * (bar_length - filled_length)
                                    sys.stdout.write(f"\r    Progreso: |{bar}| {percent:.1f}% ({done_mb:.1f}/{total_mb:.1f} MB)")
                                    sys.stdout.flush()
                                else:
                                    sys.stdout.write(f"\r    Progreso: {done_mb:.1f} MB descargados")
                                    sys.stdout.flush()
                # Nueva línea al concluir descarga con éxito o error de bucle
                print()
                                    
            if verify_zip_integrity(dest):
                return True
            else:
                print("  [DESCARGA] Eliminando archivo corrupto de descarga.")
                if dest.exists():
                    dest.unlink()
        except Exception as e:
            wait = 2 ** (attempt + 1)
            print(f"  Error en descarga (intento {attempt+1}/4): {e}. Reintentando en {wait}s...")
            time.sleep(wait)
            
    return False


# ===========================================================================
# 4. ORQUESTADOR CENTRAL
# ===========================================================================

def run_cloud_mode(token_container: dict):
    """Orquesta las descargas en base a la cola de trabajo de tu servidor en Hostinger (CLOUD)."""
    print(f"\n============================================================")
    print(f"   MODO CLOUD ACTIVO — Ordenador: {WORKER_NAME}")
    print(f"   Coordinando descargas en tiempo real con: {API_URL}")
    print(f"============================================================\n")

    # Validar si no se ha configurado la URL real
    if "tudominio.com" in API_URL:
        print("ERROR CRÍTICO: Debes reemplazar 'tudominio.com' por la URL real de tu sitio en Hostinger.")
        print("Abre este archivo con cualquier editor y cambia la variable API_URL.")
        sys.exit(1)

    success_downloads = 0
    headers = {"X-API-KEY": API_KEY}

    while success_downloads < MAX_DOWNLOADS:
        print("\nConsultando al coordinador web para obtener el siguiente producto...")
        
        try:
            # 1. Solicitar el siguiente producto a la API
            r = requests.post(
                f"{API_URL}?action=get_next",
                data={"relative_orbit": TARGET_ORBIT, "worker_name": WORKER_NAME},
                headers=headers,
                timeout=30
            )
            r.raise_for_status()
            res = r.json()
        except Exception as e:
            print(f"Error al conectar con la API de Hostinger: {e}")
            print("Reintentando consulta en 30 segundos...")
            time.sleep(30)
            continue

        if not res.get("success"):
            print(f"Error de la API: {res.get('error')}")
            break

        if not res.get("found"):
            print(f"\n[FINALIZADO] ¡Excelente! No quedan más imágenes pendientes en la cola central.")
            break

        filename   = res["filename"]
        product_id = res["product_id"]
        size_gb    = res["size_gb"]

        print(f"\nTrabajando en: {filename}.SAFE (~{size_gb} GB)")
        
        # 2. Descargar y validar el producto
        if download_product(product_id, filename, token_container):
            # Notificar éxito a la API
            print(f"  [API] Notificando descarga exitosa de: {filename}")
            try:
                r_comp = requests.post(
                    f"{API_URL}?action=complete",
                    data={"filename": filename, "worker_name": WORKER_NAME},
                    headers=headers,
                    timeout=30
                )
                r_comp.raise_for_status()
                success_downloads += 1
                print(f"✔ Descarga reportada y confirmada en la plataforma web.")
            except Exception as e:
                print(f"⚠️ Error al reportar éxito a la API (el archivo quedó descargado localmente): {e}")
        else:
            # Notificar fallo para liberar el archivo y que otra PC pueda tomarlo
            print(f"  [API] Notificando fallo. Liberando recurso en el servidor...")
            try:
                requests.post(
                    f"{API_URL}?action=fail",
                    data={"filename": filename, "worker_name": WORKER_NAME},
                    headers=headers,
                    timeout=30
                )
            except Exception as e:
                print(f"Error al reportar fallo a la API: {e}")

    print(f"\nEjecución finalizada. Nuevas imágenes descargadas: {success_downloads}")


def run_local_mode(token_container: dict):
    """Comportamiento clásico aislado con archivos locales (LOCAL)."""
    print(f"\n============================================================")
    print(f"   MODO LOCAL ACTIVO — Descargador Aislado")
    print(f"============================================================\n")

    history = load_history()
    products = search_orbit_products(token_container)
    
    if not products:
        print("No se encontraron imágenes en el catálogo.")
        sys.exit(1)
        
    success_downloads = 0
    skipped_count = 0
    
    for idx, p in enumerate(products, 1):
        name = p["Name"]
        dest = RAW_DIR / f"{name}.zip"
        
        if name in history:
            print(f"[{idx}/{len(products)}] {name} - Ya en historial local. Omitiendo.")
            skipped_count += 1
            continue
            
        if dest.exists():
            print(f"[{idx}/{len(products)}] {name} - Existe físicamente. Validando...")
            if verify_zip_integrity(dest):
                record_to_history(name)
                history.add(name)
                skipped_count += 1
                continue
            else:
                dest.unlink()
        
        if success_downloads >= MAX_DOWNLOADS:
            print(f"\nAlcanzado el límite de descargas de esta sesión ({MAX_DOWNLOADS}).")
            break
            
        print(f"\n[{idx}/{len(products)}] Procesando: {name}")
        if download_product(p["Id"], name, token_container):
            record_to_history(name)
            history.add(name)
            success_downloads += 1
            
    print(f"\nEjecución finalizada. Omitidas/Listas: {skipped_count} | Nuevas: {success_downloads}")


def main():
    try:
        token = get_token(EMAIL, PASSWORD)
        token_container = {"token": token}
        if MODE.upper() == "CLOUD":
            run_cloud_mode(token_container)
        else:
            run_local_mode(token_container)
    except Exception as e:
        print(f"\nError general en el orquestador: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
