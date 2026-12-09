# -*- coding: utf-8 -*-
"""
teclado_overlay.py
Muestra las teclas y los clics del mouse en pantalla (estilo Carnac) para grabar videotutoriales.

Para compilar como ejecutable (una sola vez, o cada que se actualiza este script):
pip install pyinstaller
pyinstaller --noconsole --onedir --name TecladoOverlay teclado_overlay.py
Copia la carpeta atajos/ junto al .exe generado en dist/TecladoOverlay/, comprime esa carpeta y compártela. 
Tus colaboradores solo descomprimen y ejecutan, sin Python, sin pip y sin permisos de administrador. 
El config.json se crea solo al primer arranque. Pesará unos 150-250 MB por PySide6.

Instalación (WinPython, sin permisos de administrador):
    pip install PySide6 pyyaml

Uso:
    python teclado_overlay.py         (o pythonw.exe para ejecutarlo sin consola)
    Ctrl derecho + F9  -> activa / desactiva
    Icono de bandeja   -> cubrir barra de tareas, recargar configuración, abrir carpeta, salir

Archivos (junto a este script):
    config.json     colores, tamaños, posición y tiempos (se crea solo la primera vez)
    atajos/*.yml    nombres de comandos por programa; el campo "process" es el nombre del .exe
                    En "keys": "+" = teclas simultáneas, "," = secuencia (ej. "W, A" para el muro de Revit)

Notas técnicas:
  * Los hooks WH_KEYBOARD_LL / WH_MOUSE_LL corren en un hilo propio y solo encolan eventos.
  * Los acentos NO se duplican porque se traduce con ToUnicodeEx(flags=4), que no altera el
    estado de teclas muertas de Windows; la composición (´ + o = ó) se hace aquí.
  * No captura teclas de ventanas ejecutadas como administrador.
"""
import copy
import ctypes
import json
import logging
import os
import queue
import sys
import threading
import time
import unicodedata
from collections import deque
from ctypes import wintypes
from pathlib import Path

try:
    import yaml
except ImportError:  # la app funciona sin YAML, pero sin nombres de comandos
    yaml = None

from PySide6.QtCore import QEasingCurve, QObject, QPointF, QRectF, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import (QAction, QColor, QCursor, QFont, QFontDatabase, QFontMetrics, QIcon, QPainter,
                           QPen, QPixmap)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

if getattr(sys, 'frozen', False):
    BASE = Path(sys.executable).resolve().parent
else:
    BASE = Path(__file__).resolve().parent

CONFIG_PATH = BASE / "config.json"
SHORTCUTS_DIR = BASE / "atajos"
logging.basicConfig(filename=str(BASE / "teclado_overlay.log"), level=logging.WARNING,
                    format="%(asctime)s %(levelname)s %(message)s")

# --------------------------------------------------------------------------- configuración
DEFAULT_CONFIG = {
    "general": {
        "iniciar_activado": True,
        "mostrar_texto_escrito": True,
        "mostrar_clic_con_modificador": True,
        "bloquear_atajo_activacion": True,   # evita que F9 llegue al programa (requiere reiniciar)
        "excluir": [
            "printscreen",
            "shift+win+s",
            "shift+win+r",
            "ctrl+1",
            "ctrl+2",
            "ctrl+3",
            "ctrl+4",
            "ctrl+5",
            "ctrl+6"
        ]
    },
    "posicion": {
        "monitor": 0,
        "esquina": "inferior_derecha",   # inferior|superior + _derecha|_izquierda
        "margen_x": 40,
        "margen_y": 40,
    },
    "burbujas": {
        "max_visibles": 4,
        "duracion_ms": 3000,
        "fade_ms": 600,
        "agrupar_texto_ms": 1500,
        "max_caracteres_texto": 30,
        "tiempo_secuencia_ms": 1500,
        "ancho_ventana": 760,
        "fuente": "Montserrat SemiBold",
        "tam_fuente": 36,
        "tam_subtitulo": 22,
        "negrita": True,
        "radio_esquinas": 12,
        "relleno_x": 18,
        "relleno_y": 10,
        "separacion": 8
    },
    "colores": {
        "fondo": "#90001738",
        "borde": "#33FFFFFF",
        "texto": "#FFF8F9FA",
        "subtitulo": "#FF50D4FF",
        "aviso_fondo": "#E0204A80",
        "clic_izquierdo": "#FFFF8C1A",
        "clic_derecho": "#FF2D8CFF",
        "clic_central": "#FFFFD21F"
    },
    "clic": {
        "radio_inicial": 8,
        "radio_max": 48,
        "duracion_ms": 900,
        "grosor": 5,
        "opacidad_relleno": 0.20,
    },
    "privacidad": {
        "activado": True,
        "monitor": 0,
        "ancho": 128,
        "alto": 24,
        "margen_x": 172,
        "margen_y": 0,
        "color": "#FFFFFFFF",
    },
    "barra_tareas": {
        "activado": True,        # cubre la barra de tareas al iniciar
        "monitor": 0,
        "color": "#FFD9D9D9",
        "centro": {"ancho": 1280, "alto": 48},
        "derecha": {"ancho": 100, "alto": 48},
    },
    "nombres_teclas": {},   # ej. {"shift": "Mayús", "enter": "Intro"}
}


def deep_merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            deep_merge(base[k], v)
        else:
            base[k] = v


def load_config():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            deep_merge(cfg, json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            logging.exception("config.json inválido; se usan los valores por defecto")
    else:
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False),
                               encoding="utf-8")
    return cfg


# --------------------------------------------------------------------------- Win32
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HMODULE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HANDLE
user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.ToUnicodeEx.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_ubyte),
                               wintypes.LPWSTR, ctypes.c_int, wintypes.UINT, wintypes.HANDLE]
user32.ToUnicodeEx.restype = ctypes.c_int
user32.MapVirtualKeyExW.argtypes = [wintypes.UINT, wintypes.UINT, wintypes.HANDLE]
user32.MapVirtualKeyExW.restype = wintypes.UINT
user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
user32.GetKeyboardLayout.restype = wintypes.HANDLE
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetKeyState.restype = ctypes.c_short
user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_KEYDOWN, WM_SYSKEYDOWN = 0x0100, 0x0104
WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN = 0x0201, 0x0204, 0x0207
WM_QUIT = 0x0012

VK_LSHIFT, VK_RSHIFT, VK_LCONTROL, VK_RCONTROL = 0xA0, 0xA1, 0xA2, 0xA3
VK_LMENU, VK_RMENU, VK_LWIN, VK_RWIN = 0xA4, 0xA5, 0x5B, 0x5C
VK_F9, VK_CAPITAL = 0x78, 0x14
MOD_VKS = {VK_LSHIFT, VK_RSHIFT, VK_LCONTROL, VK_RCONTROL, VK_LMENU, VK_RMENU, VK_LWIN, VK_RWIN}
FAKE_CTRL_SCAN = 0x21D   # Ctrl "fantasma" que Windows genera con AltGr

SPECIAL = {0x08: "backspace", 0x09: "tab", 0x0D: "enter", 0x13: "pause", 0x14: "capslock",
           0x1B: "esc", 0x20: "space", 0x21: "pageup", 0x22: "pagedown", 0x23: "end",
           0x24: "home", 0x25: "left", 0x26: "up", 0x27: "right", 0x28: "down",
           0x2C: "printscreen", 0x2D: "insert", 0x2E: "delete", 0x5D: "menu",
           0x90: "numlock", 0x91: "scrolllock"}
for _i in range(24):
    SPECIAL[0x70 + _i] = "f%d" % (_i + 1)

NAMES = {"backspace": "Retroceso", "tab": "Tab", "enter": "Enter", "pause": "Pausa",
         "capslock": "Bloq Mayús", "esc": "Esc", "space": "Espacio", "pageup": "RePág",
         "pagedown": "AvPág", "end": "Fin", "home": "Inicio", "left": "←", "up": "↑",
         "right": "→", "down": "↓", "printscreen": "ImprPant", "insert": "Ins",
         "delete": "Supr", "menu": "Menú", "numlock": "Bloq Num", "scrolllock": "Bloq Despl",
         "ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "win": "Win"}
for _i in range(1, 25):
    NAMES["f%d" % _i] = "F%d" % _i

CLIC_NAMES = {"l": "Clic", "r": "Clic derecho", "m": "Clic central"}
CLIC_COLORS = {"l": "clic_izquierdo", "r": "clic_derecho", "m": "clic_central"}

# Teclas muertas -> diacrítico combinante (para componer ´+o = ó nosotros mismos)
DEAD = {"\u00b4": "\u0301", "`": "\u0300", "\u00a8": "\u0308", "^": "\u0302", "~": "\u0303",
        "\u02dc": "\u0303", "\u02c6": "\u0302"}


def foreground_process():
    """Nombre del .exe de la ventana activa, en minúsculas y sin extensión."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(0x1000, False, pid.value)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = wintypes.DWORD(520)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.splitext(os.path.basename(buf.value))[0].lower()
        return ""
    finally:
        kernel32.CloseHandle(h)


def current_layout():
    hwnd = user32.GetForegroundWindow()
    tid = user32.GetWindowThreadProcessId(hwnd, None) if hwnd else 0
    return user32.GetKeyboardLayout(tid)


def translate(vk, sc, hkl, shift, caps, altgr):
    """Traduce una tecla a texto SIN modificar el estado de teclas muertas (flag 0x4).
    Devuelve (n, texto): n<0 tecla muerta, n==0 sin carácter, n>0 caracteres."""
    st = (ctypes.c_ubyte * 256)()
    if shift:
        st[0x10] = 0x80
        st[VK_LSHIFT] = 0x80
    if caps:
        st[VK_CAPITAL] = 0x01
    st[0x90] = 0x01   # NumLock activo
    if altgr:
        st[0x11] = 0x80
        st[0x12] = 0x80
    buf = ctypes.create_unicode_buffer(8)
    n = user32.ToUnicodeEx(vk, sc, st, buf, 8, 0x4, hkl)
    return n, buf[:abs(n)] if n else ""


def base_key(vk, hkl):
    """Nombre canónico de la tecla para combinaciones (sin Shift/Ctrl/Alt)."""
    if vk in SPECIAL:
        return SPECIAL[vk]
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk).lower()
    r = user32.MapVirtualKeyExW(vk, 2, hkl) & 0x7FFFFFFF   # MAPVK_VK_TO_CHAR
    return chr(r).lower() if r else None


def harden(widget, click_through=True):
    """Ventana sin foco, fuera de Alt+Tab; opcionalmente transparente al mouse."""
    try:
        hwnd = int(widget.winId())
        st = user32.GetWindowLongPtrW(hwnd, -20)
        ex = 0x08000000 | 0x80 | 0x80000 | (0x20 if click_through else 0)
        user32.SetWindowLongPtrW(hwnd, -20, st | ex)
    except Exception:
        logging.exception("harden")


# --------------------------------------------------------------------------- atajos YAML
MODS = ("ctrl", "alt", "shift", "win")
ALIAS = {"control": "ctrl", "windows": "win", "meta": "win", "cmd": "win", "option": "alt",
         "escape": "esc", "return": "enter", "del": "delete", "ins": "insert",
         "pgup": "pageup", "pgdn": "pagedown", "page up": "pageup", "page down": "pagedown",
         "spacebar": "space", "space bar": "space", "bksp": "backspace",
         "plus": "+", "minus": "-"}


def parse_step(step):
    s = step.strip().lower().replace(" and ", "+")
    if not s:
        return []
    plus = s.endswith("+")
    if plus:
        s = s[:-1]
    parts = [p.strip() for p in s.split("+") if p.strip()]
    if plus:
        parts.append("+")
    mods, keys = set(), []
    for p in parts:
        if p.endswith(" arrow"):
            p = p[:-6].strip()
        p = ALIAS.get(p, p)
        if p in MODS:
            mods.add(p)
        else:
            keys.append(p)
    if not keys:
        return []
    first = keys[0]
    tokens = ["+".join([m for m in MODS if m in mods] + [first])]
    return tokens + keys[1:]                      # "Alt+Space+n": teclas extra como pasos siguientes


def parse_sequence(text):
    tokens = []
    for step in text.split(","):
        tokens += parse_step(step)
    return tuple(tokens)


def load_rules():
    rules, maxlen = {}, {}
    SHORTCUTS_DIR.mkdir(exist_ok=True)
    if yaml is None:
        logging.warning("PyYAML no está instalado: pip install pyyaml")
        return rules, maxlen
    files = sorted(list(SHORTCUTS_DIR.glob("*.yml")) + list(SHORTCUTS_DIR.glob("*.yaml")))
    for f in files:
        try:
            data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            proc = str(data.get("process") or f.stem).lower()
            if proc.endswith(".exe"):
                proc = proc[:-4]
            d = rules.setdefault(proc, {})
            for item in data.get("shortcuts") or []:
                name = str(item.get("name", "")).strip()
                for k in item.get("keys") or []:
                    seq = parse_sequence(str(k))
                    if seq and name:
                        d.setdefault(seq, name)
                        maxlen[proc] = max(maxlen.get(proc, 1), len(seq))
        except Exception:
            logging.exception("Error leyendo %s", f)
    return rules, maxlen


# --------------------------------------------------------------------------- hooks
class Hooks(threading.Thread):
    """Hooks globales en un hilo con su propio bucle de mensajes. Solo encolan eventos."""

    def __init__(self, q, block_toggle):
        super().__init__(daemon=True)
        self.q, self.block = q, block_toggle
        self.tid = None
        self.ready = threading.Event()
        self._rctrl = False
        self._swallow_up = False
        self._kb = HOOKPROC(self._kb_proc)   # referencias vivas (evita el GC)
        self._ms = HOOKPROC(self._ms_proc)
        self.hk = self.hm = None

    def _kb_proc(self, n, w, l):
        try:
            if n == 0:
                kb = ctypes.cast(l, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                vk = kb.vkCode
                down = w in (WM_KEYDOWN, WM_SYSKEYDOWN)
                swallow = False
                if vk == VK_RCONTROL:
                    self._rctrl = down
                elif vk == VK_F9 and self.block:
                    if down and self._rctrl:
                        swallow, self._swallow_up = True, True
                    elif not down and self._swallow_up:
                        swallow, self._swallow_up = True, False
                self.q.put_nowait(("k", down, vk, kb.scanCode, kb.flags))
                if swallow:
                    return 1
        except Exception:
            pass
        return user32.CallNextHookEx(None, n, w, l)

    def _ms_proc(self, n, w, l):
        try:
            if n == 0:
                if w == WM_LBUTTONDOWN:
                    self.q.put_nowait(("m", "l"))
                elif w == WM_RBUTTONDOWN:
                    self.q.put_nowait(("m", "r"))
                elif w == WM_MBUTTONDOWN:
                    self.q.put_nowait(("m", "m"))
        except Exception:
            pass
        return user32.CallNextHookEx(None, n, w, l)

    def run(self):
        self.tid = kernel32.GetCurrentThreadId()
        hmod = kernel32.GetModuleHandleW(None)
        self.hk = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb, hmod, 0)
        self.hm = user32.SetWindowsHookExW(WH_MOUSE_LL, self._ms, hmod, 0)
        if not self.hk or not self.hm:
            logging.error("No se pudieron instalar los hooks (error %s)", ctypes.get_last_error())
        self.ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        for h in (self.hk, self.hm):
            if h:
                user32.UnhookWindowsHookEx(h)

    def stop(self):
        if self.tid:
            user32.PostThreadMessageW(self.tid, WM_QUIT, 0, 0)


# --------------------------------------------------------------------------- interfaz
FLAGS = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
         Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowTransparentForInput |
         Qt.WindowType.WindowDoesNotAcceptFocus)
# Variante que absorbe los clics: la barra de tareas real no se activa y no sube sobre el overlay.
FLAGS_SOLID = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
               Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)


class Entry:
    def __init__(self, base, kind, now, dur):
        self.base, self.kind, self.dur = base, kind, dur
        self.sub = None
        self.count = 1
        self.closed = False
        self.created = self.touched = now

    @property
    def text(self):
        return self.base + ("  ×%d" % self.count if self.count > 1 else "")

    def alpha(self, now, fade):
        age = now - self.touched
        a = 1.0 if age <= self.dur else max(0.0, 1.0 - (age - self.dur) / fade)
        return a * min(1.0, (now - self.created) / 0.12)


class KeyOverlay(QWidget):
    """Burbujas de teclas acumuladas en una esquina."""

    def __init__(self, cfg):
        super().__init__(None, FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.entries = []
        self.apply_config(cfg)
        harden(self)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(33)

    # --- configuración y posición
    def apply_config(self, cfg):
        self.cfg = cfg
        b, c = cfg["burbujas"], cfg["colores"]
        self.f_main = QFont(b["fuente"])
        self.f_main.setPixelSize(b["tam_fuente"])
        self.f_main.setBold(b["negrita"])
        self.f_sub = QFont(b["fuente"])
        self.f_sub.setPixelSize(b["tam_subtitulo"])
        self.col = {k: QColor(v) for k, v in c.items()}
        fm, fs = QFontMetrics(self.f_main), QFontMetrics(self.f_sub)
        bh = fm.height() + fs.height() + 2 * b["relleno_y"]
        self.setFixedSize(b["ancho_ventana"], b["max_visibles"] * (bh + b["separacion"]))
        esq = cfg["posicion"]["esquina"]
        self.bottom, self.right = esq.startswith("inferior"), esq.endswith("derecha")
        self.reposition()

    def reposition(self):
        p = self.cfg["posicion"]
        screens = QApplication.screens()
        scr = screens[p["monitor"]] if 0 <= p["monitor"] < len(screens) else QApplication.primaryScreen()
        g = scr.availableGeometry()
        x = g.right() - self.width() - p["margen_x"] + 1 if self.right else g.left() + p["margen_x"]
        y = g.bottom() - self.height() - p["margen_y"] + 1 if self.bottom else g.top() + p["margen_y"]
        self.move(x, y)

    # --- manejo de burbujas
    def _dur(self, kind):
        return 1.4 if kind == "aviso" else self.cfg["burbujas"]["duracion_ms"] / 1000.0

    def _push(self, e):
        self.entries.append(e)
        del self.entries[:-self.cfg["burbujas"]["max_visibles"]]
        self._wake()

    def _wake(self):
        if not self.isVisible():
            self.reposition()
            self.show()
        self.raise_()
        self.update()

    def add_text(self, txt):
        now, b = time.monotonic(), self.cfg["burbujas"]
        e = self.entries[-1] if self.entries else None
        if (e and e.kind == "text" and not e.closed
                and now - e.touched <= b["agrupar_texto_ms"] / 1000.0
                and len(e.base) + len(txt) <= b["max_caracteres_texto"]):
            e.base += txt
            e.touched = now
            self._wake()
        else:
            self._push(Entry(txt, "text", now, self._dur("text")))

    def add_label(self, label, kind, sub=None):
        now = time.monotonic()
        e = self.entries[-1] if self.entries else None
        if (e and kind in ("combo", "special") and e.kind == kind and e.base == label
                and now - e.touched < 1.2):
            e.count += 1
            e.touched = now
            self._wake()
            return
        ne = Entry(label, kind, now, self._dur(kind))
        ne.sub = sub
        self._push(ne)

    def notice(self, msg, dur=None):
        self._push(Entry(msg, "aviso", time.monotonic(),
                         self._dur("aviso") if dur is None else dur))

    def close_text(self):
        if self.entries and self.entries[-1].kind == "text":
            self.entries[-1].closed = True

    def backspace(self):
        e = self.entries[-1] if self.entries else None
        if e and e.kind == "text" and not e.closed and e.base:
            e.base = e.base[:-1]
            e.touched = time.monotonic()
            if not e.base:
                self.entries.pop()
            self.update()

    def set_sub(self, name):
        if self.entries:
            self.entries[-1].sub = name
            self.entries[-1].touched = time.monotonic()
            self.update()

    def apply_match(self, name, n_chars):
        """Pone el nombre del comando a la burbuja de texto; separa las letras de la secuencia."""
        if not self.entries:
            return
        e = self.entries[-1]
        if e.kind == "text" and len(e.base) > n_chars:
            tail, e.base = e.base[-n_chars:], e.base[:-n_chars]
            e.closed = True
            e = Entry(tail, "text", time.monotonic(), self._dur("text"))
            self._push(e)
        e.sub, e.closed, e.touched = name, True, time.monotonic()
        self.update()

    def clear(self):
        self.entries.clear()
        self.hide()

    def tick(self):
        now, fade = time.monotonic(), self.cfg["burbujas"]["fade_ms"] / 1000.0
        self.entries = [e for e in self.entries if now - e.touched <= e.dur + fade]
        if not self.entries:
            if self.isVisible():
                self.hide()
            return
        self.update()

    # --- dibujo
    def paintEvent(self, _ev):
        if not self.entries:
            return
        b = self.cfg["burbujas"]
        now, fade = time.monotonic(), b["fade_ms"] / 1000.0
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        fm, fs = QFontMetrics(self.f_main), QFontMetrics(self.f_sub)
        px, py, sep, rad = b["relleno_x"], b["relleno_y"], b["separacion"], b["radio_esquinas"]
        W = self.width()
        y = self.height() if self.bottom else 0
        for e in reversed(self.entries):          # la más nueva junto a la esquina
            a = e.alpha(now, fade)
            if a <= 0:
                continue
            text = fm.elidedText(e.text, Qt.TextElideMode.ElideLeft, W - 2 * px)
            tw = fm.horizontalAdvance(text)
            sw = fs.horizontalAdvance(e.sub) if e.sub else 0
            bw = max(tw, sw) + 2 * px
            bh = fm.height() + (fs.height() if e.sub else 0) + 2 * py
            x = W - bw if self.right else 0
            top = y - bh if self.bottom else y
            p.setOpacity(a)
            p.setPen(QPen(self.col["borde"], 1))
            p.setBrush(self.col["aviso_fondo"] if e.kind == "aviso" else self.col["fondo"])
            p.drawRoundedRect(QRectF(x, top, bw, bh), rad, rad)
            p.setFont(self.f_main)
            p.setPen(self.col["texto"])
            p.drawText(QPointF(x + px, top + py + fm.ascent()), text)
            if e.sub:
                p.setFont(self.f_sub)
                p.setPen(self.col["subtitulo"])
                p.drawText(QPointF(x + px, top + py + fm.height() + fs.ascent()), e.sub)
            y = top - sep if self.bottom else top + bh + sep
        p.end()


class Ripple(QWidget):
    """Círculo que crece y se desvanece en la posición del clic."""

    def __init__(self, pos, color, cfg):
        super().__init__(None, FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.col, self.t = color, 0.0
        self.r0, self.r1, self.w, self.fill = (cfg["radio_inicial"], cfg["radio_max"],
                                               cfg["grosor"], cfg["opacidad_relleno"])
        s = int(2 * (self.r1 + self.w + 2))
        self.setFixedSize(s, s)
        self.move(pos.x() - s // 2, pos.y() - s // 2)
        self.anim = QVariantAnimation(self)
        self.anim.setDuration(cfg["duracion_ms"])
        self.anim.setStartValue(0.0)
        self.anim.setEndValue(1.0)
        self.anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.anim.valueChanged.connect(self._on_value)
        harden(self)

    def _on_value(self, v):
        self.t = float(v)
        self.update()

    def start(self):
        self.show()
        self.anim.start()

    def paintEvent(self, _ev):
        a = 1.0 - self.t
        r = self.r0 + (self.r1 - self.r0) * self.t
        line, fill = QColor(self.col), QColor(self.col)
        line.setAlphaF(self.col.alphaF() * a)
        fill.setAlphaF(self.col.alphaF() * a * self.fill)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(line, self.w))
        p.setBrush(fill)
        p.drawEllipse(QPointF(self.width() / 2.0, self.height() / 2.0), r, r)
        p.end()

class PrivacyOverlay(QWidget):
    """Rectángulo opaco fijo arriba a la derecha para ocultar el nombre de usuario."""

    def __init__(self, cfg):
        super().__init__(None, FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)  # ver nota
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        harden(self)
        self.apply_config(cfg)

    def apply_config(self, cfg):
        p = cfg["privacidad"]
        self.col = QColor(p["color"])
        self.col.setAlpha(255)
        self.setFixedSize(p["ancho"], p["alto"])
        screens = QApplication.screens()
        scr = screens[p["monitor"]] if 0 <= p["monitor"] < len(screens) else QApplication.primaryScreen()
        g = scr.geometry()   # geometry, no availableGeometry: llega al borde superior real
        self.move(g.right() - self.width() - p["margen_x"] + 1, g.top() + p["margen_y"])
        if p["activado"]:
            self.show()
            self.raise_()
        else:
            self.hide()
        self.update()

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.fillRect(self.rect(), self.col)
        p.end()


class TaskbarOverlay(QWidget):
    """Rectángulo opaco fijo que cubre parte de la barra de tareas (centro o derecha).
    Absorbe los clics para que la barra real no se active y no aparezca por encima."""

    def __init__(self, cfg, parte):
        super().__init__(None, FLAGS_SOLID)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.parte = parte
        harden(self, click_through=False)
        self.apply_config(cfg)

    def apply_config(self, cfg):
        p = cfg["barra_tareas"]
        tam = p[self.parte]
        self.col = QColor(p["color"])
        self.col.setAlpha(255)
        self.setFixedSize(tam["ancho"], tam["alto"])
        screens = QApplication.screens()
        scr = screens[p["monitor"]] if 0 <= p["monitor"] < len(screens) else QApplication.primaryScreen()
        g = scr.geometry()   # geometry, no availableGeometry: llega al borde real (barra de tareas)
        y = g.bottom() - self.height() + 1
        if self.parte == "derecha":
            x = g.right() - self.width() + 1
        else:
            x = g.left() + (g.width() - self.width()) // 2
        self.move(x, y)
        self.update()

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.fillRect(self.rect(), self.col)
        p.end()


def make_icon():
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#1E1E1E"))
    p.drawRoundedRect(4, 12, 56, 40, 8, 8)
    p.setBrush(QColor("#FF8C1A"))
    p.drawEllipse(QPointF(32, 32), 10, 10)
    p.end()
    return QIcon(pm)


# --------------------------------------------------------------------------- controlador
class Controller(QObject):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.q = queue.Queue()
        self.mods, self.down = set(), set()
        self.tokens = deque(maxlen=8)     # (token, tiempo, es_texto)
        self.caps = bool(user32.GetKeyState(VK_CAPITAL) & 1)
        self.pending_dead = None
        self.fg = ""
        self.ripples = set()
        self.load_all()
        self.enabled = self.cfg["general"]["iniciar_activado"]
        self.overlay = KeyOverlay(self.cfg)
        self.privacy = PrivacyOverlay(self.cfg)
        self.barra_centro = TaskbarOverlay(self.cfg, "centro")
        self.barra_derecha = TaskbarOverlay(self.cfg, "derecha")
        self.barra_visible = self.cfg["barra_tareas"]["activado"]
        self._aplicar_barra_tareas()
        self.hooks = Hooks(self.q, self.cfg["general"]["bloquear_atajo_activacion"])
        self.hooks = Hooks(self.q, self.cfg["general"]["bloquear_atajo_activacion"])
        self.hooks.start()
        self.hooks.ready.wait(2.0)
        self.t_drain = QTimer(self)
        self.t_drain.timeout.connect(self.drain)
        self.t_drain.start(8)
        self.t_sync = QTimer(self)
        self.t_sync.timeout.connect(self.resync_mods)
        self.t_sync.start(1000)
        self.t_barra = QTimer(self)
        self.t_barra.timeout.connect(self._reasegurar_barra)
        self.t_barra.start(1000)
        self.build_tray()
        self.overlay.notice("▪" if self.enabled else "▫")
        if self.barra_visible:
            self.overlay.notice("Usa el icono de la bandeja para ajustes", 6.0)

    # --- configuración
    def load_all(self):
        self.cfg = load_config()
        self.rules, self.rules_max = load_rules()
        self.names = dict(NAMES)
        self.names.update({k.lower(): v for k, v in self.cfg["nombres_teclas"].items()})

    def reload(self):
        self.load_all()
        self.overlay.apply_config(self.cfg)
        self.privacy.apply_config(self.cfg)
        for w in (self.barra_centro, self.barra_derecha):
            w.apply_config(self.cfg)
        self.barra_visible = self.cfg["barra_tareas"]["activado"]
        self._aplicar_barra_tareas()
        self.overlay.notice("Configuración recargada")

    def build_tray(self):
        self.tray = QSystemTrayIcon(make_icon(), self)
        self.menu = QMenu()
        self.actions = []
        for text, fn in (("Activar / desactivar  (Ctrl der + F9)", self.toggle),
                         ("Recargar configuración y atajos", self.reload),
                         ("Abrir carpeta de configuración", lambda: os.startfile(str(BASE))),
                         ("Mostrar / ocultar barra de tareas", self.toggle_barra_tareas),
                         (None, None),
                         ("Salir", self.app.quit)):
            if text is None:
                self.menu.addSeparator()
                continue
            act = QAction(text, self.menu)
            act.triggered.connect(fn)
            self.menu.addAction(act)
            self.actions.append(act)
        self.tray.setContextMenu(self.menu)
        self.tray.setToolTip("Teclado overlay")
        self.tray.show()

    def toggle(self):
        self.enabled = not self.enabled
        self.tokens.clear()
        self.pending_dead = None
        self.overlay.clear()
        self.overlay.notice("▪" if self.enabled else "▫")

    def toggle_barra_tareas(self):
        self.barra_visible = not self.barra_visible
        self._aplicar_barra_tareas()
        self.overlay.notice("Barra cubierta" if self.barra_visible else "Barra visible")

    def _aplicar_barra_tareas(self):
        for w in (self.barra_centro, self.barra_derecha):
            if self.barra_visible:
                w.show()
                w.raise_()
            else:
                w.hide()

    def _reasegurar_barra(self):
        """La barra de tareas de Windows es topmost; la recubrimos si vuelve a subir."""
        if not self.barra_visible:
            return
        for w in (self.barra_centro, self.barra_derecha):
            if w.isVisible():
                w.raise_()

    def shutdown(self):
        self.hooks.stop()
        self.hooks.join(1.0)

    # --- cola de eventos
    def drain(self):
        try:
            while True:
                ev = self.q.get_nowait()
                try:
                    if ev[0] == "k":
                        self.on_key(*ev[1:])
                    else:
                        self.on_click(ev[1])
                except Exception:
                    logging.exception("Error procesando %r", ev)
        except queue.Empty:
            pass

    def resync_mods(self):
        """Corrige modificadores 'pegados' (p. ej. tras Win+L) cuando no hay teclas pulsadas."""
        if self.down or not self.q.empty():
            return
        real = {v for v in MOD_VKS if user32.GetAsyncKeyState(v) & 0x8000}
        if VK_RMENU in real and VK_LCONTROL in real:
            real.discard(VK_LCONTROL)    # Ctrl fantasma de AltGr
        self.mods = real

    # --- ayudas
    def mod_lists(self):
        m = self.mods
        flags = (("ctrl", bool(m & {VK_LCONTROL, VK_RCONTROL})),
                 ("alt", bool(m & {VK_LMENU, VK_RMENU})),
                 ("shift", bool(m & {VK_LSHIFT, VK_RSHIFT})),
                 ("win", bool(m & {VK_LWIN, VK_RWIN})))
        canon = [n for n, on in flags if on]
        return [self.names[n] for n in canon], canon

    def key_disp(self, canon):
        return self.names.get(canon, canon.upper())

    def push_token(self, token, now, is_text):
        self.tokens.append((token, now, is_text))
        self.check_match()

    def check_match(self):
        rules = self.rules.get(self.fg)
        if not rules:
            return
        buf = list(self.tokens)
        tmo = self.cfg["burbujas"]["tiempo_secuencia_ms"] / 1000.0
        for L in range(min(len(buf), self.rules_max.get(self.fg, 1)), 0, -1):
            part = buf[-L:]
            if any(part[i + 1][1] - part[i][1] > tmo for i in range(L - 1)):
                continue
            name = rules.get(tuple(t for t, _, _ in part))
            if not name:
                continue
            if all(x[2] for x in part):                       # secuencia de letras (Revit: W, A)
                if self.cfg["general"]["mostrar_texto_escrito"]:
                    self.overlay.apply_match(name, L)
                else:
                    self.overlay.add_label(" ".join(t.upper() for t, _, _ in part), "combo", sub=name)
            else:
                self.overlay.set_sub(name)
            self.tokens.clear()
            return

    # --- mouse
    def on_click(self, btn):
        if not self.enabled:
            return
        pos = QCursor.pos()    # coordenadas lógicas de Qt: evita problemas de escala (DPI)
        r = Ripple(pos, QColor(self.cfg["colores"][CLIC_COLORS[btn]]), self.cfg["clic"])
        self.ripples.add(r)
        r.anim.finished.connect(lambda r=r: (self.ripples.discard(r), r.close(), r.deleteLater()))
        r.start()
        self.overlay.close_text()
        disp, _ = self.mod_lists()
        if disp and self.cfg["general"]["mostrar_clic_con_modificador"]:
            self.overlay.add_label(" + ".join(disp + [CLIC_NAMES[btn]]), "combo")

    # --- teclado
    def on_key(self, down, vk, sc, flags):
        if vk == VK_LCONTROL and sc == FAKE_CTRL_SCAN:     # Ctrl fantasma de AltGr
            return
        if vk in MOD_VKS:
            (self.mods.add if down else self.mods.discard)(vk)
            return
        if not down:
            self.down.discard(vk)
            return
        repeat = vk in self.down
        self.down.add(vk)
        if vk == VK_CAPITAL and not repeat:
            self.caps = not self.caps
        if vk == VK_F9 and VK_RCONTROL in self.mods:      # atajo de activación
            if not repeat:
                self.toggle()
            return
        if not self.enabled:
            return

        now = time.monotonic()
        self.fg = foreground_process()
        hkl = current_layout()
        m = self.mods
        ctrl = bool(m & {VK_LCONTROL, VK_RCONTROL})
        lalt, ralt = VK_LMENU in m, VK_RMENU in m
        win = bool(m & {VK_LWIN, VK_RWIN})
        shift = bool(m & {VK_LSHIFT, VK_RSHIFT})

        # AltGr (Alt derecho en teclados latinoamericanos/españoles): @ € etc. son texto
        if ralt and not (ctrl or lalt or win):
            n, s = translate(vk, sc, hkl, shift, self.caps, True)
            if n < 0 or (n > 0 and s.isprintable() and s != " "):
                self.handle_text(n, s, now)
                return

        special = SPECIAL.get(vk)
        if ctrl or lalt or ralt or win or (shift and special and vk != 0x20):
            if repeat:
                return
            bk = base_key(vk, hkl)
            if not bk:
                return
            disp, canon = self.mod_lists()
            token_str = "+".join(canon + [bk])
            if token_str in self.cfg["general"].get("excluir", []):
                return
            self.pending_dead = None
            self.overlay.close_text()
            self.overlay.add_label(" + ".join(disp + [self.key_disp(bk)]), "combo")
            self.push_token("+".join(canon + [bk]), now, False)
            return

        if special and vk != 0x20:
            if special in self.cfg["general"].get("excluir", []):
                return
            self.pending_dead = None
            if vk == 0x08:
                if self.tokens and self.tokens[-1][2]:
                    self.tokens.pop()
                if repeat:
                    return
                self.overlay.close_text()
                self.overlay.add_label(self.names["backspace"], "special")
                return
            if repeat:
                return
            self.overlay.close_text()
            self.overlay.add_label(self.names[special], "special")
            self.push_token(special, now, False)
            return

        n, s = translate(vk, sc, hkl, shift, self.caps, False)
        self.handle_text(n, s, now)

    def handle_text(self, n, s, now):
        if n == 0:
            return
        if n < 0:                       # tecla muerta: esperar a la siguiente tecla
            if self.pending_dead:
                # Muerta sobre muerta: la app escribe la anterior de forma literal.
                if self.cfg["general"]["mostrar_texto_escrito"]:
                    self.overlay.add_text(self.pending_dead)
            self.pending_dead = s[:1]
            return
        ch = s[:n]
        if not ch.isprintable():
            self.pending_dead = None
            return
        # Traducción diferida: si la app ya procesó esta tecla muerta, ToUnicodeEx
        # devuelve "muerta + muerta" en lugar de un valor negativo. No es texto.
        if (not self.pending_dead and n == 2 and ch[0] == ch[1]
                and ch[0] in DEAD):
            self.pending_dead = ch[0]
            return
        out = ch
        if self.pending_dead:
            d, self.pending_dead = self.pending_dead, None
            comb = DEAD.get(d)
            base = "".join(c for c in unicodedata.normalize("NFD", ch)
                           if unicodedata.category(c) != "Mn")
            comp = unicodedata.normalize("NFC", base + comb) if comb else None
            if ch == " " or ch == d:
                out = d
            elif len(ch) == 2 and ch[0] in DEAD and ch[1] in DEAD:
                # Tecla muerta sobre tecla muerta: se escribe la primera literal
                # y la segunda queda pendiente para la siguiente tecla.
                out = ch[0]
                self.pending_dead = ch[1]
            elif comp and len(comp) == 1:
                out = comp
            elif ch.startswith(d):
                out = ch
            else:
                out = d + ch
        for c in out:
            self.tokens.append((c.lower(), now, True))
        if self.cfg["general"]["mostrar_texto_escrito"]:
            self.overlay.add_text(out)
        self.check_match()


def load_custom_fonts():
    fonts_dir = BASE / "fuentes"
    if fonts_dir.exists():
        for ext in ("*.ttf", "*.otf"):
            for font_path in fonts_dir.glob(ext):
                QFontDatabase.addApplicationFont(str(font_path))


def main():
    if sys.platform != "win32":
        sys.exit("Este programa solo funciona en Windows.")
    app = QApplication(sys.argv)
    load_custom_fonts()
    app.setQuitOnLastWindowClosed(False)
    ctrl = Controller(app)
    app.aboutToQuit.connect(ctrl.shutdown)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
