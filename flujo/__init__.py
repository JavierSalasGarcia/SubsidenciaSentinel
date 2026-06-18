"""Flujo consolidado InSAR – Valle de Toluca.

Paquete autosuficiente (numpy + h5py + psutil) que orquesta:
  catálogo → procesamiento por pares (SNAP gpt + SNAPHU) → ingesta HDF5 →
  inversión SBAS → hipercubo → consulta local / exportación de mapas.
"""
