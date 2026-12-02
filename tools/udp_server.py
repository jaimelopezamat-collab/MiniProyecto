#!/usr/bin/env python3
"""
Servidor UDP para recibir telemetría del ESP32-C6.

Uso:
    python udp_server.py [puerto]

Por defecto escucha en el puerto 5005.
Muestra cada JSON recibido y el tiempo transcurrido desde el anterior
(comprueba que la telemetría llega cada ~5 s en todos los modos), lo guarda
en un CSV y, al pulsar Ctrl+C, imprime un resumen por modo.
"""

import csv
import json
import socket
import statistics
import sys
import time
from datetime import datetime

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 5005
CSV_FILE = f"telemetry_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
FIELDS = ["timestamp", "src_ip", "dt_s", "device", "seq", "mode", "phy",
          "twt_active", "uptime_ms", "heap_free", "rssi", "awake_pct", "wakeups_s", "est_ma"]


def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", PORT))
    print(f"🎧 Servidor UDP escuchando en puerto {PORT}")
    print(f"📄 Guardando datos en: {CSV_FILE}")
    print("   (si no llega nada: permite Python en el cortafuegos de Windows)")
    print("-" * 78)

    last_arrival = {}   # ip -> instante de llegada del último paquete
    last_seq = {}       # ip -> último seq (para detectar pérdidas/reinicios)
    per_mode = {}       # modo -> {"dt": [...], "rssi": [...], "lost": n, "phy": set()}

    with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        try:
            while True:
                data, addr = sock.recvfrom(1024)
                now = time.monotonic()
                ts = datetime.now().isoformat(timespec="milliseconds")
                ip = addr[0]

                try:
                    p = json.loads(data.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    print(f"[{ts}] ← {ip}:{addr[1]} (no JSON): {data!r}")
                    continue

                mode = p.get("mode", "?")
                seq = p.get("seq")
                st = per_mode.setdefault(mode, {"n": 0, "dt": [], "rssi": [], "lost": 0,
                                                "phy": set()})
                st["n"] += 1

                dt = None
                note = ""
                prev_seq = last_seq.get(ip)
                if prev_seq is not None and isinstance(seq, int):
                    if seq == prev_seq + 1:
                        dt = now - last_arrival[ip]
                        st["dt"].append(dt)
                    elif seq > prev_seq + 1:
                        st["lost"] += seq - prev_seq - 1
                        note = f"  ⚠ perdidos {seq - prev_seq - 1} paquetes"
                    else:
                        note = "  ↺ reinicio del ESP32 (cambio de modo)"
                last_arrival[ip] = now
                last_seq[ip] = seq

                if isinstance(p.get("rssi"), int):
                    st["rssi"].append(p["rssi"])
                st["phy"].add(p.get("phy"))

                dt_str = f"{dt:5.2f} s" if dt is not None else "  —   "
                print(f"[{ts}] ← {ip}  Δt={dt_str}  seq={seq}  mode={mode}  "
                      f"phy={p.get('phy')}  twt={p.get('twt_active')}  "
                      f"rssi={p.get('rssi')} dBm{note}")

                writer.writerow({"timestamp": ts, "src_ip": ip,
                                 "dt_s": f"{dt:.3f}" if dt is not None else "", **p})
                f.flush()

        except KeyboardInterrupt:
            pass
        finally:
            sock.close()

    print("\n" + "=" * 78)
    print("  RESUMEN POR MODO")
    print("=" * 78)
    print(f"  {'Modo':<18}{'Paquetes':>9}{'Δt medio':>10}{'Δt máx':>9}{'Perdidos':>10}"
          f"{'RSSI med':>10}  PHY")
    for mode, st in per_mode.items():
        dts = st["dt"]
        mean_dt = f"{statistics.fmean(dts):.2f} s" if dts else "—"
        max_dt = f"{max(dts):.2f} s" if dts else "—"
        rssi = f"{statistics.fmean(st['rssi']):.0f}" if st["rssi"] else "—"
        phys = ",".join(sorted(str(x) for x in st["phy"]))
        print(f"  {mode:<18}{st['n']:>9}{mean_dt:>10}{max_dt:>9}{st['lost']:>10}"
              f"{rssi:>10}  {phys}")
    print(f"\n✅ Servidor detenido. Datos guardados en {CSV_FILE}")


if __name__ == "__main__":
    main()
