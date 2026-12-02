#!/usr/bin/env python3
"""
Medidor de RTT (latencia) mediante ICMP ping al ESP32-C6.

Sigue el apartado 5.2 del plan:
  - Lanza los ping de uno en uno.
  - Entre ping y ping espera un tiempo ALEATORIO (0..max_wait s). Con TWT, si el
    siguiente ping saliera justo al recibir la respuesta, llegaría siempre recién
    cerrada la ventana y mediría ~intervalo TWT en todos los casos. Con instantes
    aleatorios se muestrea bien la latencia real (media teórica = intervalo/2).
  - Tiempo de espera por ping de 10 s (mayor que el intervalo TWT de 5 s; el de
    Windows por defecto es 4 s y contaría como pérdida respuestas válidas).
  - Calcula media, mediana, p95, mínimo, máximo y pérdidas.

Uso:
    python ping_measure.py <IP_ESP32> [-n 50] [--max-wait 5] [--timeout 10]
                           [--modes all | MODO [MODO ...]]

Ejemplos:
    python ping_measure.py 192.168.1.50                  # los 5 modos, 50 ping
    python ping_measure.py 192.168.1.50 --modes WIFI6_ITWT -n 30

Genera:
    rtt_<fecha>.csv          → cada ping individual (modo, nº, rtt_ms)
    rtt_resumen_<fecha>.csv  → una fila por modo con las estadísticas
"""

import argparse
import csv
import math
import platform
import random
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime

MODES = [
    "WIFI4_ACTIVO",
    "WIFI4_MODEM_DTIM",
    "WIFI6_ACTIVO",
    "WIFI6_MODEM_DTIM",
    "WIFI6_ITWT",
]

IS_WINDOWS = platform.system().lower() == "windows"
IS_MAC = platform.system().lower() == "darwin"

# "time=12.3 ms" (Linux/macOS), "time=12ms" / "time<1ms" (Windows inglés),
# "tiempo=12ms" / "tiempo<1m" (Windows español: abrevia "ms" a "m" con "<1").
_RTT_RE = re.compile(r"(?:time|tiempo)\s*([=<])\s*([\d.,]+)\s*ms?\b", re.IGNORECASE)
_FAIL_WORDS = ("timeout", "timed out", "tiempo de espera", "unreachable",
               "inaccesible", "general failure", "error general")


def parse_ping_output(text):
    """Devuelve el RTT en ms de la salida de UN ping, o None si no hubo respuesta.

    Un RTT "<1 ms" se registra como 1.0 ms (cota superior: el ping de Windows no
    da más resolución).
    """
    for line in text.splitlines():
        m = _RTT_RE.search(line)
        if m:
            return float(m.group(2).replace(",", "."))
        if any(w in line.lower() for w in _FAIL_WORDS):
            return None
    return None


def ping_once(ip, timeout_s):
    """Envía un único ping y devuelve el RTT en ms, o None si no hay respuesta."""
    if IS_WINDOWS:
        cmd = ["ping", "-n", "1", "-w", str(int(timeout_s * 1000)), ip]
    elif IS_MAC:
        cmd = ["ping", "-c", "1", "-W", str(int(timeout_s * 1000)), ip]
    else:
        cmd = ["ping", "-c", "1", "-W", str(int(math.ceil(timeout_s))), ip]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace",
                              timeout=timeout_s + 5,
                              # sin ventana de consola suelta al usarlo desde panel.py
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        print("❌ Error: comando 'ping' no encontrado")
        sys.exit(1)
    except subprocess.TimeoutExpired:
        return None
    return parse_ping_output(proc.stdout)


def percentile(sorted_vals, p):
    """Percentil p (0..100) con interpolación lineal."""
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def compute_stats(rtts):
    """Estadísticas de una lista de RTT (None = perdido)."""
    valid = sorted(r for r in rtts if r is not None)
    n = len(rtts)
    loss = (1 - len(valid) / n) * 100 if n else 0.0
    if not valid:
        return {"count": n, "ok": 0, "min": None, "avg": None, "median": None,
                "p95": None, "max": None, "loss_pct": loss}
    return {
        "count": n,
        "ok": len(valid),
        "min": valid[0],
        "avg": statistics.fmean(valid),
        "median": statistics.median(valid),
        "p95": percentile(valid, 95),
        "max": valid[-1],
        "loss_pct": loss,
    }


def measure_mode(ip, count, max_wait, timeout_s):
    rtts = []
    for i in range(count):
        # Espera aleatoria ANTES de cada ping (también antes del primero)
        wait = random.uniform(0, max_wait)
        time.sleep(wait)
        rtt = ping_once(ip, timeout_s)
        rtts.append(rtt)
        label = f"{rtt:9.2f} ms" if rtt is not None else "  TIMEOUT"
        print(f"  ping {i + 1:3d}/{count}: {label}   (espera previa {wait:4.2f} s)")
    return rtts


def fmt(v):
    return f"{v:.2f}" if v is not None else "N/A"


def main():
    ap = argparse.ArgumentParser(description="Mide el RTT al ESP32-C6 en cada modo.")
    ap.add_argument("ip", help="IP del ESP32-C6 (aparece en el log serie)")
    ap.add_argument("count_pos", nargs="?", type=int, help=argparse.SUPPRESS)
    ap.add_argument("-n", "--count", type=int, default=50, help="ping por modo (50)")
    ap.add_argument("--max-wait", type=float, default=5.0,
                    help="espera aleatoria máxima entre ping, en s (5)")
    ap.add_argument("--timeout", type=float, default=10.0,
                    help="tiempo de espera por ping, en s (10)")
    ap.add_argument("--modes", nargs="+", default=["all"],
                    help="modos a medir: 'all' o nombres (p.ej. WIFI6_ITWT)")
    args = ap.parse_args()

    count = args.count_pos if args.count_pos else args.count
    modes = MODES if args.modes == ["all"] else args.modes
    for m in modes:
        if m not in MODES:
            ap.error(f"modo desconocido: {m}. Válidos: {', '.join(MODES)}")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    detail_csv = f"rtt_{stamp}.csv"
    summary_csv = f"rtt_resumen_{stamp}.csv"

    est = count * (args.max_wait / 2 + 0.5)
    print(f"Destino {args.ip} | {count} ping/modo | espera 0–{args.max_wait} s | "
          f"timeout {args.timeout} s | ≈{est / 60:.1f} min por modo")

    summary = []
    for mode in modes:
        print(f"\n{'=' * 64}")
        print(f"  Modo: {mode}")
        print(f"  Pulsa BOOT en el ESP32-C6 hasta que el log/JSON indique {mode},")
        print(f"  espera ~30 s a que se estabilice y pulsa Enter.")
        print(f"{'=' * 64}")
        input("  >>> Enter cuando esté listo... ")

        rtts = measure_mode(args.ip, count, args.max_wait, args.timeout)
        st = compute_stats(rtts)
        summary.append({"mode": mode, **st})

        print(f"\n  📊 {mode}: media={fmt(st['avg'])} ms, mediana={fmt(st['median'])} ms, "
              f"p95={fmt(st['p95'])} ms, máx={fmt(st['max'])} ms, "
              f"pérdidas={st['loss_pct']:.1f} %")

        with open(detail_csv, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if f.tell() == 0:
                w.writerow(["mode", "ping_num", "rtt_ms"])
            for i, rtt in enumerate(rtts, 1):
                w.writerow([mode, i, rtt if rtt is not None else "TIMEOUT"])

    with open(summary_csv, "w", newline="", encoding="utf-8") as f:
        fields = ["mode", "count", "ok", "min", "avg", "median", "p95", "max", "loss_pct"]
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for s in summary:
            w.writerow(s)

    print(f"\n{'=' * 78}")
    print("  TABLA COMPARATIVA DE LATENCIA (RTT, ms)")
    print(f"{'=' * 78}")
    print(f"  {'Modo':<18}{'Min':>9}{'Media':>9}{'Mediana':>9}{'p95':>9}{'Máx':>9}{'Pérdida':>10}")
    print(f"  {'-' * 73}")
    for s in summary:
        print(f"  {s['mode']:<18}{fmt(s['min']):>9}{fmt(s['avg']):>9}{fmt(s['median']):>9}"
              f"{fmt(s['p95']):>9}{fmt(s['max']):>9}{s['loss_pct']:>9.1f}%")
    print(f"\n  📄 Detalle: {detail_csv}\n  📄 Resumen: {summary_csv}")


if __name__ == "__main__":
    main()
