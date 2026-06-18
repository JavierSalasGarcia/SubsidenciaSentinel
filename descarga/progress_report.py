"""
Muestra el progreso detallado de las descargas de la Órbita 41.
Compara el catálogo maestro 'descargas.csv' con el historial 'downloaded_history.txt'.
Guíalo ejecutando: python progress_report.py
"""
import csv
from pathlib import Path

CSV_PATH     = Path("D:/Toluca/descargas.csv")
HISTORY_PATH = Path("D:/Toluca/downloaded_history.txt")
TARGET_ORBIT = 41

def check_progress():
    if not CSV_PATH.exists():
        print(f"Error: No se encontró el archivo del catálogo en {CSV_PATH}")
        return
        
    # 1. Leer todas las imágenes de la órbita seleccionada del catálogo maestro
    orbit_images = {}
    with open(CSV_PATH, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("Relative_Orbit") == str(TARGET_ORBIT):
                name = row["Filename"].replace(".SAFE", "") # Normalizar nombre
                orbit_images[name] = {
                    "date": row["Acquisition_Date"],
                    "size_gb": float(row["Size_GB"])
                }
                
    total_orbit_images = len(orbit_images)
    total_orbit_size_gb = sum(img["size_gb"] for img in orbit_images.values())
    
    # 2. Leer las descargas completadas del historial persistente
    downloaded_names = set()
    if HISTORY_PATH.exists():
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            for line in f:
                name = line.strip().replace(".SAFE", "")
                if name:
                    downloaded_names.add(name)
                    
    # 3. Cruzar datos
    downloaded_count = 0
    downloaded_size_gb = 0.0
    downloaded_details = []
    
    pending_count = 0
    pending_size_gb = 0.0
    pending_details = []
    
    # Ordenar por fecha de adquisición
    sorted_images = sorted(orbit_images.items(), key=lambda x: x[1]["date"])
    
    for name, info in sorted_images:
        if name in downloaded_names:
            downloaded_count += 1
            downloaded_size_gb += info["size_gb"]
            downloaded_details.append((name, info["date"], info["size_gb"]))
        else:
            pending_count += 1
            pending_size_gb += info["size_gb"]
            pending_details.append((name, info["date"], info["size_gb"]))
            
    # 4. Imprimir Reporte Visual
    print("=" * 60)
    print(f"      REPORTE DE PROGRESO DE DESCARGAS - ÓRBITA {TARGET_ORBIT}")
    print("=" * 60)
    print(f"Total imágenes de la Órbita {TARGET_ORBIT}:  {total_orbit_images}")
    print(f"Tamaño total estimado:            {total_orbit_size_gb:.2f} GB ({total_orbit_size_gb/1024:.2f} TB)")
    print("-" * 60)
    
    percent_count = (downloaded_count / total_orbit_images * 100) if total_orbit_images > 0 else 0
    print(f"Imágenes DESCARGADAS:            {downloaded_count} / {total_orbit_images} ({percent_count:.2f}%)")
    print(f"Volumen descargado y validado:    {downloaded_size_gb:.2f} GB")
    print("-" * 60)
    print(f"Imágenes PENDIENTES:             {pending_count} / {total_orbit_images} ({100 - percent_count:.2f}%)")
    print(f"Volumen pendiente por descargar:  {pending_size_gb:.2f} GB ({pending_size_gb/1024:.2f} TB)")
    
    if downloaded_details:
        print("\nLista de Imágenes Descargadas:")
        for name, date, size in downloaded_details:
            # Mostrar solo YYYY-MM-DD
            short_date = date.split("T")[0]
            print(f"  [COMPLETADA] {short_date} | {size:.2f} GB | {name}.SAFE")
            
    if pending_details:
        print(f"\nPróximas imágenes pendientes (Top 5):")
        for name, date, size in pending_details[:5]:
            short_date = date.split("T")[0]
            print(f"  [PENDIENTE]  {short_date} | {size:.2f} GB | {name}.SAFE")
            
    print("=" * 60)

if __name__ == "__main__":
    check_progress()
