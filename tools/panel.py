#!/usr/bin/env python3
"""
Panel de la Práctica 1 (Wi-Fi 4 vs Wi-Fi 6 con TWT) — todo en una ventana.

    python tools/panel.py        (o doble clic en Panel.bat)

Qué hace:
  1. Configuración: nombre y contraseña del Wi-Fi → graba la placa medida
     (firmware/estacion) o la placa router (firmware/router).
  2. Estado en directo: recibe los mensajes que la placa envía cada 5 s
     (modo, señal, tipo de Wi-Fi, TWT, corriente estimada...) y el estado
     del router si se usa la placa router.
  3. Cambio de modo desde el PC (o con el botón BOOT de la placa).
  4. Medidas: hace ping a la placa en cada modo, pide la lectura del
     medidor y rellena la tabla final del entregable, con gráficas. Las medidas
     en curso se guardan en tools/.medidas (oculta) y se recuperan al abrir.
  5. «Crear informe»: crea informes/Informe_NN/ con resultados/ (CSV),
     capturas/ (hechas automáticamente) y el PDF.
"""

import csv
import json
import os
import queue
import random
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, simpledialog, ttk

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
# Librerías incluidas en el proyecto (tema visual y USB): no hace falta instalarlas
sys.path.insert(0, os.path.join(HERE, "vendor"))
import ping_measure as pm  # noqa: E402

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # el panel funciona sin el log de la placa
    serial = None

try:
    import sv_ttk  # tema «Sun Valley» (estilo Windows 11): pip install sv-ttk
except ImportError:  # sin él, el panel funciona con el tema clásico
    sv_ttk = None

# Paleta de la interfaz
ACCENT = "#2f6fdf"
HEADER_BG = "#16324f"
HEADER_FG = "#ffffff"
HEADER_SUB = "#a9c4e4"
OK_COLOR = "#1e8449"
BAD_COLOR = "#c0392b"
MUTED = "#6b7785"

FIRMWARE = {
    "estacion": os.path.join(ROOT, "firmware", "estacion"),
    "router": os.path.join(ROOT, "firmware", "router"),
}
SDKCONFIG_NAME = "sdkconfig.esp32-c6-devkitm-1"
SDKCONFIG = os.path.join(FIRMWARE["estacion"], SDKCONFIG_NAME)
INFORMES_DIR = os.path.join(ROOT, "informes")          # Informe_01, Informe_02…
WORK_DIR = os.path.join(HERE, ".medidas")                # medidas en curso (oculta)
WORK_FILE = os.path.join(WORK_DIR, "medidas_actuales.json")
ROUTER_DEFAULT = ("TWT_Lab_C6", "practica1234")          # red de la placa router


def hide_path(path):
    """Marca un archivo/carpeta como oculto en Windows (no estorba al usuario)."""
    try:
        import ctypes
        FILE_ATTRIBUTE_HIDDEN = 0x02
        attrs = ctypes.windll.kernel32.GetFileAttributesW(path)
        if attrs != -1:
            ctypes.windll.kernel32.SetFileAttributesW(path, attrs | FILE_ATTRIBUTE_HIDDEN)
    except Exception:
        pass


CASE_TEXT = {"A": "Wi-Fi normal", "B": "placa router"}


def run_label(run):
    """«Resultados 3 · placa router · TWT_Lab_C6 · 28/11 18:33»"""
    when = (run.get("start") or "")[:16].replace("T", " ")
    try:
        when = datetime.fromisoformat(run["start"]).strftime("%d/%m %H:%M")
    except (KeyError, ValueError, TypeError):
        pass
    return (f"Resultados {run['id']} · {CASE_TEXT.get(run.get('case'), '?')} · "
            f"{run.get('ssid') or 'red ?'} · {when}")


def write_results_csv(dest_dir, run):
    """Escribe resumen_RNN.csv y pings_RNN.csv (un par por intento) en dest_dir."""
    os.makedirs(dest_dir, exist_ok=True)
    table = run.get("results", {})
    tag = f"R{run['id']:02d}"
    fields = ["run", "scenario", "ssid", "mode", "phy", "twt", "rssi", "current_ma",
              "est_ma", "awake_pct", "wakeups_s", "est_samples", "avg", "median", "p95",
              "max", "min", "loss", "n", "time", "ap", "ap_dtim", "ap_wifi6"]
    with open(os.path.join(dest_dir, f"resumen_{tag}.csv"), "w", newline="",
              encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore", delimiter=";")
        w.writeheader()
        for m in MODES:
            if m in table:
                row = dict(table[m], run=run["id"], scenario=run.get("case"),
                           ssid=run.get("ssid") or "")
                w.writerow({k: (str(v).replace(".", ",") if isinstance(v, float) else v)
                            for k, v in row.items()})
    with open(os.path.join(dest_dir, f"pings_{tag}.csv"), "w", newline="",
              encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["mode", "ping", "rtt_ms"])
        for m in MODES:
            for i, r in enumerate(table.get(m, {}).get("rtts", []) or [], 1):
                w.writerow([m, i, "TIMEOUT" if r is None else str(r).replace(".", ",")])


def import_old_csvs(folder):
    """Lee CSV de versiones anteriores del panel → {'A': {...}, 'B': {...}}."""
    import glob
    out = {"A": {}, "B": {}}

    def num(v):
        try:
            return float(str(v).replace(",", ".")) if v not in (None, "", "None") else None
        except ValueError:
            return None

    for path in sorted(glob.glob(os.path.join(folder, "resumen_*.csv"))):
        sc_file = "B" if path.endswith("_B.csv") else ("A" if path.endswith("_A.csv") else None)
        pings_path = path.replace("resumen_", "pings_")
        rtts = {}
        if os.path.exists(pings_path):
            with open(pings_path, encoding="utf-8-sig", newline="") as f:
                for r in csv.DictReader(f, delimiter=";"):
                    v = r.get("rtt_ms")
                    rtts.setdefault(r.get("mode"), []).append(
                        None if v in (None, "", "TIMEOUT") else num(v))
        with open(path, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f, delimiter=";"):
                m = r.get("mode")
                if m not in MODES:
                    continue
                sc = (r.get("scenario") or sc_file or
                      ("B" if r.get("ap") == "placa router" else "A")).upper()
                row = {k: num(r.get(k)) for k in
                       ("rssi", "current_ma", "est_ma", "awake_pct", "wakeups_s", "avg",
                        "median", "p95", "max", "min", "loss", "n", "ap_dtim", "est_samples")}
                row.update(mode=m, phy=r.get("phy") or "", twt=(r.get("twt") == "True"),
                           time=r.get("time") or "", ap=r.get("ap") or "",
                           ap_wifi6=r.get("ap_wifi6"), rtts=rtts.get(m, []))
                if row["n"] is not None:
                    row["n"] = int(row["n"])
                prev = out[sc].get(m)
                if prev is None or row["time"] >= prev.get("time", ""):
                    out[sc][m] = row
    return out
UDP_PORT = 5005
CMD_PORT = 5006
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

MODES = pm.MODES
MODE_INFO = {
    "WIFI4_ACTIVO": ("Wi-Fi 4 · siempre despierta",
                     "La antena está siempre encendida. Gasta mucho y contesta al "
                     "instante. Es la referencia."),
    "WIFI4_MODEM_DTIM": ("Wi-Fi 4 · ahorro clásico",
                         "Duerme, pero se despierta varias veces por segundo a "
                         "preguntar al router si hay algo para ella."),
    "WIFI6_ACTIVO": ("Wi-Fi 6 · siempre despierta",
                     "Igual que el modo 0 pero con Wi-Fi 6. Sirve para ver si Wi-Fi 6 "
                     "por sí solo cambia algo."),
    "WIFI6_MODEM_DTIM": ("Wi-Fi 6 · ahorro clásico",
                         "Igual que el modo 1 pero con Wi-Fi 6. Separa el efecto del "
                         "TWT del efecto de usar Wi-Fi 6."),
    "WIFI6_ITWT": ("Wi-Fi 6 · ahorro TWT",
                   "Pacta con el router despertarse solo cada ~5 s durante ~20 ms. "
                   "Debería gastar muy poco y tardar hasta 5 s en contestar."),
}
MODE_COLORS = ["#c0392b", "#e67e22", "#8e44ad", "#2980b9", "#27ae60"]
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


# ---------------------------------------------------------------------------
#  Utilidades
# ---------------------------------------------------------------------------
def read_sdkconfig(path=SDKCONFIG):
    vals = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r'^(CONFIG_[A-Z0-9_]+)="(.*)"\s*$', line)
                if m:
                    vals[m.group(1)] = m.group(2).replace('\\"', '"').replace("\\\\", "\\")
    return vals


def write_sdkconfig(values, path=SDKCONFIG):
    """Cambia (o añade) claves de texto en sdkconfig sin tocar el resto."""
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    for key, val in values.items():
        esc = str(val).replace("\\", "\\\\").replace('"', '\\"')
        new = f'{key}="{esc}"'
        for i, line in enumerate(lines):
            if line.startswith(key + "=") or line.startswith(f"# {key} is not set"):
                lines[i] = new
                break
        else:
            lines.append(new)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def capture_window(widget, path):
    """Guarda una captura PNG de la ventana (Windows, sin librerías extra).
    Se copia lo que hay en pantalla, así que antes se trae el panel al frente
    (si no, saldría la ventana que lo tape)."""
    try:
        widget.deiconify()
        widget.attributes("-topmost", True)
        widget.lift()
        widget.focus_force()
        widget.update()
        time.sleep(0.6)
        widget.update()
    except tk.TclError:
        pass
    try:
        return _copy_from_screen(widget, path)
    finally:
        try:
            widget.attributes("-topmost", False)
        except tk.TclError:
            pass


def _copy_from_screen(widget, path):
    widget.update_idletasks()
    x, y = widget.winfo_rootx(), widget.winfo_rooty()
    w, h = widget.winfo_width(), widget.winfo_height()
    ps = ("Add-Type -AssemblyName System.Drawing;"
          f"$b=New-Object System.Drawing.Bitmap {w},{h};"
          "$g=[System.Drawing.Graphics]::FromImage($b);"
          f"$g.CopyFromScreen({x},{y},0,0,$b.Size);"
          f"$b.Save('{path}',[System.Drawing.Imaging.ImageFormat]::Png)")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], creationflags=NO_WINDOW,
                   timeout=20)
    return os.path.exists(path)


def run_hidden(cmd):
    """Ejecuta un comando de Windows y devuelve su salida como texto."""
    try:
        out = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             creationflags=NO_WINDOW, timeout=10)
    except Exception:
        return ""
    for enc in ("utf-8", "cp850", "cp1252"):
        try:
            return out.stdout.decode(enc)
        except UnicodeDecodeError:
            continue
    return out.stdout.decode("utf-8", errors="replace")


def detect_wifi():
    """(ssid, contraseña, banda) de la red Wi-Fi a la que está conectado el PC."""
    ssid = band = None
    for line in run_hidden(["netsh", "wlan", "show", "interfaces"]).splitlines():
        m = re.match(r"^\s*SSID\s*:\s*(.+?)\s*$", line)
        if m and ssid is None:
            ssid = m.group(1)
        m = re.match(r"^\s*(Banda|Band)\s*:\s*(.+?)\s*$", line)
        if m:
            band = m.group(2)
    password = None
    if ssid:
        out = run_hidden(["netsh", "wlan", "show", "profile", f"name={ssid}", "key=clear"])
        m = re.search(r"(Contenido de la clave|Key Content)\s*:\s*(.+)", out)
        if m:
            password = m.group(2).strip()
    return ssid, password, band


def local_ip(towards="8.8.8.8"):
    """IP de este PC en la red (no envía nada, solo consulta la ruta)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((towards, 80))
        return s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()


def list_ports():
    """[(dispositivo, descripción legible, nº de serie)] con las placas primero.
    El nº de serie del USB propio del ESP32-C6 es su MAC: identifica la placa
    física aunque Windows le cambie el número de COM."""
    if serial is None:
        return []
    ports = []
    for p in serial.tools.list_ports.comports():
        vid = p.vid or 0
        sn = p.serial_number or ""
        if vid == 0x303A:
            desc = f"{p.device} · placa {sn[-8:] or '?'} · USB propio (se corta al dormir)"
            rank = 1
        elif vid in (0x10C4, 0x1A86, 0x0403):
            desc = f"{p.device} · conector UART de una placa"
            rank = 0
        else:
            desc = f"{p.device} · {p.description}"
            rank = 2
        ports.append((rank, p.device, desc, sn))
    return [(d, desc, sn) for _, d, desc, sn in sorted(ports)]


PORTS_MEMORY = os.path.join(HERE, ".puertos_placas.json")


def load_port_memory():
    try:
        with open(PORTS_MEMORY, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_port_memory(mem):
    try:
        with open(PORTS_MEMORY, "w", encoding="utf-8") as f:
            json.dump(mem, f, indent=1)
    except OSError:
        pass


def signal_text(rssi):
    if rssi is None:
        return "—"
    q = "buena" if rssi >= -60 else "regular" if rssi >= -70 else "mala"
    return f"{rssi} dBm ({q})"


def phy_text(phy):
    return {"HE20": "Wi-Fi 6 (HE20)", "HT20": "Wi-Fi 4 (HT20)",
            "HT40": "Wi-Fi 4 (HT40)"}.get(phy, phy or "—")


def fmt(v, nd=1):
    return "—" if v is None else f"{v:.{nd}f}"


# ---------------------------------------------------------------------------
#  Ventana principal
# ---------------------------------------------------------------------------
class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.quit_ev = threading.Event()
        self.stop_ev = threading.Event()
        self.serial_pause = threading.Event()
        self.role_port = {"medida": None, "router": None}   # COM de cada placa
        self.worker = None

        self.latest = {}          # último mensaje de la placa
        self.board_ip = None
        self.last_seq = None
        self.last_rx = None
        # Dos casos de medida, cada uno con su tabla:
        #   A = router Wi-Fi normal (permite probar TWT)
        #   B = placa router (trabajo extra; sin TWT)
        # Cada «Medir los 5 modos» es un intento: Resultados 1, 2, 3…
        #   {"id", "case": "A" (Wi-Fi normal) | "B" (placa router), "ssid", "start",
        #    "results": {modo: fila}}
        self.runs = []
        self.view_idx = None      # intento que se está viendo en la pestaña de resultados
        self.results = {}         # = self.runs[view_idx]["results"]
        self.router = {}          # último estado de la placa router (si la hay)
        self.collect_mode = None  # modo cuyos mensajes se están promediando
        self.collect = []
        self.session = datetime.now().strftime("%Y%m%d_%H%M%S")

        root.title("Práctica 1 · Wi-Fi 4 vs Wi-Fi 6 con TWT — ESP32-C6")
        root.geometry("1280x860")
        root.minsize(1100, 760)
        try:
            root.state("zoomed")  # maximizada
        except tk.TclError:
            pass
        self._styles()
        self._build()
        self._load_config()
        self.refresh_ports()

        threading.Thread(target=self._udp_loop, daemon=True).start()
        for role in ("medida", "router"):
            threading.Thread(target=self._serial_loop, args=(role,), daemon=True).start()
        root.after(100, self._poll)
        root.after(1000, self._tick)
        root.protocol("WM_DELETE_WINDOW", self.close)

    # ------------------------------------------------------------------ UI
    def _styles(self):
        if sv_ttk is not None:
            sv_ttk.set_theme("light")
        st = ttk.Style()
        if sv_ttk is None:  # tema clásico: imitar tarjetas y botón de acento
            st.theme_use("clam")
            st.configure("Card.TFrame", background="white", relief="solid", borderwidth=1)
            st.configure("Accent.TButton", background=ACCENT, foreground="white")
        self.bg = st.lookup("TFrame", "background") or "#fafafa"
        base = "Segoe UI Variable Text" if "Segoe UI Variable Text" in \
            self.root.tk.call("font", "families") else "Segoe UI"
        self.font = base
        st.configure("Section.TLabel", font=(base, 13, "bold"))
        st.configure("SectionSub.TLabel", font=(base, 9), foreground=MUTED)
        st.configure("CardT.TLabel", font=(base, 9), foreground=MUTED)
        st.configure("CardV.TLabel", font=(base, 14, "bold"))
        st.configure("Muted.TLabel", foreground=MUTED)
        st.configure("Treeview", rowheight=28)
        st.configure("Treeview.Heading", font=(base, 9, "bold"))
        st.configure("Mode.TButton", font=(base, 8), padding=(2, 4))
        st.configure("ModeOn.Accent.TButton", font=(base, 8, "bold"), padding=(2, 4))
        st.configure("TNotebook.Tab", font=(base, 10))

    def _section(self, parent, title, subtitle=None):
        """Tarjeta con título; devuelve (tarjeta, cuerpo) — el contenido va en el cuerpo."""
        card = ttk.Frame(parent, style="Card.TFrame", padding=(14, 10, 14, 12))
        head = ttk.Frame(card)
        head.pack(fill="x", pady=(0, 6))
        ttk.Label(head, text=title, style="Section.TLabel").pack(side="left")
        if subtitle:
            ttk.Label(head, text=subtitle, style="SectionSub.TLabel").pack(
                side="left", padx=(10, 0), pady=(4, 0))
        body = ttk.Frame(card)
        body.pack(fill="both", expand=True)
        return card, body

    def _header(self, r):
        """Cabecera de color con el título y tres indicadores de estado."""
        hd = tk.Frame(r, bg=HEADER_BG, height=64)
        hd.grid(row=0, column=0, sticky="ew")
        left = tk.Frame(hd, bg=HEADER_BG)
        left.pack(side="left", padx=18, pady=10)
        tk.Label(left, text="Wi-Fi 6 · TWT Lab", bg=HEADER_BG, fg=HEADER_FG,
                 font=(self.font, 17, "bold")).pack(anchor="w")
        tk.Label(left, text="Consumo y latencia de un ESP32-C6 · Wi-Fi 4 vs Wi-Fi 6 con "
                            "Target Wake Time", bg=HEADER_BG, fg=HEADER_SUB,
                 font=(self.font, 9)).pack(anchor="w")
        right = tk.Frame(hd, bg=HEADER_BG)
        right.pack(side="right", padx=18)
        self.pills = {}
        for key, text in (("scen", "Caso A"), ("router", "Router: —"),
                          ("board", "Placa: esperando")):
            p = tk.Label(right, text=text, bg="#24476b", fg=HEADER_FG,
                         font=(self.font, 9, "bold"), padx=12, pady=5)
            p.pack(side="right", padx=4)
            self.pills[key] = p

    def _pill(self, key, text, state=None):
        colors = {"ok": "#1e7a45", "bad": "#a93226", "warn": "#9a6b00", None: "#24476b"}
        self.pills[key].config(text=text, bg=colors.get(state, "#24476b"))

    def _build(self):
        r = self.root
        r.columnconfigure(0, weight=1)
        r.rowconfigure(3, weight=1)
        self._header(r)

        # ---- 1. Configuración --------------------------------------------
        card, cfg = self._section(r, "1 · Configurar y grabar las placas",
                                  "Wi-Fi al que se conectan y puerto USB de cada placa")
        card.grid(row=1, column=0, sticky="ew", padx=14, pady=(12, 6))
        self.v_ssid = tk.StringVar()
        self.v_pass = tk.StringVar()
        self.v_show = tk.BooleanVar(value=False)

        ttk.Label(cfg, text="Nombre del Wi-Fi:").grid(row=0, column=0, sticky="e")
        ttk.Entry(cfg, textvariable=self.v_ssid, width=26).grid(row=0, column=1, padx=4)
        ttk.Label(cfg, text="Contraseña:").grid(row=0, column=2, sticky="e")
        self.e_pass = ttk.Entry(cfg, textvariable=self.v_pass, width=20, show="•")
        self.e_pass.grid(row=0, column=3, padx=4)
        ttk.Checkbutton(cfg, text="ver", variable=self.v_show,
                        command=lambda: self.e_pass.config(
                            show="" if self.v_show.get() else "•")).grid(row=0, column=4)
        ttk.Button(cfg, text="Rellenar con mi Wi-Fi actual",
                   command=self.fill_wifi).grid(row=0, column=5, padx=(12, 4))

        # Una fila por placa: puerto USB, qué programa parece llevar, y grabar
        self.cb_role, self.l_role = {}, {}
        for row, role, label, fw, btn_text in (
                (1, "medida", "Placa MEDIDA (con el medidor):", "estacion",
                 "Grabar placa MEDIDA"),
                (2, "router", "Placa ROUTER (opcional):", "router", "Grabar placa ROUTER")):
            ttk.Label(cfg, text=label, font=(self.font, 9, "bold")).grid(
                row=row, column=0, sticky="e", pady=(8, 0))
            cb = ttk.Combobox(cfg, width=58, state="readonly")
            cb.grid(row=row, column=1, columnspan=3, sticky="w", padx=4, pady=(6, 0))
            cb.bind("<<ComboboxSelected>>", lambda e, r=role: self._port_changed(r))
            self.cb_role[role] = cb
            lab = ttk.Label(cfg, text="", style="Muted.TLabel", width=34)
            lab.grid(row=row, column=4, columnspan=2, sticky="w", pady=(6, 0))
            self.l_role[role] = lab
            b = ttk.Button(cfg, text=btn_text,
                           style="Accent.TButton" if role == "medida" else "TButton",
                           command=lambda f=fw: self.flash(f))
            b.grid(row=row, column=6, sticky="ew", pady=(6, 0), padx=4)
            if role == "medida":
                self.b_flash = b
            else:
                self.b_flash_r = b
        ttk.Button(cfg, text="↻ Buscar placas", command=self.refresh_ports).grid(
            row=1, column=7, rowspan=2, sticky="ns", pady=(6, 0), padx=4)
        self.l_cfg = ttk.Label(cfg, text="", style="Muted.TLabel")
        self.l_cfg.grid(row=3, column=0, columnspan=8, sticky="w", pady=(8, 0))

        # ---- 2. Estado + 3. Medidas --------------------------------------
        mid = ttk.Frame(r)
        mid.grid(row=2, column=0, sticky="ew", padx=14, pady=6)
        mid.columnconfigure(0, weight=3, uniform="mid")
        mid.columnconfigure(1, weight=2, uniform="mid")

        card, stf = self._section(mid, "2 · La placa ahora mismo",
                                  "se actualiza con cada mensaje (cada ≈ 5 s)")
        card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self.cards = {}
        names = [("mode", "Modo"), ("conn", "¿Envía mensajes?"), ("phy", "Tipo de Wi-Fi"),
                 ("twt", "Ahorro TWT pactado"), ("est", "Corriente según el código"),
                 ("awake", "Tiempo despierta"), ("rssi", "Señal"), ("ip", "IP de la placa")]
        for i, (key, title) in enumerate(names):
            c = ttk.Frame(stf, style="Card.TFrame", padding=(10, 6))
            c.grid(row=i // 4, column=i % 4, sticky="nsew", padx=3, pady=3)
            stf.columnconfigure(i % 4, weight=1, uniform="cards")
            ttk.Label(c, text=title, style="CardT.TLabel").pack(anchor="w")
            v = ttk.Label(c, text="—", style="CardV.TLabel")
            v.pack(anchor="w")
            self.cards[key] = v
        self.l_mode_info = ttk.Label(stf, text="Esperando el primer mensaje de la placa…",
                                     wraplength=700)
        self.l_mode_info.grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 2))
        self.l_router = ttk.Label(stf, text="Router: (si usas la placa router, su estado "
                                            "aparecerá aquí)", style="Muted.TLabel",
                                  wraplength=900)
        self.l_router.grid(row=5, column=0, columnspan=4, sticky="w", pady=(6, 0))

        ttk.Label(stf, text="Cambiar a modo (o pulsa BOOT en la placa):",
                  style="Muted.TLabel").grid(row=3, column=0, columnspan=4, sticky="w",
                                             pady=(4, 0))
        mb = ttk.Frame(stf)
        mb.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(2, 0))
        self.mode_btns = []
        for i, m in enumerate(MODES):
            wifi, what = MODE_INFO[m][0].split(" · ")
            b = ttk.Button(mb, text=f"{i} · {wifi}\n{what}", style="Mode.TButton",
                           command=lambda i=i: self.switch_mode(i))
            b.grid(row=0, column=i, sticky="ew", padx=1)
            mb.columnconfigure(i, weight=1, uniform="m")
            self.mode_btns.append(b)

        card, msf = self._section(mid, "3 · Medir", "corriente y latencia de cada modo")
        card.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        self.v_count = tk.IntVar(value=50)
        self.v_wait = tk.DoubleVar(value=5.0)
        self.v_stab = tk.IntVar(value=30)
        self.v_ask = tk.BooleanVar(value=True)
        row = ttk.Frame(msf)
        row.pack(fill="x")
        ttk.Label(row, text="Pings por modo").pack(side="left")
        ttk.Spinbox(row, from_=5, to=200, increment=5, width=5,
                    textvariable=self.v_count).pack(side="left", padx=(4, 12))
        ttk.Label(row, text="Esperar entre pings, máx (s)").pack(side="left")
        ttk.Spinbox(row, from_=0, to=10, increment=1, width=4,
                    textvariable=self.v_wait).pack(side="left", padx=(4, 0))
        row_b = ttk.Frame(msf)
        row_b.pack(fill="x", pady=(4, 0))
        ttk.Label(row_b, text="Tras cambiar de modo, esperar (s)").pack(side="left")
        ttk.Spinbox(row_b, from_=0, to=120, increment=5, width=4,
                    textvariable=self.v_stab).pack(side="left", padx=4)
        ttk.Checkbutton(msf, text="Preguntarme la lectura del medidor (mA) en cada modo",
                        variable=self.v_ask).pack(anchor="w", pady=6)
        row2 = ttk.Frame(msf)
        row2.pack(fill="x", pady=2)
        self.b_all = ttk.Button(row2, text="▶  Medir los 5 modos",
                                style="Accent.TButton", command=self.measure_all)
        self.b_all.pack(side="left", expand=True, fill="x")
        self.b_one = ttk.Button(row2, text="Solo el modo actual",
                                command=self.measure_current)
        self.b_one.pack(side="left", padx=4)
        self.b_stop = ttk.Button(row2, text="■ Parar", command=self.stop_ev.set,
                                 state="disabled")
        self.b_stop.pack(side="left")
        self.pb = ttk.Progressbar(msf, mode="determinate")
        self.pb.pack(fill="x", pady=(10, 4))
        self.l_status = ttk.Label(msf, text="Listo.", wraplength=520)
        self.l_status.pack(anchor="w")
        self.l_time = ttk.Label(msf, text="", style="Muted.TLabel", wraplength=520)
        self.l_time.pack(anchor="w")
        self.v_count.trace_add("write", lambda *a: self._estimate())
        self.v_wait.trace_add("write", lambda *a: self._estimate())
        self.v_stab.trace_add("write", lambda *a: self._estimate())
        self._estimate()

        # ---- Pestañas: resultados / gráficas / mensajes / registro -------
        nb = ttk.Notebook(r)
        nb.grid(row=3, column=0, sticky="nsew", padx=14, pady=(6, 14))
        self.nb = nb

        tab_res = ttk.Frame(nb, padding=6)
        nb.add(tab_res, text="  Tabla de resultados  ")
        sel = ttk.Frame(tab_res)
        sel.pack(fill="x", pady=(0, 6))
        ttk.Label(sel, text="Ver:", font=(self.font, 10, "bold")).pack(side="left")
        self.cb_runs = ttk.Combobox(sel, state="readonly", width=70)
        self.cb_runs.pack(side="left", padx=6)
        self.cb_runs.bind("<<ComboboxSelected>>",
                          lambda e: self._view_run(self.cb_runs.current()))
        ttk.Button(sel, text="🗑 Borrar estos resultados",
                   command=self.delete_run).pack(side="left", padx=6)
        self.l_runs = ttk.Label(sel, text="", style="Muted.TLabel")
        self.l_runs.pack(side="left", padx=6)
        self.b_report = ttk.Button(sel, text="📄  Crear informe", style="Accent.TButton",
                                   command=self.make_report)
        self.b_report.pack(side="right", padx=2)
        ttk.Button(sel, text="📁 Abrir carpeta de informes",
                   command=self._open_informes).pack(side="right", padx=2)
        cols = ("mode", "phy", "twt", "rssi", "ma", "est", "awake", "wk", "avg", "med", "p95",
                "max", "loss", "n")
        heads = ("Modo", "Wi-Fi", "TWT", "Señal (dBm)", "I medidor (mA)", "I código (mA)",
                 "Despierta (%)", "Despertares/s", "RTT medio (ms)", "Mediana (ms)",
                 "p95 (ms)", "Máx (ms)", "Pérdidas (%)", "Pings")
        self.tree = ttk.Treeview(tab_res, columns=cols, show="headings", height=6)
        for c, h in zip(cols, heads):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=150 if c == "mode" else 90, anchor="center")
        for m in MODES:
            self.tree.insert("", "end", iid=m, values=(m,) + ("—",) * (len(cols) - 1))
        self.tree.pack(fill="x")
        self.tree.bind("<Double-1>", self._edit_current)
        foot = ttk.Frame(tab_res)
        foot.pack(fill="x", pady=6)
        ttk.Label(foot, text="Doble clic en una fila para escribir o corregir su corriente (mA).",
                  foreground="#777").pack(side="left")
        self.l_concl = ttk.Label(tab_res, text="", wraplength=1180, justify="left",
                                 font=("Segoe UI", 10))
        self.l_concl.pack(anchor="w", pady=(6, 0))

        tab_ch = ttk.Frame(nb)
        nb.add(tab_ch, text="  Gráficas  ")
        self.canvas = tk.Canvas(tab_ch, background=self.bg, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self._draw_charts())

        tab_tel = ttk.Frame(nb, padding=6)
        nb.add(tab_tel, text="  Mensajes de la placa  ")
        tcols = ("hora", "dt", "seq", "mode", "phy", "twt", "rssi")
        theads = ("Hora", "Tiempo desde el anterior", "Nº", "Modo", "Wi-Fi", "TWT", "Señal")
        self.ttel = ttk.Treeview(tab_tel, columns=tcols, show="headings")
        for c, h in zip(tcols, theads):
            self.ttel.heading(c, text=h)
            self.ttel.column(c, width=150 if c in ("mode", "dt") else 100, anchor="center")
        sb = ttk.Scrollbar(tab_tel, orient="vertical", command=self.ttel.yview)
        self.ttel.configure(yscrollcommand=sb.set)
        self.ttel.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        tab_log = ttk.Frame(nb, padding=6)
        nb.add(tab_log, text="  Registro (USB y grabación)  ")
        self.log = tk.Text(tab_log, wrap="none", font=("Consolas", 9), background="#1e1e1e",
                           foreground="#d4d4d4", insertbackground="white")
        lsb = ttk.Scrollbar(tab_log, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=lsb.set)
        self.log.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")
        self.log.tag_config("ok", foreground="#6ad46a")
        self.log.tag_config("err", foreground="#ff6b6b")
        self.log.tag_config("warn", foreground="#f0c674")
        self.log.tag_config("me", foreground="#61afef")

    # ------------------------------------------------------- configuración
    def _load_config(self):
        vals = read_sdkconfig()
        self.v_ssid.set(vals.get("CONFIG_WIFI_SSID", ""))
        self.v_pass.set(vals.get("CONFIG_WIFI_PASSWORD", ""))
        if self.v_ssid.get() in ("", "WiFi6_Lab"):
            self.l_cfg.config(text="Pon el Wi-Fi al que se conectará la placa (o pulsa "
                                   "«Rellenar con mi Wi-Fi actual») y graba la placa.")
        else:
            self.l_cfg.config(text="Datos leídos de la última grabación. Si la placa ya "
                                   "tiene este programa, no hace falta volver a grabarla. "
                                   "El PC tiene que estar conectado a ese mismo Wi-Fi.")
        self._load_measurements()

    # ------------------------------------------------- medidas en curso
    def _load_measurements(self):
        """Recupera las medidas guardadas (sobreviven a cerrar el panel). La primera
        vez importa los CSV de versiones anteriores (tools/.medidas/importadas)."""
        data = None
        if os.path.exists(WORK_FILE):
            try:
                with open(WORK_FILE, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = None
        if data is None:
            old = os.path.join(WORK_DIR, "importadas")
            if os.path.isdir(old):
                data = import_old_csvs(old)
        if not data:
            self._refresh_runs()
            return
        if "runs" in data:
            self.runs = data["runs"]
        else:   # formato anterior {"A": {...}, "B": {...}} → un intento por caso
            for sc in ("A", "B"):
                res = data.get(sc) or {}
                if res:
                    times = sorted(r.get("time") or "" for r in res.values())
                    self.runs.append({"id": len(self.runs) + 1, "case": sc, "ssid": "",
                                      "start": times[0] if times else "", "results": res})
        self._refresh_runs(len(self.runs) - 1 if self.runs else None)
        self._save()
        if self.runs:
            self._status(f"Recuperados {len(self.runs)} resultados guardados "
                         "(elígelos en «Ver» de la pestaña de resultados).")

    # ------------------------------------------------------------- intentos
    def _detect_case(self):
        """A = Wi-Fi normal; B = placa router (si llegan sus mensajes de estado)."""
        alive = self.router and time.monotonic() - self.router.get("t", 0) < 20
        return "B" if alive else "A"

    def _new_run(self):
        case = self._detect_case()
        if case == "B" and self.router.get("ssid"):
            ssid = self.router["ssid"]          # la red la crea la placa router
        else:
            ssid = detect_wifi()[0] if sys.platform == "win32" else None
        run = {"id": max((r["id"] for r in self.runs), default=0) + 1,
               "case": case, "ssid": ssid or "",
               "start": datetime.now().isoformat(timespec="seconds"), "results": {}}
        self.runs.append(run)
        self._refresh_runs(len(self.runs) - 1)
        self._save()
        return run

    def _run_by_id(self, rid):
        return next((r for r in self.runs if r["id"] == rid), None)

    def _refresh_runs(self, select=None):
        self.cb_runs["values"] = [run_label(r) for r in self.runs]
        if select is None:
            select = self.view_idx if self.view_idx is not None and \
                self.view_idx < len(self.runs) else len(self.runs) - 1
        self._view_run(select)

    def _view_run(self, idx):
        if idx is None or idx < 0 or idx >= len(self.runs):
            self.view_idx, self.results = None, {}
            self.cb_runs.set("Todavía no hay resultados: pulsa «Medir los 5 modos».")
            self.l_runs.config(text="")
        else:
            self.view_idx = idx
            self.results = self.runs[idx]["results"]
            self.cb_runs.current(idx)
            self.cb_runs.selection_clear()   # sin el texto resaltado en azul
            self.l_runs.config(text=f"{len(self.runs)} resultado"
                                    f"{'s' if len(self.runs) != 1 else ''} guardado"
                                    f"{'s' if len(self.runs) != 1 else ''}")
        for m in MODES:
            self.tree.item(m, values=(m,) + ("—",) * (len(self.tree["columns"]) - 1))
        self._refresh_table()

    def delete_run(self):
        if self.view_idx is None:
            return
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Borrar", "Espera a que termine la medida en curso.")
            return
        run = self.runs[self.view_idx]
        if not messagebox.askyesno(
                "Borrar resultados",
                f"¿Borrar «{run_label(run)}»?\n\n"
                "Los informes ya creados en la carpeta «informes» no se tocan."):
            return
        del self.runs[self.view_idx]
        self._refresh_runs(min(self.view_idx, len(self.runs) - 1) if self.runs else None)
        self._save()
        self._status("Resultados borrados.")

    def fill_wifi(self):
        ssid, pwd, band = detect_wifi()
        if not ssid:
            messagebox.showwarning("Wi-Fi", "Este PC no parece estar conectado a ningún Wi-Fi.")
            return
        self.v_ssid.set(ssid)
        if pwd:
            self.v_pass.set(pwd)
        msg = f"Wi-Fi «{ssid}» detectado."
        if not pwd:
            msg += " No he podido leer la contraseña: escríbela tú."
        if band and "5" in band:
            msg += (" Ojo: el PC está conectado por 5 GHz y la placa solo usa 2,4 GHz. "
                    "Si el router da el mismo nombre en las dos bandas no hay problema.")
        self.l_cfg.config(text=msg)

    NONE_PORT = "(ninguna / no conectada)"

    def refresh_ports(self):
        """Rellena los dos desplegables. Recuerda qué placa física (por su nº de
        serie) era la MEDIDA y cuál la ROUTER aunque cambie el número de COM."""
        self.ports = list_ports()
        mem = load_port_memory()
        values = [self.NONE_PORT] + [d for _, d, _ in self.ports]
        by_sn = {sn: i for i, (_, _, sn) in enumerate(self.ports) if sn}
        used = set()
        for role in ("medida", "router"):
            cb = self.cb_role[role]
            cb["values"] = values
            idx = by_sn.get(mem.get(role))
            if idx is None:   # sin recuerdo: la primera libre (router: ninguna)
                free = [i for i in range(len(self.ports)) if i not in used]
                idx = free[0] if (role == "medida" and free) else None
            if idx is not None:
                used.add(idx)
                cb.current(idx + 1)
            else:
                cb.current(0)
            self.l_role[role].config(text="", foreground="#777")
        if not self.ports:
            self.l_cfg.config(text="No se ve ninguna placa por USB (conéctala y pulsa "
                                   "«↻ Buscar placas»)." if serial else
                                   "Falta pyserial: pip install pyserial")
        for role in ("medida", "router"):
            self._port_changed(role, save=False)

    def _port_changed(self, role, save=True):
        sel = self.cb_role[role].current() - 1
        port = self.ports[sel][0] if 0 <= sel < len(self.ports) else None
        other = "router" if role == "medida" else "medida"
        if port and port == self.role_port.get(other):
            # la misma placa no puede tener los dos papeles
            self.cb_role[other].current(0)
            self.role_port[other] = None
        self.role_port[role] = port
        self.l_role[role].config(text="", foreground="#777")
        if save:
            mem = load_port_memory()
            for r in ("medida", "router"):
                s = self.cb_role[r].current() - 1
                mem[r] = self.ports[s][2] if 0 <= s < len(self.ports) else None
            save_port_memory(mem)

    def flash(self, which):
        if which == "router" and not self.v_ssid.get().strip():
            # la red del router aún no existe: proponer el nombre por defecto
            self.v_ssid.set(ROUTER_DEFAULT[0])
            self.v_pass.set(ROUTER_DEFAULT[1])
        ssid, pwd = self.v_ssid.get().strip(), self.v_pass.get()
        if not ssid:
            messagebox.showwarning("Falta el Wi-Fi", "Escribe el nombre del Wi-Fi.")
            return
        if pwd and len(pwd) < 8:
            messagebox.showwarning("Contraseña", "Las contraseñas Wi-Fi tienen 8 caracteres "
                                                 "o más. Revísala.")
            return
        if self.worker and self.worker.is_alive():
            return
        name = "MEDIDA" if which == "estacion" else "ROUTER"
        role = "medida" if which == "estacion" else "router"
        port = self.role_port.get(role)
        if not port:
            messagebox.showwarning(f"Placa {name}",
                                   f"Elige en el desplegable «Placa {name}» el puerto USB de "
                                   "esa placa (pulsa «↻ Buscar placas» si no aparece).")
            return
        if which == "router" and not messagebox.askokcancel(
                "Grabar placa ROUTER",
                f"Vas a convertir la placa del puerto {port} en un router que crea la red "
                f"«{ssid}».\n\n¿Es la placa correcta? (La que NO lleva el medidor.)"):
            return
        fw = FIRMWARE[which]
        write_sdkconfig({"CONFIG_WIFI_SSID": ssid, "CONFIG_WIFI_PASSWORD": pwd},
                        os.path.join(fw, SDKCONFIG_NAME))
        self.nb.select(3)
        self._log(f"── Grabando la placa {name} (Wi-Fi «{ssid}»). Tarda 1–3 min ──", "me")
        for b in (self.b_flash, self.b_flash_r):
            b.config(state="disabled")
        self.l_cfg.config(text=f"Compilando y grabando la placa {name}… mira la pestaña "
                               "«Registro».")
        self.worker = threading.Thread(target=self._flash_worker, args=(port, fw), daemon=True)
        self.worker.start()

    def _flash_worker(self, port, fw):
        self.serial_pause.set()
        time.sleep(1.0)  # dejar que se cierre el puerto
        cmd = [sys.executable, "-m", "platformio", "run", "-t", "upload"]
        if port:
            cmd += ["--upload-port", port]
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        rc = -1
        self.flash_out = []
        try:
            p = subprocess.Popen(cmd, cwd=fw, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env, creationflags=NO_WINDOW)
            for raw in p.stdout:
                line = raw.decode("utf-8", errors="replace").rstrip()
                self.flash_out.append(line)
                self.q.put(("log", line))
            rc = p.wait()
        except Exception as e:
            self.q.put(("log", f"ERROR lanzando PlatformIO: {e}"))
        self.serial_pause.clear()
        self.q.put(("flash_done", rc))

    # ------------------------------------------------------- hilos de E/S
    def _udp_loop(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("0.0.0.0", UDP_PORT))
        except OSError as e:
            self.q.put(("udp_error", str(e)))
            return
        sock.settimeout(0.5)
        while not self.quit_ev.is_set():
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                p = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            self.q.put(("telemetry", (p, addr[0], time.monotonic())))
        sock.close()

    def _serial_loop(self, role):
        """Lee el registro de la placa con el papel `role` ('medida'/'router')."""
        if serial is None:
            return
        tag = "MEDIDA" if role == "medida" else "ROUTER"
        ser = None
        last_err = None
        while not self.quit_ev.is_set():
            port = self.role_port.get(role)
            if self.serial_pause.is_set() or not port:
                if ser:
                    ser.close()
                    ser = None
                time.sleep(0.3)
                continue
            if ser is None or ser.port != port:
                if ser:
                    ser.close()
                try:
                    ser = serial.Serial()
                    ser.port, ser.baudrate, ser.timeout = port, 115200, 0.3
                    ser.dtr = False   # no reiniciar la placa al abrir
                    ser.rts = False
                    ser.open()
                    self.q.put(("log_me", f"── [{tag}] Leyendo el registro por {port} ──"))
                    last_err = None
                except Exception as e:
                    ser = None
                    msg = f"── [{tag}] No puedo abrir {port} ({type(e).__name__}); reintento… ──"
                    if msg != last_err:
                        self.q.put(("log_me", msg))
                        last_err = msg
                    time.sleep(2)
                    continue
            try:
                raw = ser.readline()
            except Exception:
                try:
                    ser.close()
                except Exception:
                    pass
                ser = None
                self.q.put(("log_me", f"── [{tag}] USB desconectado (el USB propio del "
                                      "chip se corta cuando la placa duerme) ──"))
                time.sleep(1)
                continue
            if raw:
                line = ANSI_RE.sub("", raw.decode("utf-8", errors="replace")).rstrip()
                self.q.put(("serial", (role, line)))

    # ------------------------------------------------- bucle de la interfaz
    def _poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                getattr(self, "_on_" + kind)(data)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _tick(self):
        if self.last_rx is not None:
            ago = time.monotonic() - self.last_rx
            limit = 12 if self.latest.get("mode") == "WIFI6_ITWT" else 9
            ok = ago < limit
            self.cards["conn"].config(text=f"{'Sí' if ok else 'NO'} · hace {ago:.0f} s",
                                      foreground=OK_COLOR if ok else BAD_COLOR)
            mode = self.latest.get("mode", "")
            idx = MODES.index(mode) if mode in MODES else None
            self._pill("board", (f"● Placa: modo {idx}" if idx is not None else "● Placa")
                       if ok else "● Placa: sin mensajes", "ok" if ok else "bad")
        if self.router:
            alive = time.monotonic() - self.router.get("t", 0) < 15
            n = len(self.router.get("clients", []))
            self._pill("router", f"● Router: {n} cliente{'s' if n != 1 else ''}"
                       if alive else "● Router: sin señal", "ok" if alive else "bad")
        self._pill("scen", "Red: " + CASE_TEXT[self._detect_case()])
        self.root.after(1000, self._tick)

    def _log(self, text, tag=None):
        if tag is None:
            low = text.lower()
            if "✅" in text or "success" in low or "conectado al ap" in low:
                tag = "ok"
            elif "❌" in text or text.startswith("E (") or "error" in low or "failed" in low:
                tag = "err"
            elif text.startswith("W (") or "rechaz" in low or "warning" in low:
                tag = "warn"
        self.log.insert("end", text + "\n", tag or ())
        if int(self.log.index("end-1c").split(".")[0]) > 3000:
            self.log.delete("1.0", "500.0")
        self.log.see("end")

    def _on_log(self, text):
        self._log(text)

    def _on_log_me(self, text):
        self._log(text, "me")

    def _on_serial(self, data):
        role, line = data
        self._log(f"[{'MEDIDA' if role == 'medida' else 'ROUTER'}] {line}")
        # ¿Qué programa lleva la placa de ese puerto? (por lo que escribe)
        looks = None
        if "ROUTER" in line[:20] or "Router de la práctica" in line:
            looks = "router"
        elif any(k in line for k in ("TWT_MAIN", "Modo actual", " WIFI:", " MODE:", " UDP:")):
            looks = "medida"
        if looks:
            ok = looks == role
            self.l_role[role].config(
                text=("✔ lleva el programa correcto" if ok else
                      f"⚠ lleva el programa de la placa {looks.upper()}"),
                foreground="#1e8449" if ok else "#c0392b")
        if role != "medida":
            return
        m = re.search(r"IP obtenida: (\d+\.\d+\.\d+\.\d+)", line)
        if m:
            self.board_ip = m.group(1)
            self.cards["ip"].config(text=self.board_ip)
        if "iTWT SETUP rechazado" in line:
            self._status("⚠ El router ha RECHAZADO el TWT: no tiene Wi-Fi 6 con TWT en "
                         "2,4 GHz. El modo 4 se comportará como el 3.")

    def _on_udp_error(self, err):
        messagebox.showerror("Puerto 5005 ocupado",
                             f"No puedo escuchar los mensajes de la placa ({err}).\n"
                             "¿Tienes abierto udp_server.py? Ciérralo y abre de nuevo el panel.")

    def _on_telemetry(self, data):
        p, ip, t = data
        if p.get("device") == "ROUTER":
            self._on_router(p, ip)
            return
        if p.get("dst") == "b":
            self._hello(ip)   # la placa aún no sabe dónde está el panel
        seq = p.get("seq")
        dt = None
        if self.last_rx is not None and isinstance(seq, int) and self.last_seq is not None \
                and seq == self.last_seq + 1:
            dt = t - self.last_rx
        self.last_seq, self.last_rx = seq, t
        self.board_ip = ip
        self.latest = dict(p, t=t, ip=ip)

        mode = p.get("mode", "?")
        idx = MODES.index(mode) if mode in MODES else None
        self.cards["mode"].config(text=f"{idx} · {mode}" if idx is not None else mode,
                                  foreground=MODE_COLORS[idx] if idx is not None else "black")
        self.cards["phy"].config(text=phy_text(p.get("phy")))
        twt = p.get("twt_active")
        if mode == "WIFI6_ITWT":
            self.cards["twt"].config(text="Sí, aceptado" if twt else "No (¿rechazado?)",
                                     foreground="#1e8449" if twt else "#c0392b")
        else:
            self.cards["twt"].config(text="No se usa en este modo", foreground="#777")
        self.cards["rssi"].config(text=signal_text(p.get("rssi")))
        self.cards["ip"].config(text=ip)
        if p.get("est_ma") is not None:
            self.cards["est"].config(text=f"≈ {p['est_ma']:.1f} mA")
            self.cards["awake"].config(text=f"{p.get('awake_pct', 0):.1f} % · "
                                            f"{p.get('wakeups_s', 0):.1f} desp./s")
        else:
            self.cards["est"].config(text="(graba la placa)")
            self.cards["awake"].config(text="—")
        if self.collect_mode == mode and p.get("est_ma") is not None and seq not in (0, None):
            self.collect.append(p)   # el nº 0 incluye el arranque: se descarta
        if idx is not None:
            self.l_mode_info.config(text=MODE_INFO[mode][1])
            for i, b in enumerate(self.mode_btns):
                b.configure(style="ModeOn.Accent.TButton" if i == idx else "Mode.TButton")

        self.ttel.insert("", 0, values=(
            datetime.now().strftime("%H:%M:%S"), f"{dt:.1f} s" if dt is not None else "—",
            seq, mode, p.get("phy"), "sí" if twt else "no", p.get("rssi")))
        kids = self.ttel.get_children()
        if len(kids) > 300:
            self.ttel.delete(*kids[300:])

    def _hello(self, ip):
        """Decirle a la placa la IP del panel (responde a su broadcast)."""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.sendto(b"HELLO", (ip, CMD_PORT))
            s.close()
        except OSError:
            pass

    def _on_router(self, p, ip):
        self.router = dict(p, ip=ip, t=time.monotonic())
        clients = p.get("clients", [])
        wifi = "Wi-Fi 6" if p.get("ax") else "Wi-Fi 4 (b/g/n)"
        desc = ", ".join(f"{c.get('ip')} ({c.get('rssi')} dBm)" for c in clients) or "ninguno"
        self.l_router.config(
            text=f"Router (placa): «{p.get('ssid')}» · canal {p.get('channel')} · {wifi} · "
                 f"DTIM {p.get('dtim')} (cada {p.get('dtim', 1) * p.get('beacon_tu', 100) * 1.024:.0f}"
                 f" ms) · sin TWT · clientes: {desc}",
            foreground="#1a5276")

    def _on_flash_done(self, rc):
        for b in (self.b_flash, self.b_flash_r):
            b.config(state="normal")
        if rc == 0:
            self.l_cfg.config(text="✅ Placa grabada. Pulsa su botón RESET para que arranque el "
                                   "programa (por el USB propio del chip se queda en modo "
                                   "grabación hasta un reinicio físico).")
            self._log("── Grabación correcta · pulsa RESET en la placa ──", "ok")
            # Por el USB propio del ESP32-C6 (Windows), la herramienta de grabación
            # deja el chip en modo grabación hasta un reinicio físico.
            messagebox.showinfo(
                "Pulsa RESET",
                "Placa grabada correctamente.\n\n"
                "Ahora pulsa una vez el botón RESET (RST) de esa placa —sin tocar BOOT— "
                "para que arranque el programa nuevo.\n"
                "(También vale desenchufarla y volver a enchufarla.)")
        else:
            self.l_cfg.config(text="❌ Falló la grabación. Mira el final de la pestaña "
                                   "«Registro» (¿está la placa conectada al puerto elegido?).")
            self._log(f"── La grabación falló (código {rc}) ──", "err")
            out = "\n".join(getattr(self, "flash_out", [])[-60:])
            if any(k in out for k in ("Could not open", "Failed to connect",
                                      "No serial data received", "port is busy",
                                      "Write timeout")):
                self.l_cfg.config(text="❌ No se pudo hablar con la placa (suele ser porque "
                                       "está dormida). Ponla en modo grabación y repite.")
                messagebox.showwarning(
                    "Pon la placa en modo grabación",
                    "La placa no responde por USB (si está en un modo de ahorro, su USB "
                    "se apaga al dormir).\n\n"
                    "1. Mantén pulsado BOOT.\n"
                    "2. Sin soltarlo, pulsa y suelta RESET (RST).\n"
                    "3. Suelta BOOT. (No se enciende nada: es normal.)\n"
                    "4. Pulsa ↻ junto al puerto USB y vuelve a pulsar «Grabar placa».\n"
                    "5. Al terminar, pulsa RESET una vez para arrancar el programa.")

    def _status(self, text):
        self.l_status.config(text=text)

    def _on_status(self, text):
        self._status(text)

    def _on_progress(self, data):
        done, total = data
        self.pb.config(maximum=max(total, 1), value=done)

    def _on_ping(self, data):
        mode, i, n, rtt = data
        self._status(f"{mode}: ping {i}/{n} → "
                     f"{'sin respuesta' if rtt is None else f'{rtt:.0f} ms'}")

    def _on_ask_current(self, data):
        mode, ev, holder = data
        idx = MODES.index(mode)
        holder.append(simpledialog.askfloat(
            "Lectura del multímetro",
            f"Modo {idx} · {mode}\n\n"
            "Escribe la corriente media en mA (0,120 A = 120 mA).\n\n"
            "Con el medidor USB: pon a cero su contador de mAh, espera 3 minutos y\n"
            "calcula  mA = mAh × 20.  (Imprescindible en el modo TWT, donde el número\n"
            "salta; en los demás modos vale con leer la pantalla.)\n\n"
            "Mientras tanto el panel va promediando la corriente que estima el código.\n\n"
            "Cancelar = saltarlo y escribirlo luego (doble clic en la tabla).",
            parent=self.root, minvalue=0))
        ev.set()

    def _on_result(self, row):
        mode = row["mode"]
        run = self._run_by_id(row.get("run"))
        if run is None:   # el intento se borró mientras se medía
            return
        table = run["results"]
        prev = table.get(mode, {})
        if row.get("current_ma") is None and prev.get("current_ma") is not None:
            row["current_ma"] = prev["current_ma"]
        table[mode] = row
        self._refresh_table()
        self._save()

    def _on_worker_done(self, msg):
        for b in (self.b_all, self.b_one):
            b.config(state="normal")
        self.b_stop.config(state="disabled")
        self._status(msg)
        self.nb.select(0)

    def _on_info(self, data):
        title, text = data
        messagebox.showinfo(title, text)

    # -------------------------------------------------------- cambio de modo
    def switch_mode(self, idx):
        if not self.board_ip:
            messagebox.showinfo("Cambiar de modo", "Aún no ha llegado ningún mensaje de la "
                                "placa. Espera a que aparezca o pulsa BOOT en la placa.")
            return
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Cambiar de modo", "Hay una medida o grabación en marcha.")
            return
        self.stop_ev.clear()
        self._status(f"Pidiendo a la placa que pase al modo {idx} · {MODES[idx]}…")

        def job():
            ok = self._switch_blocking(idx)
            self.q.put(("status", f"✅ La placa está en {MODES[idx]}." if ok else
                        f"❌ La placa no ha confirmado el cambio a {MODES[idx]}. "
                        "Prueba con el botón BOOT."))
        threading.Thread(target=job, daemon=True).start()

    def _send_cmd(self, text, timeout):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        try:
            s.sendto(text.encode(), (self.board_ip, CMD_PORT))
            return s.recvfrom(64)[0].decode(errors="replace")
        except OSError:
            return None
        finally:
            s.close()

    def _switch_blocking(self, idx, wait_s=120):
        """Pide el modo idx y espera a que la placa vuelva a enviar mensajes en él."""
        target = MODES[idx]
        if self.latest.get("mode") == target:
            return True
        t0 = time.monotonic()
        for _ in range(4):  # en TWT la orden puede tardar una ventana (~5 s)
            if self.stop_ev.is_set():
                return False
            if self._send_cmd(f"MODE {idx}", 6.0):
                break
        while time.monotonic() - t0 < wait_s:
            if self.stop_ev.is_set():
                return False
            if self.latest.get("mode") == target and self.latest.get("t", 0) > t0:
                return True
            self.q.put(("status", f"Esperando a que la placa se reinicie en {target}… "
                                  f"({time.monotonic() - t0:.0f} s)"))
            time.sleep(1)
        return False

    # ---------------------------------------------------------------- medir
    def _estimate(self):
        try:
            n, w, s = self.v_count.get(), self.v_wait.get(), self.v_stab.get()
        except (tk.TclError, ValueError):
            return
        per_mode = s + n * (w / 2 + 0.3) + 15
        self.l_time.config(text=f"Duración aproximada: {per_mode / 60:.1f} min por modo · "
                                f"{5 * per_mode / 60:.0f} min los 5 modos "
                                f"(el modo TWT tarda algo más).")

    def measure_all(self):
        self._start(MODES)

    def measure_current(self):
        mode = self.latest.get("mode")
        if mode not in MODES:
            messagebox.showinfo("Medir", "Aún no sé en qué modo está la placa: espera a que "
                                         "llegue su primer mensaje.")
            return
        self._start([mode])

    def _start(self, modes):
        if not self.board_ip:
            messagebox.showinfo("Medir", "Aún no ha llegado ningún mensaje de la placa.\n\n"
                                "Comprueba que está grabada con tu Wi-Fi y la IP de este PC, "
                                "y que el cortafuegos de Windows deja pasar a Python.")
            return
        if self.worker and self.worker.is_alive():
            return
        try:
            params = (int(self.v_count.get()), float(self.v_wait.get()),
                      int(self.v_stab.get()), bool(self.v_ask.get()))
        except (tk.TclError, ValueError):
            messagebox.showwarning("Medir", "Revisa los números de la configuración de medida.")
            return
        # «Medir los 5 modos» = intento nuevo (Resultados N). «Solo el modo actual» se
        # añade al último intento si es la misma red; si no, también abre uno nuevo.
        last = self.runs[-1] if self.runs else None
        case_now = self._detect_case()
        ssid_now = (self.router.get("ssid") if case_now == "B" else detect_wifi()[0]) or ""
        if len(modes) == len(MODES) or last is None or \
                last.get("case") != case_now or (last.get("ssid") or "") != ssid_now:
            run = self._new_run()
        else:
            run = last
            self._refresh_runs(len(self.runs) - 1)
        self.nb.select(0)
        self.stop_ev.clear()
        for b in (self.b_all, self.b_one):
            b.config(state="disabled")
        self.b_stop.config(state="normal")
        self._status(f"Midiendo → {run_label(run)}")
        self.worker = threading.Thread(target=self._measure_worker,
                                       args=(modes,) + params + (run["id"],), daemon=True)
        self.worker.start()

    def _sleep(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.stop_ev.is_set():
                return False
            time.sleep(max(0.0, min(0.2, end - time.monotonic())))
        return True

    def _measure_worker(self, modes, count, max_wait, stab, ask, run_id):
        run = self._run_by_id(run_id) or {}
        scen = run.get("case", "A")
        total, done = len(modes) * count, 0
        self.q.put(("progress", (0, total)))
        try:
            for mode in modes:
                idx = MODES.index(mode)
                if self.latest.get("mode") != mode:
                    self.q.put(("status", f"Cambiando la placa al modo {idx} · {mode}…"))
                    if not self._switch_blocking(idx):
                        if not self.stop_ev.is_set():
                            self.q.put(("info", ("Cambio de modo", f"La placa no ha pasado a "
                                        f"{mode}. Pulsa BOOT hasta llegar a ese modo y vuelve "
                                        "a medir.")))
                        break

                for left in range(stab, 0, -1):
                    self.q.put(("status", f"Modo {idx} · {mode}: dejando que se estabilice "
                                          f"({left} s)…"))
                    if not self._sleep(1):
                        return
                if mode == "WIFI6_ITWT" and not self.latest.get("twt_active"):
                    for left in range(30, 0, -1):
                        if self.latest.get("twt_active"):
                            break
                        self.q.put(("status", f"Esperando a que el router acepte el TWT "
                                              f"({left} s)…"))
                        if not self._sleep(1):
                            return

                # Desde aquí se promedia la corriente estimada por el código
                # (mismo periodo en que se lee el medidor y se hacen los ping)
                self.collect = []
                self.collect_mode = mode

                current = None
                if ask:
                    ev, holder = threading.Event(), []
                    self.q.put(("ask_current", (mode, ev, holder)))
                    while not ev.wait(0.2):
                        if self.stop_ev.is_set():
                            return
                    current = holder[0] if holder else None

                info = dict(self.latest)
                rtts = []
                for i in range(count):
                    if not self._sleep(random.uniform(0, max_wait)):
                        break
                    rtt = pm.ping_once(self.board_ip, 10)
                    rtts.append(rtt)
                    done += 1
                    self.q.put(("ping", (mode, i + 1, count, rtt)))
                    self.q.put(("progress", (done, total)))
                samples = list(self.collect)
                self.collect_mode = None
                last = self.latest
                if not samples and last.get("mode") == mode and last.get("est_ma") is not None:
                    samples = [last]   # medida muy corta: usar el último mensaje
                if not rtts:
                    break

                def mean(key):
                    v = [s[key] for s in samples if isinstance(s.get(key), (int, float))]
                    return sum(v) / len(v) if v else None
                st = pm.compute_stats(rtts)
                self.q.put(("result", {
                    "mode": mode, "phy": info.get("phy"), "rssi": info.get("rssi"),
                    "twt": info.get("twt_active"), "current_ma": current,
                    "est_ma": mean("est_ma"), "awake_pct": mean("awake_pct"),
                    "wakeups_s": mean("wakeups_s"), "est_samples": len(samples),
                    "avg": st["avg"], "median": st["median"], "p95": st["p95"],
                    "max": st["max"], "min": st["min"], "loss": st["loss_pct"],
                    "n": st["count"], "rtts": rtts,
                    "time": datetime.now().isoformat(timespec="seconds"),
                    # router usado: placa router (con su DTIM) o router externo
                    "scenario": scen, "run": run_id,
                    "ap": ("placa router" if self.router and
                           time.monotonic() - self.router.get("t", 0) < 30 else "externo"),
                    "ap_dtim": self.router.get("dtim") if self.router else None,
                    "ap_wifi6": self.router.get("ax") if self.router else None}))
                if self.stop_ev.is_set():
                    break
        finally:
            self.collect_mode = None
            msg = ("Medida parada." if self.stop_ev.is_set() else
                   "✅ Medida terminada. Cuando tengas los casos que quieras, pulsa "
                   "«Crear informe».")
            self.q.put(("worker_done", msg))

    # ------------------------------------------------------ tabla y guardar
    def _edit_current(self, event):
        mode = self.tree.identify_row(event.y)
        if not mode or self.view_idx is None:
            return
        row = self.results.setdefault(mode, {"mode": mode})
        v = simpledialog.askfloat("Corriente", f"Corriente media de {mode} en mA:",
                                  parent=self.root, minvalue=0,
                                  initialvalue=row.get("current_ma"))
        if v is not None:
            row["current_ma"] = v
            self._refresh_table()
            self._save()

    def _refresh_table(self):
        for m in MODES:
            r = self.results.get(m)
            if not r:
                continue
            twt = "—" if m != "WIFI6_ITWT" else ("sí" if r.get("twt") else "NO")
            self.tree.item(m, values=(
                m, phy_text(r.get("phy")).split(" (")[0] if r.get("phy") else "—", twt,
                r.get("rssi", "—") if r.get("rssi") is not None else "—",
                fmt(r.get("current_ma")), fmt(r.get("est_ma")), fmt(r.get("awake_pct")),
                fmt(r.get("wakeups_s")), fmt(r.get("avg")), fmt(r.get("median")),
                fmt(r.get("p95")), fmt(r.get("max")), fmt(r.get("loss")),
                r.get("n", "—")))
        self._conclusions()
        self._draw_charts()

    def _conclusions(self):
        R = self.results
        lines = []

        def ma(m):
            return R.get(m, {}).get("current_ma")

        def rtt(m):
            return R.get(m, {}).get("avg")

        d1, t4 = "WIFI4_MODEM_DTIM", "WIFI6_ITWT"
        if ma(d1) and ma(t4):
            saving = (1 - ma(t4) / ma(d1)) * 100
            lines.append(f"• Consumo: con TWT la placa gasta {ma(t4):.1f} mA frente a "
                         f"{ma(d1):.1f} mA del Wi-Fi 4 clásico → ahorro del {saving:.0f} %.")
        if rtt(d1) and rtt(t4):
            ratio = rtt(t4) / rtt(d1)
            comp = (f"{ratio:.0f} veces más" if ratio >= 1.5 else
                    "prácticamente lo mismo; si el TWT estaba activo, revisa la medida")
            lines.append(f"• Latencia: con TWT tarda de media {rtt(t4):.0f} ms en contestar "
                         f"frente a {rtt(d1):.0f} ms del Wi-Fi 4 clásico ({comp}).")
        if ma("WIFI4_ACTIVO") and ma("WIFI6_ACTIVO"):
            diff = (ma("WIFI6_ACTIVO") / ma("WIFI4_ACTIVO") - 1) * 100
            lines.append(f"• Wi-Fi 6 sin ahorro vs Wi-Fi 4 sin ahorro: {diff:+.0f} % de "
                         "consumo (por sí solo, Wi-Fi 6 apenas cambia el gasto).")
        if ma(d1) and ma("WIFI6_MODEM_DTIM") and ma(t4):
            lines.append(f"• El ahorro viene del TWT y no del protocolo: Wi-Fi 6 con ahorro "
                         f"clásico gasta {ma('WIFI6_MODEM_DTIM'):.1f} mA, parecido a Wi-Fi 4 "
                         f"({ma(d1):.1f} mA); solo con TWT baja a {ma(t4):.1f} mA.")
        def est(m):
            return R.get(m, {}).get("est_ma")

        def rr(m, k):
            return R.get(m, {}).get(k)

        if est(d1) and est(t4):
            lines.append(
                f"• Según el código: con TWT ≈ {est(t4):.1f} mA frente a ≈ {est(d1):.1f} mA "
                f"del Wi-Fi 4 clásico (ahorro {(1 - est(t4) / est(d1)) * 100:.0f} %). "
                f"Con TWT la placa está despierta el {rr(t4, 'awake_pct'):.1f} % del tiempo "
                f"({rr(t4, 'wakeups_s'):.1f} despertares/s) frente al "
                f"{rr(d1, 'awake_pct'):.1f} % ({rr(d1, 'wakeups_s'):.1f} despertares/s).")
        pairs = [(m, ma(m) - est(m)) for m in MODES if ma(m) is not None and est(m) is not None]
        if len(pairs) >= 2:
            diffs = [d for _, d in pairs]
            lines.append(
                f"• Medidor vs código: el medidor marca entre {min(diffs):.0f} y "
                f"{max(diffs):.0f} mA más que la estimación. Es el consumo fijo del resto de la "
                "placa (chip USB, LED de encendido, regulador), que el código no ve. Cuanto "
                "más parecida sea esa diferencia en todos los modos, mejor encaja el modelo.")
        if R.get(t4) and R[t4].get("twt") is False:
            lines.append("• ⚠ En el modo TWT el router NO aceptó el TWT: ese resultado no es "
                         "válido (repite con un router Wi-Fi 6 con TWT en 2,4 GHz).")
        if lines:
            lines.insert(0, "Conclusiones automáticas (revísalas con tus datos):")
        self.l_concl.config(text="\n".join(lines))

    def _save(self):
        """Guarda las medidas en curso (tools/.medidas, oculta). Se recuperan al
        abrir el panel; los resultados «oficiales» van en cada Informe_NN."""
        os.makedirs(WORK_DIR, exist_ok=True)
        hide_path(WORK_DIR)
        tmp = WORK_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"runs": self.runs}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, WORK_FILE)

    def _open_informes(self):
        os.makedirs(INFORMES_DIR, exist_ok=True)
        os.startfile(INFORMES_DIR)

    # --------------------------------------------------------------- informe
    def make_report(self):
        """Crea informes/Informe_NN/ con resultados/ (CSV), capturas/ (del panel)
        y el PDF. Todo automático: un solo botón."""
        runs = [r for r in self.runs if r.get("results")]
        if not runs:
            messagebox.showinfo("Crear informe", "Todavía no hay resultados.\n\n"
                                "Pulsa «Medir los 5 modos» primero.")
            return
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Crear informe", "Espera a que termine la medida en curso.")
            return
        self._save()
        os.makedirs(INFORMES_DIR, exist_ok=True)
        nums = [int(d[8:]) for d in os.listdir(INFORMES_DIR)
                if re.fullmatch(r"Informe_\d+", d)]
        folder = os.path.join(INFORMES_DIR, f"Informe_{(max(nums) + 1 if nums else 1):02d}")
        res_dir = os.path.join(folder, "resultados")
        cap_dir = os.path.join(folder, "capturas")
        os.makedirs(res_dir)
        os.makedirs(cap_dir)
        self.b_report.config(state="disabled")
        self._status(f"Creando {os.path.basename(folder)}: guardando resultados y capturas…")

        for run in runs:
            write_results_csv(res_dir, run)
        self._write_report_config(res_dir)

        # Capturas de la tabla y las gráficas de cada intento (RNN_…png)
        prev_view, prev_tab = self.view_idx, self.nb.index(self.nb.select())
        shots = 0
        for i, run in enumerate(self.runs):
            if not run.get("results"):
                continue
            self._view_run(i)
            for idx, name in ((0, "tabla_resultados"), (1, "graficas")):
                self.nb.select(idx)
                self.root.update()
                self._draw_charts()
                path = os.path.join(cap_dir, f"R{run['id']:02d}_{name}.png")
                if capture_window(self.root, path):
                    shots += 1
        self._view_run(prev_view)
        self.nb.select(prev_tab)
        self._status(f"Creando {os.path.basename(folder)}: {shots} capturas hechas, "
                     "generando el PDF…")
        self._run_tool("generar_informe.py", "Informe", args=["--dir", folder])

    def _write_report_config(self, res_dir):
        """configuracion.json: cómo estaba montado el ensayo al crear el informe."""
        def board(role):
            port = self.role_port.get(role)
            sn = next((s for d, _, s in self.ports if d == port), None) if port else None
            return {"puerto": port, "id": sn}
        est = read_sdkconfig(os.path.join(FIRMWARE["estacion"], SDKCONFIG_NAME))
        raw = {}
        try:
            with open(os.path.join(FIRMWARE["estacion"], SDKCONFIG_NAME),
                      encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = re.match(r"^(CONFIG_[A-Z0-9_]+)=(\d+)\s*$", line)
                    if m:
                        raw[m.group(1)] = int(m.group(2))
        except OSError:
            pass
        router = {k: v for k, v in self.router.items() if k not in ("t", "clients")}
        try:
            params = {"pings_por_modo": int(self.v_count.get()),
                      "espera_max_entre_pings_s": float(self.v_wait.get()),
                      "estabilizacion_s": int(self.v_stab.get()),
                      "timeout_ping_s": 10,
                      "pide_lectura_medidor": bool(self.v_ask.get())}
        except (tk.TclError, ValueError):
            params = {}
        cfg = {
            "creado": datetime.now().isoformat(timespec="seconds"),
            "wifi_ssid": est.get("CONFIG_WIFI_SSID") or self.v_ssid.get(),
            "placa_medida": board("medida"),
            "placa_router": board("router"),
            "router_placa_estado": router or None,
            "twt_intervalo_s": raw.get("CONFIG_TWT_WAKE_INTERVAL_SEC", 5),
            "twt_ventana_ms": raw.get("CONFIG_TWT_WAKE_DURATION_MS", 20),
            "telemetria_intervalo_ms": raw.get("CONFIG_TELEMETRY_INTERVAL_MS", 5000),
            "modelo_i_despierta_ma": raw.get("CONFIG_EST_AWAKE_MA", 80),
            "modelo_i_sueno_ua": raw.get("CONFIG_EST_SLEEP_UA", 180),
            "parametros_medida": params,
            "intentos": [{"id": r["id"], "red": CASE_TEXT.get(r.get("case")),
                          "caso": r.get("case"), "ssid": r.get("ssid"),
                          "inicio": r.get("start"), "modos": len(r.get("results", {}))}
                         for r in self.runs if r.get("results")],
            "ultima_telemetria": {k: v for k, v in self.latest.items() if k != "t"},
        }
        with open(os.path.join(res_dir, "configuracion.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)

    def _run_tool(self, script, title, open_result=True, args=()):
        def job():
            try:
                out = subprocess.run([sys.executable, os.path.join(HERE, script), *args],
                                     cwd=ROOT, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, creationflags=NO_WINDOW,
                                     env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                                     timeout=300)
                text = out.stdout.decode("utf-8", errors="replace")
                self.q.put(("tool_done", (title, out.returncode, text, open_result)))
            except Exception as e:
                self.q.put(("tool_done", (title, -1, str(e), False)))
        self._status(f"{title}…")
        threading.Thread(target=job, daemon=True).start()

    def _on_tool_done(self, data):
        title, rc, text, open_result = data
        self.b_report.config(state="normal")
        for line in text.splitlines():
            self._log(line)
        last = [l for l in text.splitlines() if l.startswith("RESULTADO:")]
        target = last[-1].split(":", 1)[1].strip() if last else None
        if rc == 0 and target:
            self._status(f"✅ {title}: {target}")
            warn = [l for l in text.splitlines() if l.startswith("AVISO")]
            if warn:
                messagebox.showwarning(title, "\n".join(warn))
            if open_result and os.path.exists(target):
                os.startfile(target)
        else:
            self._status(f"❌ {title}: falló (mira la pestaña «Registro»).")


    # ------------------------------------------------------------- gráficas
    def _draw_charts(self):
        c = self.canvas
        c.delete("all")
        W, H = c.winfo_width(), c.winfo_height()
        if W < 50:
            return
        half = W // 2
        self._bars(c, 0, 0, half, H, "Consumo medio (mA) — menos es mejor",
                   [self.results.get(m, {}).get("current_ma") for m in MODES], "mA", False,
                   vals2=[self.results.get(m, {}).get("est_ma") for m in MODES],
                   legend=("medidor", "código"))
        self._bars(c, half, 0, W - half, H, "Tiempo medio de respuesta (ms) — escala log",
                   [self.results.get(m, {}).get("avg") for m in MODES], "ms", True)

    def _bars(self, c, x0, y0, w, h, title, vals, unit, log, vals2=None, legend=None):
        import math
        c.create_text(x0 + 20, y0 + 20, text=title, anchor="w", font=("Segoe UI", 11, "bold"))
        import tkinter.font as tkfont
        f9 = tkfont.Font(family="Segoe UI", size=9)
        label_w = max(f9.measure(f"{i} · {MODE_INFO[m][0]}") for i, m in enumerate(MODES))
        left = x0 + 20 + label_w + 12
        top, right = y0 + 50, x0 + w - f9.measure("0000.0 mA") - 20
        bh = max(14, min(36, (h - 80) // 5 - 12))
        vals2 = vals2 or [None] * len(vals)
        present = [v for v in list(vals) + list(vals2) if v]
        if not present:
            c.create_text(x0 + w / 2, y0 + h / 2, text="Sin datos todavía", fill="#999",
                          font=("Segoe UI", 11))
        vmax = max(present) if present else 1
        lo = min(present) if present else 1

        def scale(v):
            if log:
                a, b = math.log10(max(lo / 2, 0.1)), math.log10(vmax * 1.1)
                return (math.log10(v) - a) / (b - a) if b > a else 1
            return v / (vmax * 1.05)

        if legend:  # leyenda: barra de color = medidor, gris = código
            lx = x0 + w - 230
            c.create_rectangle(lx, y0 + 14, lx + 14, y0 + 26, fill="#555", outline="")
            c.create_text(lx + 18, y0 + 20, text=legend[0], anchor="w", font=("Segoe UI", 9))
            c.create_rectangle(lx + 100, y0 + 14, lx + 114, y0 + 26, fill="#bbb", outline="")
            c.create_text(lx + 118, y0 + 20, text=legend[1], anchor="w", font=("Segoe UI", 9))

        for i, (m, v, v2) in enumerate(zip(MODES, vals, vals2)):
            y = top + i * (bh + 12)
            c.create_text(left - 10, y + bh / 2, text=f"{i} · {MODE_INFO[m][0]}", anchor="e",
                          font=("Segoe UI", 9))
            c.create_rectangle(left, y, right, y + bh, outline="#eee", fill="#fafafa")
            # con dos series: arriba el medidor (color), abajo el código (gris)
            rows = [(v, y, y + bh, MODE_COLORS[i])] if not legend else [
                (v, y, y + bh / 2, MODE_COLORS[i]), (v2, y + bh / 2, y + bh, "#bbb")]
            for val, ya, yb, color in rows:
                if val:
                    x = left + max(2, (right - left) * scale(val))
                    c.create_rectangle(left, ya, x, yb, outline="", fill=color)
                    c.create_text(x + 6, (ya + yb) / 2, text=f"{val:.1f} {unit}", anchor="w",
                                  font=("Segoe UI", 8 if legend else 9, "bold"))

    # --------------------------------------------------------------- cerrar
    def close(self):
        self.quit_ev.set()
        self.stop_ev.set()
        self.root.after(300, self.root.destroy)


def main():
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # texto nítido
        except Exception:
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
