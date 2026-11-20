#!/usr/bin/env python3
"""
Servidor UDP para recibir telemetría del ESP32-C6.

Uso:
    python udp_server.py [puerto]

Por defecto escucha en el puerto 5005.
Muestra los paquetes JSON recibidos y los guarda en un archivo CSV.
"""

import socket
import json
import csv
import sys
import os
from datetime import datetime

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 5005
CSV_FILE = f"telemetry_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"

def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", PORT))
    print(f"🎧 Servidor UDP escuchando en puerto {PORT}")
    print(f"📄 Guardando datos en: {CSV_FILE}")
    print("-" * 70)

    csv_created = False

    try:
        while True:
            data, addr = sock.recvfrom(1024)
            timestamp = datetime.now().isoformat()

            try:
                payload = json.loads(data.decode("utf-8"))
                print(f"[{timestamp}] ← {addr[0]}:{addr[1]}")
                print(f"  seq={payload.get('seq')}, mode={payload.get('mode')}, "
                      f"twt={payload.get('twt_active')}, rssi={payload.get('rssi')} dBm, "
                      f"heap={payload.get('heap_free')} B")

                # Guardar en CSV
                row = {"timestamp": timestamp, "src_ip": addr[0], **payload}
                if not csv_created:
                    with open(CSV_FILE, "w", newline="") as f:
                        writer = csv.DictWriter(f, fieldnames=row.keys())
                        writer.writeheader()
                        writer.writerow(row)
                    csv_created = True
                else:
                    with open(CSV_FILE, "a", newline="") as f:
                        writer = csv.DictWriter(f, fieldnames=row.keys())
                        writer.writerow(row)

            except (json.JSONDecodeError, UnicodeDecodeError):
                print(f"[{timestamp}] ← {addr[0]}:{addr[1]} (raw): {data}")

    except KeyboardInterrupt:
        print(f"\n\n✅ Servidor detenido. Datos guardados en {CSV_FILE}")
    finally:
        sock.close()

if __name__ == "__main__":
    main()
