#!/usr/bin/env python3
"""
Genera el INFORME DE DATOS de un ensayo:  informes/Informe_NN/Informe_NN_datos.pdf

    Lo usa el botón «Crear informe» del panel, que antes crea la carpeta
    Informe_NN con resultados/ (CSV + configuracion.json) y capturas/. A mano:
    python tools/generar_informe.py --dir informes/Informe_01
    (sin --dir regenera el último Informe_NN)

Es un informe de datos (como el que genera un programa de CAD): configuración del
ensayo, tablas, gráficas, distribución de latencias, indicadores calculados,
comprobaciones, capturas y datos sin procesar. No lleva explicaciones: la
metodología está en docs/Metodologia_de_medida.pdf.

Fuentes:
  - Informe_NN/resultados/resumen_*_<A|B>.csv · pings_*_<A|B>.csv · configuracion.json
  - Informe_NN/capturas/A_*.png, B_*.png      (las hace el panel)
  - tools/datos_informe.json                   (alumnos y grupo, opcional)
"""

import csv
import glob
import html
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DOCS = os.path.join(ROOT, "informes")            # solo carpetas Informe_NN
META_FILE = os.path.join(HERE, "datos_informe.json")   # alumnos, grupo… (opcional)
# Se fijan en main() según la carpeta Informe_NN:
REPORT_DIR = CAPTURES = RESULTS = HTML_OUT = PDF_OUT = None

MODES = ["WIFI4_ACTIVO", "WIFI4_MODEM_DTIM", "WIFI6_ACTIVO", "WIFI6_MODEM_DTIM", "WIFI6_ITWT"]
MODE_DESC = {
    "WIFI4_ACTIVO": ("802.11b/g/n", "Ninguno (radio siempre encendida)"),
    "WIFI4_MODEM_DTIM": ("802.11b/g/n", "Modem-sleep por DTIM + light-sleep"),
    "WIFI6_ACTIVO": ("802.11ax", "Ninguno (radio siempre encendida)"),
    "WIFI6_MODEM_DTIM": ("802.11ax", "Modem-sleep por DTIM + light-sleep"),
    "WIFI6_ITWT": ("802.11ax", "iTWT ~5 s / ~20 ms + light-sleep"),
}
EXPECTED_PHY = {"WIFI4_ACTIVO": "HT20", "WIFI4_MODEM_DTIM": "HT20", "WIFI6_ACTIVO": "HE20",
                "WIFI6_MODEM_DTIM": "HE20", "WIFI6_ITWT": "HE20"}
COLORS = ["#c0392b", "#e67e22", "#8e44ad", "#2980b9", "#27ae60"]
E = html.escape
warnings = []

# Modelo de consumo (hoja de datos ESP32-C6, valores típicos a 3,3 V)
I_AWAKE = 80.0     # mA, chip despierto con la radio escuchando
I_SLEEP = 0.18     # mA, light-sleep
T_BEACON = 102.4   # ms, intervalo de baliza (100 TU)
T_WAKE_DTIM = 3.0  # ms, tiempo despierta por cada baliza DTIM (supuesto del modelo)
TWT_INTERVAL = 4883 * 1024 / 1e6   # s
TWT_WINDOW = 78 * 256 / 1e3        # ms


# ---------------------------------------------------------------------------
#  Lectura de datos
# ---------------------------------------------------------------------------
def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def num(v):
    if v in (None, "", "None"):
        return None
    try:
        return float(str(v).replace(",", "."))
    except ValueError:
        return None


def scenario_of(row, path):
    s = (row.get("scenario") or "").strip().upper()
    if s in ("A", "B"):
        return s
    m = re.search(r"_([AB])\.csv$", path)
    if m:
        return m.group(1)
    return "B" if row.get("ap") == "placa router" else "A"


def _row(r):
    d = {k: num(r.get(k)) for k in ("rssi", "current_ma", "est_ma", "awake_pct",
                                    "wakeups_s", "avg", "median", "p95", "max",
                                    "min", "loss", "n", "ap_dtim", "est_samples")}
    d.update(phy=r.get("phy") or "", twt=(r.get("twt") == "True"),
             time=r.get("time") or "", ap=r.get("ap") or "",
             ap_wifi6=r.get("ap_wifi6"), rtts=[])
    return d


def load_runs():
    """Lista de intentos: [{'id', 'case', 'ssid', 'start', 'R': {modo: fila}}].
    Archivos del panel: resumen_RNN.csv y pings_RNN.csv (un par por intento).
    (Los de versiones anteriores, resumen_*_A/B.csv, se leen como intentos 1 y 2.)"""
    runs = {}
    for path in sorted(glob.glob(os.path.join(RESULTS, "resumen_*.csv"))):
        m = re.search(r"resumen_R(\d+)\.csv$", path)
        legacy = None if m else scenario_of({}, path)
        with open(path, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f, delimiter=";"):
                mode = row.get("mode")
                if mode not in MODES:
                    continue
                rid = int(m.group(1)) if m else (1 if legacy == "A" else 2)
                run = runs.setdefault(rid, {"id": rid, "case": scenario_of(row, path),
                                            "ssid": row.get("ssid") or "", "R": {},
                                            "file": os.path.basename(path)})
                run["R"][mode] = _row(row)
    for path in sorted(glob.glob(os.path.join(RESULTS, "pings_*.csv"))):
        m = re.search(r"pings_R(\d+)\.csv$", path)
        rid = int(m.group(1)) if m else (1 if scenario_of({}, path) == "A" else 2)
        if rid not in runs:
            continue
        with open(path, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f, delimiter=";"):
                v = r.get("rtt_ms")
                if r.get("mode") in runs[rid]["R"]:
                    runs[rid]["R"][r["mode"]]["rtts"].append(
                        None if v in (None, "", "TIMEOUT") else num(v))
    out = [runs[k] for k in sorted(runs)]
    for run in out:
        times = sorted(r["time"] for r in run["R"].values() if r["time"])
        run["start"] = times[0] if times else ""
        miss = [m for m in run["R"] if not run["R"][m]["current_ma"]]
        if miss:
            warnings.append(f"AVISO: {run_title(run)}: falta o vale 0 la corriente del "
                            f"medidor en {', '.join(miss)} (corrígela con doble clic en la "
                            "tabla y vuelve a crear el informe).")
    return out


def run_title(run, short=False):
    """«Resultados 3 · placa router · TWT_Lab_C6 · 28/11 18:33»"""
    when = run.get("start", "")
    try:
        when = datetime.fromisoformat(when).strftime("%d/%m %H:%M")
    except ValueError:
        pass
    red = "placa router" if run.get("case") == "B" else "Wi-Fi normal"
    if short:
        return f"R{run['id']} · {red}"
    return f"Resultados {run['id']} · {red} · {run.get('ssid') or 'red ?'} · {when}"


def list_captures():
    """{'runs': {id: [(src, pie)]}, 'G': [...]} — RNN_*.png por intento; el resto → G."""
    files = sorted(set(p for ext in ("png", "jpg", "jpeg")
                       for p in glob.glob(os.path.join(CAPTURES, f"*.{ext}"))))
    out = {"runs": {}, "G": []}
    nice = {"tabla resultados": "Tabla de resultados en el panel",
            "graficas": "Gráficas en el panel"}
    for p in files:
        base = os.path.splitext(os.path.basename(p))[0]
        rid = None
        m = re.match(r"^R(\d+)_(.*)$", base)
        if m:
            rid, base = int(m.group(1)), m.group(2)
        cap = base.replace("_", " ")
        for k, v in nice.items():
            if cap.lower().startswith(k):
                cap = v + cap[len(k):]
        rel = os.path.relpath(p, REPORT_DIR).replace("\\", "/")
        item = ("/".join(urllib.parse.quote(x) for x in rel.split("/")), cap)
        if rid is None:
            out["G"].append(item)
        else:
            out["runs"].setdefault(rid, []).append(item)
    return out


# ---------------------------------------------------------------------------
#  Gráficas SVG
# ---------------------------------------------------------------------------
def fmt(v, nd=1):
    return "—" if v is None else f"{v:.{nd}f}".replace(".", ",")


def bar_chart(title, series, unit, log=False, width=680, nd=1):
    """series: [(nombre, [valor por modo], color o None = color del modo)]"""
    vals = [v for _, vs, _ in series for v in vs if v]
    row_h = 14 * len(series) + 10
    legend_rows = 0 if len(series) <= 1 else (len(series) + 3) // 4   # 4 por línea
    top = 34 + 18 * legend_rows
    h = top + row_h * 5 + 16
    left, right = 190, width - 90
    s = [f'<svg viewBox="0 0 {width} {h}" width="100%" xmlns="http://www.w3.org/2000/svg" '
         f'font-family="Segoe UI, Arial" font-size="11">',
         f'<text x="0" y="16" font-weight="bold" font-size="13">{E(title)}</text>']
    if len(series) > 1:   # leyenda en su propia línea, bajo el título
        for i, (name, _, col) in enumerate(series):
            lx, ly = (i % 4) * 165, 26 + (i // 4) * 18
            s.append(f'<rect x="{lx}" y="{ly}" width="12" height="10" '
                     f'fill="{col or "#555"}"/><text x="{lx + 16}" y="{ly + 9}">'
                     f'{E(name)}</text>')
    if not vals:
        s.append(f'<text x="{width / 2}" y="{h / 2}" text-anchor="middle" fill="#999">'
                 'Sin datos</text></svg>')
        return "".join(s)
    vmax, vmin = max(vals), min(vals)

    def sc(v):
        if log:
            a, b = math.log10(max(vmin / 2, 0.01)), math.log10(vmax * 1.15)
            return (math.log10(max(v, 0.01)) - a) / (b - a) if b > a else 1
        return v / (vmax * 1.08)

    for i, m in enumerate(MODES):
        y0 = top + i * row_h
        s.append(f'<text x="{left - 8}" y="{y0 + row_h / 2}" text-anchor="end">{i} · {m}</text>')
        for j, (_, vs, col) in enumerate(series):
            v = vs[i]
            y = y0 + 2 + j * 14
            s.append(f'<rect x="{left}" y="{y}" width="{right - left}" height="12" '
                     'fill="#f4f4f4"/>')
            if v:
                w = max(2, (right - left) * sc(v))
                s.append(f'<rect x="{left}" y="{y}" width="{w:.1f}" height="12" '
                         f'fill="{col or COLORS[i]}"/>')
                s.append(f'<text x="{left + w + 4:.1f}" y="{y + 10}" font-weight="bold">'
                         + f'{v:.{nd}f} {unit}'.replace(".", ",") + '</text>')
    s.append("</svg>")
    return "".join(s)


def strip_chart(title, R):
    """Distribución de cada ping (escala log) con mediana y p95 por modo."""
    width, left, right = 680, 190, 630
    lo_ms, hi_ms = 1.0, 10000.0

    def x(v):
        v = min(max(v, lo_ms), hi_ms)
        return left + (right - left) * (math.log10(v) - math.log10(lo_ms)) / \
            (math.log10(hi_ms) - math.log10(lo_ms))

    h = 40 + 5 * 30 + 30
    s = [f'<svg viewBox="0 0 {width} {h}" width="100%" xmlns="http://www.w3.org/2000/svg" '
         'font-family="Segoe UI, Arial" font-size="11">',
         f'<text x="0" y="16" font-weight="bold" font-size="13">{E(title)}</text>',
         '<text x="660" y="16" text-anchor="end" fill="#555">● ping · │ mediana · ┆ p95 · '
         '✕ sin respuesta</text>']
    for t in (1, 10, 100, 1000, 10000):
        s.append(f'<line x1="{x(t):.1f}" y1="30" x2="{x(t):.1f}" y2="{h - 22}" stroke="#e5e5e5"/>')
        s.append(f'<text x="{x(t):.1f}" y="{h - 8}" text-anchor="middle" fill="#555">'
                 f'{t if t < 1000 else str(t // 1000) + " s"}{" ms" if t < 1000 else ""}</text>')
    for i, m in enumerate(MODES):
        y = 45 + i * 30
        s.append(f'<text x="{left - 8}" y="{y + 4}" text-anchor="end">{i} · {m}</text>')
        r = R.get(m)
        if not r or not r.get("rtts"):
            s.append(f'<text x="{left + 6}" y="{y + 4}" fill="#aaa">sin datos</text>')
            continue
        ok = [v for v in r["rtts"] if v is not None]
        lost = len(r["rtts"]) - len(ok)
        for j, v in enumerate(ok):
            jitter = ((j * 7) % 11 - 5) * 1.2
            s.append(f'<circle cx="{x(v):.1f}" cy="{y + jitter:.1f}" r="2.6" '
                     f'fill="{COLORS[i]}" fill-opacity="0.55"/>')
        if ok:
            med = statistics.median(ok)
            p95 = sorted(ok)[min(len(ok) - 1, int(round(0.95 * (len(ok) - 1))))]
            s.append(f'<line x1="{x(med):.1f}" y1="{y - 10}" x2="{x(med):.1f}" y2="{y + 10}" '
                     'stroke="#000" stroke-width="2"/>')
            s.append(f'<line x1="{x(p95):.1f}" y1="{y - 10}" x2="{x(p95):.1f}" y2="{y + 10}" '
                     'stroke="#000" stroke-dasharray="2 2"/>')
        if lost:
            s.append(f'<text x="{right + 8}" y="{y + 4}" fill="#c0392b">✕ {lost}</text>')
    s.append("</svg>")
    return "".join(s)


def wiring_svg(case):
    """Esquema de conexión eléctrica de cada caso."""
    router = "Router Wi-Fi" if case == "A" else "Placa ROUTER ESP32-C6"
    src2 = "Enchufe (red eléctrica)" if case == "A" else "PC / cargador USB (5 V)"
    lab2 = "alimentación propia" if case == "A" else "cable USB-C (sin medidor)"
    return f"""<svg viewBox="0 0 680 150" width="100%" xmlns="http://www.w3.org/2000/svg"
     font-family="Segoe UI, Arial" font-size="11">
 <defs><marker id="b{case}" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
  <path d="M0,0 L8,4 L0,8 z" fill="#333"/></marker></defs>
 <rect x="10" y="20" width="150" height="40" rx="6" fill="#f4f6f7" stroke="#555"/>
 <text x="85" y="44" text-anchor="middle">PC / cargador USB (5 V)</text>
 <line x1="160" y1="40" x2="268" y2="40" stroke="#333" stroke-width="2" marker-end="url(#b{case})"/>
 <text x="215" y="34" text-anchor="middle">cable USB-C</text>
 <rect x="270" y="20" width="130" height="40" rx="6" fill="#fdedec" stroke="#c0392b"/>
 <text x="335" y="38" text-anchor="middle" font-weight="bold">Medidor USB-C</text>
 <text x="335" y="52" text-anchor="middle">hembra → macho</text>
 <line x1="400" y1="40" x2="478" y2="40" stroke="#333" stroke-width="2" marker-end="url(#b{case})"/>
 <text x="440" y="34" text-anchor="middle">directo</text>
 <rect x="480" y="20" width="190" height="40" rx="6" fill="#eafaf1" stroke="#27ae60"/>
 <text x="575" y="44" text-anchor="middle" font-weight="bold">Placa MEDIDA (ESP32-C6)</text>
 <rect x="10" y="95" width="150" height="40" rx="6" fill="#f4f6f7" stroke="#555"/>
 <text x="85" y="119" text-anchor="middle">{src2}</text>
 <line x1="160" y1="115" x2="478" y2="115" stroke="#333" stroke-width="2" marker-end="url(#b{case})"/>
 <text x="320" y="109" text-anchor="middle">{lab2}</text>
 <rect x="480" y="95" width="190" height="40" rx="6" fill="#eaf2f8" stroke="#2980b9"/>
 <text x="575" y="119" text-anchor="middle" font-weight="bold">{router}</text>
</svg>"""


def timeline_svg():
    """Cronograma: despertares de la radio con DTIM (1 y 3) frente a iTWT."""
    W, x0, x1 = 680, 120, 660
    span_ms = 5500.0

    def x(t):
        return x0 + (x1 - x0) * t / span_ms

    s = [f'<svg viewBox="0 0 {W} 190" width="100%" xmlns="http://www.w3.org/2000/svg" '
         'font-family="Segoe UI, Arial" font-size="11">']
    rows = [("DTIM = 1", T_BEACON, T_WAKE_DTIM * 4, "#e67e22"),
            ("DTIM = 3", 3 * T_BEACON, T_WAKE_DTIM * 4, "#2980b9"),
            ("iTWT 5 s / 20 ms", TWT_INTERVAL * 1000, TWT_WINDOW, "#27ae60")]
    for i, (name, per, dur, col) in enumerate(rows):
        y = 25 + i * 50
        s.append(f'<text x="{x0 - 8}" y="{y + 18}" text-anchor="end" font-weight="bold">'
                 f'{name}</text>')
        s.append(f'<line x1="{x0}" y1="{y + 30}" x2="{x1}" y2="{y + 30}" stroke="#999"/>')
        t = 0.0
        while t < span_ms:
            s.append(f'<rect x="{x(t):.1f}" y="{y + 5}" '
                     f'width="{max(1.5, x(t + dur) - x(t)):.1f}" height="25" fill="{col}"/>')
            t += per
    for t in range(0, 6000, 1000):
        s.append(f'<text x="{x(t):.1f}" y="182" text-anchor="middle" fill="#555">'
                 f'{t / 1000:.0f} s</text>')
    s.append('<text x="660" y="14" text-anchor="end" fill="#555">barras = radio despierta '
             '(anchura exagerada en DTIM para que se vea)</text></svg>')
    return "".join(s)


ARCH_SVG = """
<svg viewBox="0 0 700 250" width="100%" xmlns="http://www.w3.org/2000/svg"
     font-family="Segoe UI, Arial" font-size="11">
 <defs><marker id="a" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
  <path d="M0,0 L8,4 L0,8 z" fill="#555"/></marker></defs>
 <rect x="250" y="10" width="200" height="56" rx="8" fill="#eaf2f8" stroke="#2980b9"/>
 <text x="350" y="32" text-anchor="middle" font-weight="bold">Punto de acceso (2,4 GHz)</text>
 <text x="350" y="48" text-anchor="middle">A: router Wi-Fi 6 con TWT</text>
 <text x="350" y="61" text-anchor="middle">B: placa ROUTER (firmware/router)</text>
 <rect x="10" y="150" width="210" height="80" rx="8" fill="#fef5e7" stroke="#e67e22"/>
 <text x="115" y="172" text-anchor="middle" font-weight="bold">PC · tools/panel.py</text>
 <text x="115" y="188" text-anchor="middle">recibe telemetría, cambia modos,</text>
 <text x="115" y="202" text-anchor="middle">mide RTT (ping), tabla y gráficas</text>
 <text x="115" y="218" text-anchor="middle">e informe de datos</text>
 <rect x="480" y="150" width="210" height="80" rx="8" fill="#eafaf1" stroke="#27ae60"/>
 <text x="585" y="172" text-anchor="middle" font-weight="bold">Placa MEDIDA (ESP32-C6)</text>
 <text x="585" y="188" text-anchor="middle">firmware/estacion · 5 modos</text>
 <text x="585" y="202" text-anchor="middle">telemetría JSON cada 5 s</text>
 <text x="585" y="218" text-anchor="middle">+ corriente estimada</text>
 <line x1="300" y1="66" x2="150" y2="150" stroke="#555" marker-end="url(#a)" marker-start="url(#a)"/>
 <line x1="400" y1="66" x2="560" y2="150" stroke="#555" marker-end="url(#a)" marker-start="url(#a)"/>
 <text x="170" y="100" fill="#555">Wi-Fi</text><text x="490" y="100" fill="#555">Wi-Fi</text>
 <line x1="225" y1="178" x2="475" y2="178" stroke="#e67e22" stroke-dasharray="4 3" marker-end="url(#a)"/>
 <text x="350" y="172" text-anchor="middle" fill="#e67e22">UDP 5006: MODE n · HELLO · ping ICMP</text>
 <line x1="475" y1="205" x2="225" y2="205" stroke="#27ae60" stroke-dasharray="4 3" marker-end="url(#a)"/>
 <text x="350" y="222" text-anchor="middle" fill="#27ae60">UDP 5005: telemetría JSON</text>
 <rect x="560" y="90" width="130" height="34" rx="6" fill="#fdedec" stroke="#c0392b"/>
 <text x="625" y="105" text-anchor="middle" font-weight="bold">Medidor USB</text>
 <text x="625" y="118" text-anchor="middle">en serie con la placa</text>
 <line x1="625" y1="124" x2="625" y2="150" stroke="#c0392b" marker-end="url(#a)"/>
</svg>
"""


# ---------------------------------------------------------------------------
#  Tablas de datos
# ---------------------------------------------------------------------------
def model_current(duty):
    return duty * I_AWAKE + (1 - duty) * I_SLEEP


def theory_rows(battery_mah):
    rows = [("Activo (modos 0 y 2)", 1.0, "siempre despierta"),
            ("DTIM = 1 (modos 1 y 3)", T_WAKE_DTIM / T_BEACON,
             f"{T_WAKE_DTIM:.0f} ms cada {T_BEACON} ms"),
            ("DTIM = 3 (modos 1 y 3)", T_WAKE_DTIM / (3 * T_BEACON),
             f"{T_WAKE_DTIM:.0f} ms cada {3 * T_BEACON:.1f} ms"),
            ("iTWT 5 s / 20 ms (modo 4)", TWT_WINDOW / (TWT_INTERVAL * 1000),
             f"{TWT_WINDOW:.2f} ms cada {TWT_INTERVAL:.3f} s")]
    out = []
    for name, d, how in rows:
        i = model_current(d)
        h = battery_mah / i
        life = f"{h:.0f} h" if h < 72 else f"{h / 24:.0f} días"
        out.append(f"<tr><td class=l>{name}</td><td>{E(how).replace('.', ',')}</td>"
                   f"<td>{fmt(d * 100, 2)} %</td><td>{fmt(i, 2)}</td><td>{life}</td></tr>")
    return "".join(out)


def results_table(R):
    head = ("<tr><th>Modo</th><th>PHY</th><th>TWT</th><th>RSSI<br>(dBm)</th>"
            "<th>I medidor<br>(mA)</th><th>I firmware<br>(mA)</th><th>Despierta<br>(%)</th>"
            "<th>Desp./s</th><th>RTT medio<br>(ms)</th><th>Mediana<br>(ms)</th>"
            "<th>p95<br>(ms)</th><th>Mín<br>(ms)</th><th>Máx<br>(ms)</th>"
            "<th>Pérdidas<br>(%)</th><th>Pings</th></tr>")
    rows = []
    for i, m in enumerate(MODES):
        r = R.get(m)
        if not r:
            rows.append(f"<tr><td class=l>{i} · {m}</td>" + "<td>—</td>" * 14 + "</tr>")
            continue
        twt = "—" if m != "WIFI6_ITWT" else ("sí" if r["twt"] else "<b>NO</b>")
        rows.append(
            f"<tr><td class=l>{i} · {m}</td><td>{E(r['phy'] or '—')}</td><td>{twt}</td>"
            f"<td>{fmt(r['rssi'], 0)}</td><td>{fmt(r['current_ma'])}</td>"
            f"<td>{fmt(r['est_ma'], 2)}</td><td>{fmt(r['awake_pct'], 2)}</td>"
            f"<td>{fmt(r['wakeups_s'], 2)}</td><td>{fmt(r['avg'])}</td>"
            f"<td>{fmt(r['median'])}</td><td>{fmt(r['p95'])}</td><td>{fmt(r['min'])}</td>"
            f"<td>{fmt(r['max'])}</td><td>{fmt(r['loss'])}</td>"
            f"<td>{fmt(r['n'], 0)}</td></tr>")
    return f"<table class=res>{head}{''.join(rows)}</table>"


def ratio_pct(a, b):
    """(1 − a/b) · 100: ahorro de a frente a b."""
    if a is None or not b:
        return None
    return (1 - a / b) * 100


def indicators(R, battery):
    """Indicadores calculados a partir de las medidas (sin interpretación)."""
    g = lambda m, k: R.get(m, {}).get(k)   # noqa: E731
    rows = []

    def add(name, src_m, src_f, unit="%", nd=0):
        rows.append(f"<tr><td class=l>{name}</td><td>{fmt(src_m, nd)}{' ' + unit if src_m is not None else ''}</td>"
                    f"<td>{fmt(src_f, nd)}{' ' + unit if src_f is not None else ''}</td></tr>")

    add("Ahorro DTIM frente a activo (Wi-Fi 4): 1 − I₁/I₀",
        ratio_pct(g("WIFI4_MODEM_DTIM", "current_ma"), g("WIFI4_ACTIVO", "current_ma")),
        ratio_pct(g("WIFI4_MODEM_DTIM", "est_ma"), g("WIFI4_ACTIVO", "est_ma")))
    add("Ahorro DTIM frente a activo (Wi-Fi 6): 1 − I₃/I₂",
        ratio_pct(g("WIFI6_MODEM_DTIM", "current_ma"), g("WIFI6_ACTIVO", "current_ma")),
        ratio_pct(g("WIFI6_MODEM_DTIM", "est_ma"), g("WIFI6_ACTIVO", "est_ma")))
    add("Ahorro iTWT frente a DTIM Wi-Fi 4: 1 − I₄/I₁",
        ratio_pct(g("WIFI6_ITWT", "current_ma"), g("WIFI4_MODEM_DTIM", "current_ma")),
        ratio_pct(g("WIFI6_ITWT", "est_ma"), g("WIFI4_MODEM_DTIM", "est_ma")))
    add("Ahorro iTWT frente a DTIM Wi-Fi 6: 1 − I₄/I₃",
        ratio_pct(g("WIFI6_ITWT", "current_ma"), g("WIFI6_MODEM_DTIM", "current_ma")),
        ratio_pct(g("WIFI6_ITWT", "est_ma"), g("WIFI6_MODEM_DTIM", "est_ma")))
    a0, a2 = g("WIFI4_ACTIVO", "current_ma"), g("WIFI6_ACTIVO", "current_ma")
    add("Diferencia Wi-Fi 6 activo frente a Wi-Fi 4 activo: I₂/I₀ − 1",
        (a2 / a0 - 1) * 100 if a0 and a2 else None, None)
    r1, r4 = g("WIFI4_MODEM_DTIM", "avg"), g("WIFI6_ITWT", "avg")
    rows.append(f"<tr><td class=l>Factor de latencia iTWT / DTIM Wi-Fi 4 (RTT₄/RTT₁)</td>"
                f"<td colspan=2>{fmt(r4 / r1, 1) + ' ×' if r1 and r4 else '—'}</td></tr>")
    diffs = [g(m, "current_ma") - g(m, "est_ma") for m in MODES
             if g(m, "current_ma") and g(m, "est_ma") is not None]
    rows.append(f"<tr><td class=l>Medidor − firmware (consumo del resto de la placa): "
                f"mín / media / máx</td><td colspan=2>"
                + (f"{fmt(min(diffs))} / {fmt(sum(diffs) / len(diffs))} / {fmt(max(diffs))} mA"
                   if diffs else "—") + "</td></tr>")
    head = ("<tr><th>Indicador</th><th>con I medidor</th><th>con I firmware</th></tr>")
    per_mode = []
    for i, m in enumerate(MODES):
        r = R.get(m) or {}
        pw = (r["awake_pct"] / 100 / r["wakeups_s"] * 1000
              if r.get("awake_pct") is not None and r.get("wakeups_s") else None)
        lm = battery / r["current_ma"] if r.get("current_ma") else None
        lf = battery / r["est_ma"] if r.get("est_ma") else None

        def life(h):
            return "—" if h is None else (f"{h:.0f} h" if h < 72 else f"{h / 24:.0f} días")
        per_mode.append(f"<tr><td class=l>{i} · {m}</td><td>{fmt(pw, 1)}</td>"
                        f"<td>{life(lm)}</td><td>{life(lf)}</td></tr>")
    return (f"<table>{head}{''.join(rows)}</table>"
            f"<div class=tcap>Por modo: tiempo despierta por despertar y autonomía con una "
            f"batería de {battery} mAh</div>"
            "<table><tr><th>Modo</th><th>ms despierta / despertar</th>"
            "<th>Autonomía (I medidor)</th><th>Autonomía (I firmware)</th></tr>"
            f"{''.join(per_mode)}</table>")


def theory_vs_measure(R):
    rows = []
    for m in ("WIFI4_MODEM_DTIM", "WIFI6_MODEM_DTIM", "WIFI6_ITWT"):
        r = R.get(m)
        if not r or r.get("awake_pct") is None:
            continue
        if m == "WIFI6_ITWT" and r.get("twt"):
            d_th = TWT_WINDOW / (TWT_INTERVAL * 1000)
            th = f"iTWT: {fmt(d_th * 100, 2)} %"
        else:
            n = r.get("ap_dtim") or (round(1000 / r["wakeups_s"] / T_BEACON)
                                     if r.get("wakeups_s") else 1)
            n = max(1, int(n))
            d_th = T_WAKE_DTIM / (n * T_BEACON)
            th = f"DTIM {n}: {fmt(d_th * 100, 2)} %"
        rows.append(f"<tr><td class=l>{m}</td><td>{th}</td><td>{fmt(r['awake_pct'], 2)} %</td>"
                    f"<td>{fmt(model_current(d_th), 2)}</td><td>{fmt(r.get('est_ma'), 2)}</td>"
                    f"<td>{fmt(r.get('current_ma'))}</td></tr>")
    if not rows:
        return "<p class=todo>Sin datos de modos con ahorro.</p>"
    return ("<table><tr><th>Modo</th><th>D teórico</th><th>D medido (firmware)</th>"
            "<th>I modelo (mA)</th><th>I firmware (mA)</th><th>I medidor (mA)</th></tr>"
            f"{''.join(rows)}</table>")


def check_row(ok, text, detail):
    mark = "✔" if ok else ("✘" if ok is False else "–")
    color = "#1e8449" if ok else ("#c0392b" if ok is False else "#999")
    return (f'<tr><td style="color:{color};font-weight:bold">{mark}</td>'
            f'<td class=l>{text}</td><td class=l>{detail}</td></tr>')


def verifications(R, sc):
    rows = []
    for i, m in enumerate(MODES):
        r = R.get(m)
        if not r:
            rows.append(check_row(None, f"{i} · {m}", "sin medida"))
            continue
        exp = EXPECTED_PHY[m]
        phy_ok = r["phy"] == exp
        checks = [f"PHY {r['phy'] or '?'} (esperado {exp})" + ("" if phy_ok else " ✘")]
        if m == "WIFI6_ITWT":
            checks.append("TWT aceptado" if r["twt"] else "TWT NO aceptado ✘")
        if (r.get("loss") or 0) > 5:
            checks.append(f"pérdidas {fmt(r['loss'])} % ✘")
        if not r.get("current_ma"):
            checks.append("corriente del medidor vacía o 0 ✘")
        if (r.get("est_samples") or 0) < 3:
            checks.append(f"solo {fmt(r.get('est_samples'), 0)} muestras de estimación")
        ok = phy_ok and (m != "WIFI6_ITWT" or r["twt"]) and (r.get("loss") or 0) <= 5 \
            and bool(r.get("current_ma"))
        if sc == "B" and m == "WIFI6_ITWT" and not r["twt"]:
            checks.append("(esperado en el caso B: la placa router no admite TWT)")
        rows.append(check_row(ok, f"{i} · {m}", " · ".join(checks)))
    return ("<table><tr><th></th><th>Modo</th><th>Comprobaciones</th></tr>"
            f"{''.join(rows)}</table>")


def raw_pings(R):
    out = []
    for i, m in enumerate(MODES):
        r = R.get(m)
        if not r or not r.get("rtts"):
            continue
        vals = ["✕" if v is None else (f"{v:.0f}" if v >= 10 else f"{v:.1f}")
                for v in r["rtts"]]
        out.append(f"<p class=raw><b>{i} · {m}</b> ({len(vals)} ping, ms): "
                   f"{' · '.join(vals)}</p>")
    return "".join(out) or "<p class=todo>Sin datos.</p>"


def config_table(cfg, runs):
    if not cfg:
        return "<p class=todo>Sin configuración guardada (informe creado con una versión " \
               "anterior del panel).</p>"
    p = cfg.get("parametros_medida") or {}
    rp = cfg.get("router_placa_estado") or {}
    pm, pr = cfg.get("placa_medida") or {}, cfg.get("placa_router") or {}
    ap_rows = ""
    if rp:
        ap_rows = (f"<tr><td class=l>Placa router: red / canal / DTIM / baliza</td>"
                   f"<td>«{E(str(rp.get('ssid')))}» · canal {rp.get('channel')} · DTIM "
                   f"{rp.get('dtim')} · {rp.get('beacon_tu')} TU · "
                   f"{'Wi-Fi 6' if rp.get('ax') else 'Wi-Fi 4 (b/g/n)'}</td></tr>")
    rows = [
        ("Fecha de creación", cfg.get("creado", "—").replace("T", " ")),
        ("Red Wi-Fi de la placa medida", f"«{cfg.get('wifi_ssid', '—')}»"),
        ("Placa MEDIDA (puerto · id)", f"{pm.get('puerto') or '—'} · {pm.get('id') or '—'}"),
        ("Placa ROUTER (puerto · id)", f"{pr.get('puerto') or '—'} · {pr.get('id') or '—'}"),
        ("Parámetros iTWT solicitados",
         f"intervalo {cfg.get('twt_intervalo_s')} s · ventana {cfg.get('twt_ventana_ms')} ms"),
        ("Intervalo de telemetría", f"{cfg.get('telemetria_intervalo_ms')} ms"),
        ("Modelo de estimación del firmware",
         f"I despierta {cfg.get('modelo_i_despierta_ma')} mA · I sueño "
         f"{cfg.get('modelo_i_sueno_ua')} µA"),
        ("Pings por modo · espera aleatoria máx · timeout",
         f"{p.get('pings_por_modo', '—')} · {p.get('espera_max_entre_pings_s', '—')} s · "
         f"{p.get('timeout_ping_s', '—')} s"),
        ("Estabilización tras cambiar de modo", f"{p.get('estabilizacion_s', '—')} s"),
    ]
    body = "".join(f"<tr><td class=l>{E(a)}</td><td class=l>{E(str(b))}</td></tr>"
                   for a, b in rows)
    body += ap_rows
    if runs:
        body += ("<tr><td class=l>Resultados incluidos</td><td class=l>"
                 + "<br>".join(E(run_title(r)) + f" ({len(r['R'])}/5 modos)" for r in runs)
                 + "</td></tr>")
    return f"<table class=cfg><tr><th>Parámetro</th><th>Valor</th></tr>{body}</table>"


# ---------------------------------------------------------------------------
#  Documento
# ---------------------------------------------------------------------------
RUN_COLORS = ["#2e75b6", "#e67e22", "#27ae60", "#8e44ad", "#c0392b", "#16a085", "#7f8c8d"]


def build_html(meta, cfg, runs, caps):
    autores = meta.get("autores") or []
    if isinstance(autores, str):
        autores = [autores]
    autores = [a for a in autores if not str(a).startswith("[")]
    battery = meta.get("bateria_mah") or 2000
    name = os.path.basename(REPORT_DIR)

    def fig(content, caption):
        return f'<figure>{content}<figcaption>Figura §FIG§. {caption}</figcaption></figure>'

    def tab(caption):
        return f'<div class=tcap>Tabla §TAB§. {caption}</div>'

    def figs(lst):
        return "".join(fig(f'<img src="{src}">', E(c)) for src, c in lst)

    def case(run, num_):
        Rc, sc, title = run["R"], run["case"], run_title(run)
        cons = bar_chart("Corriente media por modo",
                         [("I medidor", [Rc.get(m, {}).get("current_ma") for m in MODES],
                           "#34495e"),
                          ("I firmware", [Rc.get(m, {}).get("est_ma") for m in MODES],
                           "#aab7b8")], "mA")
        rtt = bar_chart("RTT medio por modo (escala log)",
                        [("RTT", [Rc.get(m, {}).get("avg") for m in MODES], None)], "ms",
                        log=True)
        awake = bar_chart("Tiempo despierta (firmware, escala log)",
                          [("despierta", [Rc.get(m, {}).get("awake_pct") for m in MODES],
                            None)], "%", log=True, nd=2)
        wakes = bar_chart("Despertares por segundo (firmware)",
                          [("desp./s", [Rc.get(m, {}).get("wakeups_s") for m in MODES],
                            None)], "/s", nd=2)
        return f"""
<h2>{num_}. {E(title)}</h2>
{fig(wiring_svg(sc), "Esquema de conexión (" + ("Wi-Fi normal" if sc == "A" else "placa router") + ").")}
<h3>{num_}.1 Resultados</h3>
{tab(f"Resultados · {E(title)}.")}
{results_table(Rc)}
<h3>{num_}.2 Gráficas</h3>
{fig(cons, "Corriente media por modo: medidor USB y estimación del firmware.")}
{fig(rtt, "RTT medio por modo.")}
{fig(strip_chart("Distribución de cada ping por modo", Rc), "Distribución de los RTT individuales.")}
{fig(awake, "Porcentaje de tiempo despierta por modo.")}
{fig(wakes, "Despertares por segundo por modo.")}
<h3>{num_}.3 Indicadores calculados</h3>
{tab(f"Indicadores · {E(run_title(run, short=True))}.")}
{indicators(Rc, battery)}
<h3>{num_}.4 Modelo frente a medida</h3>
{tab("Ciclo de trabajo (D) y corriente: modelo, firmware y medidor.")}
{theory_vs_measure(Rc)}
<h3>{num_}.5 Comprobaciones</h3>
{tab(f"Comprobaciones automáticas · {E(run_title(run, short=True))}.")}
{verifications(Rc, sc)}
<h3>{num_}.6 Capturas del panel</h3>
{figs(caps["runs"].get(run["id"], [])) or "<p class=todo>Sin capturas.</p>"}"""

    # Comparación entre intentos (si hay más de uno)
    cmp_html = ""
    if len(runs) > 1:
        def series(key):
            return [(run_title(r, short=True), [r["R"].get(m, {}).get(key) for m in MODES],
                     RUN_COLORS[i % len(RUN_COLORS)]) for i, r in enumerate(runs)]
        cmp_html = (f"<h2>{len(runs) + 2}. Comparación entre resultados</h2>"
                    + fig(bar_chart("Corriente (medidor)", series("current_ma"), "mA"),
                          "Corriente media del medidor en cada resultado.")
                    + fig(bar_chart("Corriente (firmware)", series("est_ma"), "mA", nd=2),
                          "Corriente estimada por el firmware en cada resultado.")
                    + fig(bar_chart("RTT medio (escala log)", series("avg"), "ms", log=True),
                          "RTT medio en cada resultado."))

    # Resumen: filas = modos; columnas = (I medidor, RTT) de cada resultado
    def summary_table(chunk):
        head1 = "".join(f"<th colspan=3>{E(run_title(r, short=True))}</th>" for r in chunk)
        head2 = "<th>I med. (mA)</th><th>I firm. (mA)</th><th>RTT (ms)</th>" * len(chunk)
        rows = []
        for i, m in enumerate(MODES):
            cells = []
            for r in chunk:
                x = r["R"].get(m) or {}
                cells += [fmt(x.get("current_ma")), fmt(x.get("est_ma"), 2), fmt(x.get("avg"))]
            rows.append(f"<tr><td class=l>{i} · {m}</td>"
                        + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
        return (f"<table><tr><th rowspan=2>Modo</th>{head1}</tr><tr>{head2}</tr>"
                f"{''.join(rows)}</table>")
    summary_html = "".join(summary_table(runs[i:i + 3]) for i in range(0, len(runs), 3)) \
        or "<p class=todo>Sin resultados.</p>"
    runs_html = "".join(case(r, i + 2) for i, r in enumerate(runs))
    n_after = len(runs) + (3 if len(runs) > 1 else 2)

    mode_rows = "".join(
        f"<tr><td>{i}</td><td class=l>{m}</td><td>{MODE_DESC[m][0]}</td>"
        f"<td class=l>{MODE_DESC[m][1]}</td></tr>" for i, m in enumerate(MODES))
    res_files = sorted(os.listdir(RESULTS)) if os.path.isdir(RESULTS) else []

    doc = f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><title>{E(name)} · datos</title>
<style>
 @page {{ size: A4; margin: 14mm 13mm 14mm 13mm; }}
 body {{ font-family: "Segoe UI", Arial, sans-serif; font-size: 9.5pt; line-height: 1.35;
        color: #222; }}
 .head {{ background: #16324f; color: #fff; padding: 12px 16px; border-radius: 6px; }}
 .head h1 {{ margin: 0; font-size: 17pt; }}
 .head .sub {{ color: #a9c4e4; font-size: 9.5pt; margin-top: 2px; }}
 h2 {{ font-size: 13pt; color: #16324f; border-bottom: 2px solid #d6eaf8; padding-bottom: 2px;
       margin: 18px 0 6px; break-after: avoid; }}
 h3 {{ font-size: 11pt; margin: 12px 0 4px; color: #2e75b6; break-after: avoid; }}
 table {{ border-collapse: collapse; width: 100%; margin: 4px 0 8px; font-size: 8.8pt;
         break-inside: avoid; }}
 th, td {{ border: 1px solid #ccc; padding: 3px 4px; text-align: center; }}
 th {{ background: #eaf2f8; }}
 td.l {{ text-align: left; }}
 table.res {{ font-size: 7.8pt; }}
 table.cfg td.l:first-child {{ width: 38%; }}
 .small {{ font-size: 8pt; }}
 .tcap {{ font-size: 8.5pt; color: #555; margin-top: 8px; font-weight: bold; break-after: avoid; }}
 figure {{ margin: 8px 0; text-align: center; break-inside: avoid; }}
 figure img {{ max-width: 100%; max-height: 120mm; border: 1px solid #ddd; }}
 figcaption {{ font-size: 8.5pt; color: #555; margin-top: 3px; }}
 .todo {{ color: #b9770e; font-style: italic; }}
 .raw {{ font-family: Consolas, monospace; font-size: 7.5pt; word-wrap: break-word;
         margin: 4px 0; }}
 .kv {{ display: flex; gap: 8px; flex-wrap: wrap; margin: 8px 0; }}
 .kv div {{ border: 1px solid #d6eaf8; border-radius: 6px; padding: 6px 10px; flex: 1;
           min-width: 120px; }}
 .kv b {{ display: block; font-size: 12pt; color: #16324f; }}
 .kv span {{ font-size: 8pt; color: #666; }}
</style></head><body>

<div class="head">
 <h1>{E(name)} · Informe de datos</h1>
 <div class="sub">{E(meta.get('titulo', 'Optimización energética en Wi-Fi 6 mediante TWT'))}
  · ESP32-C6 · generado el {datetime.now().strftime('%d/%m/%Y %H:%M')}
  {(' · ' + E(', '.join(autores))) if autores else ''}
  {(' · ' + E(meta.get('grupo'))) if meta.get('grupo') and not str(meta.get('grupo')).startswith('[') else ''}</div>
</div>

<div class="kv">
 <div><b>{len(runs)}</b><span>resultados (intentos de medida)</span></div>
 <div><b>{sum(1 for r in runs if r['case'] == 'A')} · {sum(1 for r in runs if r['case'] == 'B')}</b><span>con Wi-Fi normal · con placa router</span></div>
 <div><b>{sum(len(x.get('rtts') or []) for r in runs for x in r['R'].values())}</b><span>pings en total</span></div>
 <div><b>{sum(len(v) for v in caps['runs'].values())}</b><span>capturas del panel</span></div>
</div>

<h2>1. Configuración del ensayo</h2>
{tab("Configuración al crear el informe.")}
{config_table(cfg, runs)}
{tab("Modos de funcionamiento.")}
<table><tr><th>#</th><th>Modo</th><th>Protocolo</th><th>Ahorro de energía</th></tr>{mode_rows}</table>
{fig(ARCH_SVG, "Diagrama de bloques del sistema de medida.")}

<h2>Resumen</h2>
{tab("Resumen de todos los resultados (R = resultados).")}
{summary_html}

{runs_html}
{cmp_html}

{figs(caps["G"])}
<h2>{n_after}. Datos sin procesar</h2>
{''.join(f"<h3>RTT de cada ping · {E(run_title(r))}</h3>{raw_pings(r['R'])}" for r in runs)}
<h3>Archivos de esta carpeta</h3>
<p class=raw>resultados/: {' · '.join(E(f) for f in res_files) or '—'}<br>
capturas/: {' · '.join(E(os.path.basename(urllib.parse.unquote(s))) for lst in caps['runs'].values() for s, _ in lst) or '—'}</p>
</body></html>"""
    for marker in ("§FIG§", "§TAB§"):
        parts = doc.split(marker)
        doc = "".join(p + (str(i + 1) if i < len(parts) - 1 else "")
                      for i, p in enumerate(parts))
    return doc


# ---------------------------------------------------------------------------
#  HTML → PDF
# ---------------------------------------------------------------------------
def find_browser():
    cands = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
    ]
    return next((c for c in cands if os.path.exists(c)), None)


def to_pdf(html_path, pdf_path):
    browser = find_browser()
    if not browser:
        warnings.append("AVISO: no encuentro Edge ni Chrome; abre el .html y usa "
                        "Imprimir → Guardar como PDF.")
        return False
    if os.path.exists(pdf_path):
        try:
            os.remove(pdf_path)
        except OSError:
            warnings.append("AVISO: el PDF anterior está abierto; ciérralo y vuelve a generar.")
            return False
    with tempfile.TemporaryDirectory() as prof:
        cmd = [browser, "--headless=new", "--disable-gpu", "--no-first-run",
               f"--user-data-dir={prof}", "--no-pdf-header-footer",
               f"--print-to-pdf={pdf_path}", "file:///" + html_path.replace("\\", "/")]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return os.path.exists(pdf_path)


def main():
    global REPORT_DIR, CAPTURES, RESULTS, HTML_OUT, PDF_OUT
    import argparse
    ap = argparse.ArgumentParser(description="Genera el informe de datos de un Informe_NN.")
    ap.add_argument("--dir", help="carpeta informes/Informe_NN (por defecto, la última)")
    args = ap.parse_args()
    if args.dir:
        REPORT_DIR = os.path.abspath(args.dir)
    else:
        found = sorted(d for d in glob.glob(os.path.join(DOCS, "Informe_*"))
                       if re.search(r"Informe_\d+$", d))
        if not found:
            print("No hay ninguna carpeta Informe_NN: créala con «Crear informe» en el panel.")
            return 1
        REPORT_DIR = found[-1]
    name = os.path.basename(REPORT_DIR)
    CAPTURES = os.path.join(REPORT_DIR, "capturas")
    RESULTS = os.path.join(REPORT_DIR, "resultados")
    HTML_OUT = os.path.join(REPORT_DIR, f"{name}_datos.html")
    PDF_OUT = os.path.join(REPORT_DIR, f"{name}_datos.pdf")
    os.makedirs(CAPTURES, exist_ok=True)

    meta = load_json(META_FILE)
    cfg = load_json(os.path.join(RESULTS, "configuracion.json"))
    runs = load_runs()
    caps = list_captures()
    with open(HTML_OUT, "w", encoding="utf-8") as f:
        f.write(build_html(meta, cfg, runs, caps))
    print(f"Carpeta: {REPORT_DIR}")
    print(f"{len(runs)} resultados: " + " | ".join(run_title(r) for r in runs)
          + f" · capturas {sum(len(v) for v in caps['runs'].values())}")
    ok = to_pdf(HTML_OUT, PDF_OUT)
    if ok:
        try:
            os.remove(HTML_OUT)
        except OSError:
            pass
    for w in warnings:
        print(w)
    print(f"RESULTADO: {PDF_OUT if ok else HTML_OUT}")
    return 0 if (ok or os.path.exists(HTML_OUT)) else 1


if __name__ == "__main__":
    sys.exit(main())
