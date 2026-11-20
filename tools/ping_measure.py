#!/usr/bin/env python3
"""
Medidor de RTT (latencia) mediante ICMP ping al ESP32-C6.

Uso:
    python ping_measure.py <IP_ESP32> [num_pings] [intervalo_seg]

Ejemplo:
    python ping_measure.py 192.168.1.50 50 1

Genera un archivo CSV con las mediciones de RTT para cada modo de energía.
"""

import subprocess
import sys
import re
import csv
import time
from datetime import datetime

def ping_host(ip, count=50, interval=1.0):
    """Ejecuta ping y extrae los RTTs individuales."""
    rtts = []
    try:
        # macOS/Linux: ping -c count -i interval
        cmd = ["ping", "-c", str(count), "-i", str(interval), ip]
        print(f"🏓 Ejecutando: {' '.join(cmd)}")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)

        for line in proc.stdout:
            line = line.strip()
            if "time=" in line:
                match = re.search(r"time[=<]\s*([\d.]+)\s*ms", line)
                if match:
                    rtt = float(match.group(1))
                    rtts.append(rtt)
                    print(f"  ping #{len(rtts):3d}: {rtt:8.2f} ms")
            elif "timeout" in line.lower() or "unreachable" in line.lower():
                rtts.append(None)
                print(f"  ping #{len(rtts):3d}: TIMEOUT")

        proc.wait()

    except FileNotFoundError:
        print("❌ Error: comando 'ping' no encontrado")
        sys.exit(1)

    return rtts

def compute_stats(rtts):
    """Calcula estadísticas de los RTTs."""
    valid = [r for r in rtts if r is not None]
    if not valid:
        return {"min": None, "max": None, "avg": None, "loss_pct": 100.0, "count": len(rtts)}

    return {
        "min":      min(valid),
        "max":      max(valid),
        "avg":      sum(valid) / len(valid),
        "loss_pct": (1 - len(valid) / len(rtts)) * 100 if rtts else 0,
        "count":    len(rtts),
    }

def main():
    if len(sys.argv) < 2:
        print("Uso: python ping_measure.py <IP_ESP32> [num_pings] [intervalo_seg]")
        sys.exit(1)

    ip       = sys.argv[1]
    count    = int(sys.argv[2]) if len(sys.argv) > 2 else 50
    interval = float(sys.argv[3]) if len(sys.argv) > 3 else 1.0

    modes = ["ACTIVO", "MODEM-SLEEP", "TWT"]

    csv_file = f"ping_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    summary = []

    for mode in modes:
        print(f"\n{'='*60}")
        print(f"  Modo: {mode}")
        print(f"  Coloca los GPIOs en la posición correspondiente y presiona Enter")
        print(f"{'='*60}")
        input("  >>> Presiona Enter cuando esté listo... ")

        time.sleep(2)  # Esperar estabilización

        rtts = ping_host(ip, count, interval)
        stats = compute_stats(rtts)

        summary.append({
            "mode":     mode,
            "count":    stats["count"],
            "min_ms":   stats["min"],
            "max_ms":   stats["max"],
            "avg_ms":   stats["avg"],
            "loss_pct": stats["loss_pct"],
        })

        print(f"\n  📊 Resultados {mode}:")
        if stats["avg"] is not None:
            print(f"     RTT min={stats['min']:.2f} ms, avg={stats['avg']:.2f} ms, "
                  f"max={stats['max']:.2f} ms")
        print(f"     Pérdida: {stats['loss_pct']:.1f}%")

        # Guardar RTTs individuales
        with open(csv_file, "a", newline="") as f:
            writer = csv.writer(f)
            if f.tell() == 0:
                writer.writerow(["mode", "ping_num", "rtt_ms"])
            for i, rtt in enumerate(rtts):
                writer.writerow([mode, i + 1, rtt if rtt is not None else "TIMEOUT"])

    # Resumen final
    print(f"\n{'='*60}")
    print(f"  TABLA COMPARATIVA DE LATENCIA (RTT)")
    print(f"{'='*60}")
    print(f"  {'Modo':<15} {'Min (ms)':>10} {'Avg (ms)':>10} {'Max (ms)':>10} {'Pérdida':>10}")
    print(f"  {'-'*55}")
    for s in summary:
        min_str = f"{s['min_ms']:.2f}" if s['min_ms'] is not None else "N/A"
        avg_str = f"{s['avg_ms']:.2f}" if s['avg_ms'] is not None else "N/A"
        max_str = f"{s['max_ms']:.2f}" if s['max_ms'] is not None else "N/A"
        print(f"  {s['mode']:<15} {min_str:>10} {avg_str:>10} {max_str:>10} {s['loss_pct']:>9.1f}%")

    print(f"\n  📄 Datos detallados guardados en: {csv_file}")

if __name__ == "__main__":
    main()
