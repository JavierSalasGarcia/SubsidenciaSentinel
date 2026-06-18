"""
Genera un catálogo histórico detallado de imágenes Sentinel-1 SLC IW
para el Valle de Toluca desde el inicio de la misión (2014) hasta la actualidad.
Guarda los resultados en D:/Toluca/descargas.csv.
"""
import csv
import json
import os
import sys
import time
from pathlib import Path
import requests

EMAIL    = ""
PASSWORD = ""

CSV_PATH = Path("D:/Toluca/descargas.csv")

# Valle de Toluca
AOI_WKT = "POLYGON((-99.90 19.05,-99.32 19.05,-99.32 19.58,-99.90 19.58,-99.90 19.05))"
DATE_START = "2014-04-03T00:00:00.000Z" # Lanzamiento de Sentinel-1A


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


def fetch_historical_catalog(token: str) -> list[dict]:
    """Consulta recursivamente el catálogo completo de CDSE usando paginación."""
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
        "$top": 100 # paginado eficiente de 100 en 100
    }
    
    headers = {"Authorization": f"Bearer {token}"}
    all_products = []
    page_count = 0
    
    print("Iniciando consulta histórica al catálogo CDSE (desde 2014)...")
    
    while url:
        page_count += 1
        print(f"  Descargando página {page_count}... (Productos acumulados: {len(all_products)})")
        
        for attempt in range(4):
            try:
                r = requests.get(url, params=params, headers=headers, timeout=60)
                r.raise_for_status()
                data = r.json()
                break
            except Exception as e:
                wait = 2 ** (attempt + 1)
                print(f"    Error cargando página {page_count} (intento {attempt+1}/4): {e}. Reintentando en {wait}s...")
                time.sleep(wait)
        else:
            print("    Error crítico: No se pudo completar la carga del catálogo completo.")
            sys.exit(1)
            
        value = data.get("value", [])
        all_products.extend(value)
        
        # Paginación
        url = data.get("@odata.nextLink")
        params = None # OData nextLink ya contiene todos los parámetros necesarios
        
    print(f"\n¡Consulta completada! Se recuperaron {len(all_products)} registros en total.")
    return all_products


def save_to_csv(products: list[dict]):
    """Procesa los productos y los guarda en formato CSV."""
    print(f"Procesando atributos y guardando catálogo en: {CSV_PATH}")
    
    fieldnames = [
        "Filename",
        "Product_ID",
        "Acquisition_Date",
        "Size_GB",
        "Online_Status",
        "Relative_Orbit",
        "Orbit_Direction",
        "Polarisation"
    ]
    
    with open(CSV_PATH, "w", newline="", encoding="utf-8") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()
        
        for p in products:
            size_bytes = p.get("ContentLength", 0)
            size_gb = round(size_bytes / (1024 ** 3), 3)
            
            acq_date = p.get("ContentDate", {}).get("Start", "N/A")
            
            # Atributos expandidos
            rel_orbit = get_attribute(p, "relativeOrbitNumber")
            orbit_dir = get_attribute(p, "orbitDirection")
            pol = get_attribute(p, "polarisationChannels")
            
            writer.writerow({
                "Filename": p.get("Name", "N/A"),
                "Product_ID": p.get("Id", "N/A"),
                "Acquisition_Date": acq_date,
                "Size_GB": size_gb,
                "Online_Status": "ONLINE" if p.get("Online", False) else "OFFLINE",
                "Relative_Orbit": rel_orbit if rel_orbit is not None else "N/A",
                "Orbit_Direction": orbit_dir if orbit_dir is not None else "N/A",
                "Polarisation": pol if pol is not None else "N/A"
            })
            
    print("Archivo CSV guardado con éxito.")


def print_statistics(products: list[dict]):
    """Calcula y muestra estadísticas avanzadas en consola."""
    print("\n" + "=" * 50)
    print("  ESTADÍSTICAS DEL CATÁLOGO HISTÓRICO TOLUCA")
    print("=" * 50)
    
    total_images = len(products)
    total_bytes = sum(p.get("ContentLength", 0) for p in products)
    total_gb = total_bytes / (1024 ** 3)
    total_tb = total_gb / 1024
    
    online_count = sum(1 for p in products if p.get("Online", False))
    offline_count = total_images - online_count
    
    # Agrupar por órbita relativa y dirección
    orbits = {}
    for p in products:
        rel_orbit = get_attribute(p, "relativeOrbitNumber")
        orbit_dir = get_attribute(p, "orbitDirection")
        if rel_orbit is not None and orbit_dir is not None:
            key = f"Órbita {rel_orbit} ({orbit_dir})"
            orbits[key] = orbits.get(key, 0) + 1
            
    print(f"Total de imágenes encontradas:  {total_images}")
    print(f"Tamaño total estimado:          {total_gb:.2f} GB ({total_tb:.2f} TB)")
    print(f"Imágenes ONLINE (inmediatas):   {online_count} ({online_count/total_images*100:.1f}%)")
    print(f"Imágenes OFFLINE (a solicitar):  {offline_count} ({offline_count/total_images*100:.1f}%)")
    
    print("\nDistribución por Órbita Relativa:")
    # Ordenar órbitas por cantidad de imágenes descendente
    sorted_orbits = sorted(orbits.items(), key=lambda x: x[1], reverse=True)
    for orbit_name, count in sorted_orbits[:8]: # Mostrar las top 8 órbitas
        print(f"  - {orbit_name}: {count} imágenes")
    print("=" * 50)


def main():
    try:
        token = get_token(EMAIL, PASSWORD)
        products = fetch_historical_catalog(token)
        save_to_csv(products)
        print_statistics(products)
    except Exception as e:
        print(f"\nError en la ejecución del script: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
