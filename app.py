"""
Media Describer
---------------
Pick a site, open a media file, get that site's description.

Every .py file inside the "scripts" folder is a site plugin. A plugin needs:

    NAME = "Site Name"                           # shown in the Site list (optional)
    USES_IMAGE_HOST = True                     # optional; False if it never uploads images
    DEFAULT_TEMPLATE = "...{placeholders}..."  # optional; makes the format editable in the app
    PLACEHOLDERS = [("name", "what it is")]    # optional; lists the {placeholders} for the editor
    DEFAULT_TRACKERS = ["https://tracker/announce"]   # optional; tracker URLs the Torrent window starts with

    def generate(media_path, settings, log):   # 'settings' and 'log' are optional
        ...
        return "the finished description text"

log(message, percent=None) reports progress (percent 0-100) to the app.
settings["upload_image"](path, log) uploads a picture (ImgBB first, then the
fallback hosts) and returns its URL. settings["screenshot_ext"] / ["screenshot_args"] are the screenshot file type and the
matching ffmpeg options chosen in Settings; settings["screenshot_count"] is how many to take and
settings["pick_timestamps"](duration, count) returns that many random, in-order times. settings["template"] is the format to use (the
user's edited version or DEFAULT_TEMPLATE) and settings["render"](template, values)
fills it in. Files starting with "_" are ignored.
When packaged (see build.bat) the "scripts" folder is bundled inside the .exe, so
nothing outside the exe can add or change sites. Only the "lib" folder (ffmpeg,
ffprobe, MediaInfo) and settings.json (kept hidden) live next to the exe.
"""
import bisect
import importlib.util
import inspect
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from tkinter import ttk, filedialog, messagebox

FROZEN = bool(getattr(sys, "frozen", False))    # True when running as the packaged .exe
if FROZEN:
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))                 # next to the exe
    BUNDLE_DIR = getattr(sys, "_MEIPASS", APP_DIR)                             # bundled inside it
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = APP_DIR
SCRIPTS_DIR = os.path.join(BUNDLE_DIR, "scripts")
DEFAULT_LIB_DIR = os.path.join(APP_DIR, "lib")

SETTINGS_PATH = os.path.join(APP_DIR, "settings.json")
BASE_PATH = os.environ.get("PATH", "")

MEDIA_TYPES = [
    ("Media files", "*.mkv *.mp4 *.avi *.mov *.m2ts *.ts *.wmv *.webm *.flv *.mpg *.mpeg"),
    ("All files", "*.*"),
]

if not FROZEN:
    os.makedirs(SCRIPTS_DIR, exist_ok=True)
for _p in (APP_DIR, DEFAULT_LIB_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import imagehost
import templating
import torrent
import version

# Dropping files onto the window needs the small 'tkinterdnd2' package (plain tkinter cannot
# accept file drops). It is optional: without it everything works except drag & drop.
try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
except Exception:
    TkinterDnD, DND_FILES = None, None
from imagehost import HOSTS, PRIORITY

# Modules the site scripts use. They are imported here (unused) only so the packaged
# .exe bundles them. If a new script needs another module, add it here and rebuild.
import base64      # noqa: F401
import datetime    # noqa: F401
import math        # noqa: F401
import random      # noqa: F401
import re          # noqa: F401
import tempfile    # noqa: F401
try:
    import requests  # noqa: F401
except ImportError:
    pass

# ---- look & feel (change colours here)
FONT = ("Segoe UI", 9)
FONT_MONO = ("Consolas", 9)
FONT_MONO_BOLD = ("Consolas", 9, "bold")
C = {
    "bg": "#1c1e23", "panel": "#262930", "field": "#262930", "border": "#3a3e48",
    "hover": "#323641", "sel": "#2d3a55", "fg": "#e8e9ec", "muted": "#8d929d",
    "accent": "#4f8cff", "accent_hover": "#6b9fff", "good": "#5fd38d", "bad": "#ff6b6b",
    "tag": "#6cb6ff", "ph": "#f2b45a",          # BBCode/HTML tags, {placeholders}
}

# Screenshot file types the user can choose in Settings -> passed to the site scripts
SCREENSHOT_FORMATS = {
    "png": {"label": "PNG  (best quality, bigger files)", "ext": "png", "args": ["-pix_fmt", "rgb24"]},
    "jpg": {"label": "JPG  (smaller, faster uploads)", "ext": "jpg", "args": ["-q:v", "2"]},
}
DEFAULT_SCREENSHOT_FORMAT = "png"
MAX_SCREENSHOTS = 10
DEFAULT_SCREENSHOT_COUNT = 3


def clamp_count(value):
    """A usable screenshot count (1..MAX_SCREENSHOTS) from whatever is in the settings."""
    try:
        return max(1, min(MAX_SCREENSHOTS, int(value)))
    except (TypeError, ValueError):
        return DEFAULT_SCREENSHOT_COUNT


def pick_timestamps(duration, count, start=0.10, end=0.80):
    """`count` random moments of the video, always in increasing order (never shuffled).

    The part of the video between `start` and `end` (fractions of its length, which skips the
    intro and the credits) is split into `count` equal slots, and one random time is chosen
    inside each slot, away from its edges. So they are spread out, random, and in order."""
    count = clamp_count(count)
    lo, hi = duration * start, duration * end
    slot = (hi - lo) / count
    return [lo + (i + random.uniform(0.1, 0.9)) * slot for i in range(count)]

# ---- format presets: every site can keep up to MAX_PRESETS formats and switch between them
MAX_PRESETS = 3
PRESET_NAME_MAX = 16


def default_preset_name(index):
    return "Default" if index == 0 else f"Preset {index + 1}"


def normalize_presets(entry):
    """A clean {"active": int, "slots": [MAX_PRESETS x (None | {"name", "text"})]} from whatever
    was stored. Slot 0 is always called 'Default' (None there means the site's built-in format)."""
    slots = [None] * MAX_PRESETS
    active = 0
    if isinstance(entry, dict):
        raw = entry.get("slots")
        if isinstance(raw, list):
            for i, item in enumerate(raw[:MAX_PRESETS]):
                if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                    name = default_preset_name(0) if i == 0 else (
                        str(item.get("name") or "").strip()[:PRESET_NAME_MAX] or default_preset_name(i))
                    slots[i] = {"name": name, "text": item["text"]}
        try:
            active = int(entry.get("active", 0))
        except (TypeError, ValueError):
            active = 0
    if not 0 <= active < MAX_PRESETS or (active > 0 and slots[active] is None):
        active = 0
    return {"active": active, "slots": slots}


def preset_choices(info):
    """[(index, name)] of the presets that exist; the Default one always does."""
    return [(0, default_preset_name(0))] + [
        (i, slot["name"]) for i, slot in enumerate(info["slots"]) if i > 0 and slot]


DEFAULT_SETTINGS = {
    "host_keys": {h: HOSTS[h]["default_key"] for h in PRIORITY},
    "lib_dir": "",
    "screenshot_format": DEFAULT_SCREENSHOT_FORMAT,
    "screenshot_count": DEFAULT_SCREENSHOT_COUNT,
    "presets": {},              # site script name -> its saved format presets
    "torrent": {"sites": {}, "last_dir": ""},   # per-site torrent options + last output folder
    "window": {},               # last window size / position, restored on start
    "ffmpeg_path": "",
    "ffprobe_path": "",
    "mediainfo_path": "",
    "last_site": "",
    "last_dir": "",
    "auto_generate": True,
    "auto_copy": True,
    "auto_torrent": False,
}

TOOLS = [("ffmpeg", "ffmpeg"), ("ffprobe", "ffprobe"), ("MediaInfo", "mediainfo")]


# ----------------------------------------------------------------- settings
def load_settings():
    data = dict(DEFAULT_SETTINGS)
    data["host_keys"] = dict(DEFAULT_SETTINGS["host_keys"])
    if os.path.isfile(SETTINGS_PATH):
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            old_imgbb = loaded.pop("imgbb_api_key", "")      # older versions
            keys = loaded.pop("host_keys", None)
            if isinstance(keys, dict):
                data["host_keys"].update({k: str(v) for k, v in keys.items() if k in HOSTS})
            if old_imgbb and not data["host_keys"].get("imgbb"):
                data["host_keys"]["imgbb"] = old_imgbb
            data.update(loaded)
        except Exception:
            try:
                os.replace(SETTINGS_PATH, SETTINGS_PATH + ".bak")
            except OSError:
                pass
    old = data.pop("templates", None)                    # older versions: one edited format per site
    presets = data.get("presets")
    presets = dict(presets) if isinstance(presets, dict) else {}
    if isinstance(old, dict):
        for key, text in old.items():
            if isinstance(text, str) and text.strip() and key not in presets:
                presets[key] = {"active": 0, "slots": [{"name": "Default", "text": text}, None, None]}
    data["presets"] = {k: normalize_presets(v) for k, v in presets.items() if isinstance(k, str)}
    tor = data.get("torrent")
    tor = tor if isinstance(tor, dict) else {}
    sites = tor.get("sites")
    data["torrent"] = {
        "sites": ({k: v for k, v in sites.items() if isinstance(k, str) and isinstance(v, dict)}
                  if isinstance(sites, dict) else {}),
        "last_dir": str(tor.get("last_dir") or ""),
    }
    if not isinstance(data.get("window"), dict):
        data["window"] = {}
    if data.get("screenshot_format") not in SCREENSHOT_FORMATS:
        data["screenshot_format"] = DEFAULT_SCREENSHOT_FORMAT
    data["screenshot_count"] = clamp_count(data.get("screenshot_count", DEFAULT_SCREENSHOT_COUNT))
    return data


def _set_hidden(path, hidden):
    """Windows only: set or clear the 'hidden' attribute of a file. Never raises."""
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        attrs = kernel32.GetFileAttributesW(path)
        if attrs in (-1, 0xFFFFFFFF):          # file does not exist
            return
        attrs = (attrs | 0x2) if hidden else (attrs & ~0x2)
        kernel32.SetFileAttributesW(path, attrs)
    except Exception:
        pass


def save_settings(data):
    try:
        _set_hidden(SETTINGS_PATH, False)      # Windows will not overwrite a hidden file directly
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except OSError:
        pass
    finally:
        _set_hidden(SETTINGS_PATH, True)


def tool_filename(base):
    return base + ".exe" if os.name == "nt" else base


def effective_lib_dir(settings):
    """The user's tools folder if it exists, otherwise the lib folder next to app.py."""
    p = (settings.get("lib_dir") or "").strip().strip('"')
    return p if p and os.path.isdir(p) else DEFAULT_LIB_DIR


def find_tool(configured, base, lib_dir):
    """A path set in the settings file -> tools folder -> system PATH."""
    candidates = []
    if configured:
        candidates.append(configured)
    candidates.append(os.path.join(lib_dir, tool_filename(base)))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return shutil.which(base) or ""


def resolve_tools(settings):
    """Where ffmpeg / ffprobe / mediainfo were found ('' if not found)."""
    lib = effective_lib_dir(settings)
    cfg = {"ffmpeg": settings.get("ffmpeg_path"), "ffprobe": settings.get("ffprobe_path"),
           "mediainfo": settings.get("mediainfo_path")}
    return {base: find_tool(cfg[base], base, lib) for _, base in TOOLS}


def tool_status(lib_dir):
    ok_mark, bad_mark = "\u2713", "\u2717"
    parts, all_ok = [], True
    for label, base in TOOLS:
        found = os.path.isfile(os.path.join(lib_dir, tool_filename(base)))
        all_ok = all_ok and found
        parts.append(f"{label} {ok_mark if found else bad_mark}")
    return "    ".join(parts), all_ok


# ------------------------------------------------------------------ plugins
class Plugin:
    def __init__(self, path, module):
        self.path = path
        self.module = module
        stem = os.path.splitext(os.path.basename(path))[0]
        self.name = str(getattr(module, "NAME", "") or stem)
        self.generate = module.generate
        self.uses_image_host = bool(getattr(module, "USES_IMAGE_HOST", True))
        self.key = stem                                     # how the user's edited format is stored
        tpl = getattr(module, "DEFAULT_TEMPLATE", None)
        self.default_template = tpl if isinstance(tpl, str) else None
        self.placeholders = [tuple(p) for p in getattr(module, "PLACEHOLDERS", [])]
        self.default_trackers = [str(u) for u in getattr(module, "DEFAULT_TRACKERS", [])]
        self.default_source = str(getattr(module, "DEFAULT_SOURCE", ""))


def load_plugins():
    plugins, errors = [], []
    if not os.path.isdir(SCRIPTS_DIR):
        return plugins, errors
    for fname in sorted(os.listdir(SCRIPTS_DIR), key=str.lower):
        if not fname.lower().endswith(".py") or fname.startswith("_"):
            continue
        path = os.path.join(SCRIPTS_DIR, fname)
        stem = fname[:-3]
        try:
            spec = importlib.util.spec_from_file_location(f"mdscript_{stem}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if not callable(getattr(module, "generate", None)):
                raise AttributeError("no generate() function found")
            plugin = Plugin(path, module)
            if any(p.name == plugin.name for p in plugins):
                plugin.name = f"{plugin.name} ({stem})"
            plugins.append(plugin)
        except Exception as exc:
            errors.append(f"{fname}: {exc}")
    return plugins, errors


def call_generate(fn, media_path, settings, log):
    """Call generate() with as many of (media_path, settings, log) as it accepts."""
    params = list(inspect.signature(fn).parameters.values())
    if any(p.kind == p.VAR_POSITIONAL for p in params):
        n = 3
    else:
        n = sum(1 for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD))
    n = max(1, min(n, 3))
    result = fn(*[media_path, settings, log][:n])
    return "" if result is None else str(result)


# ---------------------------------------------------------------- clipboard
def copy_to_clipboard(widget, text):
    if os.name == "nt":
        try:
            data = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16")
            subprocess.run(
                ["clip"], input=data, check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return
        except Exception:
            pass
    widget.clipboard_clear()
    widget.clipboard_append(text)
    widget.update()


# ------------------------------------------------------------ window icon
def apply_default_icon(win):
    """Windows only: give a window the standard 'application' icon that Windows itself uses
    (the plain window with a blue title bar) instead of Tk's feather. Never raises."""
    if os.name != "nt":
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.LoadIconW.restype = ctypes.c_void_p
        user32.LoadIconW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.SendMessageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
        icon = user32.LoadIconW(None, ctypes.c_void_p(32512))          # IDI_APPLICATION
        win.update_idletasks()
        hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
        for size in (0, 1):                      # 0 = title bar icon, 1 = taskbar / Alt-Tab icon
            user32.SendMessageW(hwnd, 0x0080, size, icon)              # WM_SETICON
    except Exception:
        pass


# ---------------------------------------------------------- tag colouring
_MARKUP_RE = re.compile(r"\[/?[A-Za-z*][^\]\n]*\]|</?[A-Za-z][^>\n]*>")     # [bbcode] and <html> tags
_PLACEHOLDER_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")                    # {placeholders}


def _text_index(text, line_starts, offset):
    line = bisect.bisect_right(line_starts, offset) - 1
    col = len(text[line_starts[line]:offset].encode("utf-16-le")) // 2    # Tk counts UTF-16 units
    return f"{line + 1}.{col}"


def highlight(widget, placeholders=False):
    """Colour the BBCode / HTML tags (and optionally {placeholders}) in a Text widget."""
    text = widget.get("1.0", "end-1c")
    for tag in ("markup", "ph"):
        widget.tag_remove(tag, "1.0", "end")
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    for m in _MARKUP_RE.finditer(text):
        widget.tag_add("markup", _text_index(text, starts, m.start()), _text_index(text, starts, m.end()))
    if placeholders:
        for m in _PLACEHOLDER_RE.finditer(text):
            widget.tag_add("ph", _text_index(text, starts, m.start()), _text_index(text, starts, m.end()))


def enable_highlight(widget, placeholders=False):
    """Keep the colours up to date while the text changes. Returns a function that re-colours now."""
    widget.tag_configure("markup", foreground=C["tag"])
    if placeholders:
        widget.tag_configure("ph", foreground=C["ph"], font=FONT_MONO_BOLD)
    widget.tag_raise("sel")                      # selected text stays readable
    job = {"id": None}

    def run():
        job["id"] = None
        highlight(widget, placeholders)

    def on_modified(_event=None):
        if widget.edit_modified():
            widget.edit_modified(False)
            if job["id"]:
                widget.after_cancel(job["id"])
            job["id"] = widget.after(40, run)

    widget.bind("<<Modified>>", on_modified)
    return run


# ----------------------------------------------------------- animated dropdown
class Dropdown(tk.Frame):
    """Flat dropdown whose list slides open and fades in (and out again on close).

    NOTE: never name an attribute _w, _name, _tclCommands, master, tk or children -
    tkinter uses those internally.
    """
    MAX_VISIBLE = 8
    OPEN_MS = 160
    CLOSE_MS = 110

    def __init__(self, master, variable, values=(), command=None, placeholder=""):
        super().__init__(master, bg=C["field"], highlightthickness=1,
                         highlightbackground=C["border"], highlightcolor=C["accent"],
                         cursor="hand2")
        self.var = variable
        self.values = list(values)
        self.command = command
        self.enabled = True
        self._popup = None
        self._body = None
        self._job = None
        self._closing = False
        self._prog = 0.0
        self._scroll = 0

        self.placeholder = placeholder
        self._shown = tk.StringVar(master=self)
        self.label = tk.Label(self, textvariable=self._shown, anchor="w", bg=C["field"],
                              fg=C["fg"], font=FONT, padx=8, pady=3)
        self.arrow = tk.Label(self, text="\u25be", bg=C["field"], fg=C["muted"],
                              font=FONT, padx=7)
        self.label.pack(side="left", fill="x", expand=True)
        self.arrow.pack(side="right")
        variable.trace_add("write", lambda *_: self._refresh())
        self._refresh()
        for w in (self, self.label, self.arrow):
            w.bind("<Button-1>", self._toggle)
            w.bind("<Enter>", lambda e: self._hover(True))
            w.bind("<Leave>", lambda e: self._hover(False))

        top = self.winfo_toplevel()
        top.bind("<Button-1>", self._outside_click, "+")
        top.bind("<Escape>", lambda e: self.close(), "+")
        top.bind("<Configure>", self._on_configure, "+")
        top.bind("<FocusOut>", self._on_focus_out, "+")

    # ---- public
    def set_values(self, values):
        self.values = list(values)

    def set_enabled(self, flag):
        self.enabled = bool(flag)
        self._refresh()
        self.configure(cursor="hand2" if flag else "arrow")
        if not flag:
            self.close(immediate=True)

    def open(self):
        if self._popup or not self.enabled or not self.values:
            return
        try:
            self._open_animated()
        except Exception:
            self._destroy_popup()
            self._fallback_menu()

    def close(self, immediate=False):
        if not self._popup:
            return
        self._arrow("\u25be")
        if immediate:
            self._destroy_popup()
        elif not self._closing:
            self._closing = True
            self._animate(self._prog, 0.0, self.CLOSE_MS, done=self._destroy_popup)

    # ---- look
    def _refresh(self):
        value = self.var.get()
        self._shown.set(value if value else self.placeholder)
        self.label.configure(fg=C["fg"] if (value and self.enabled) else C["muted"])

    def _paint(self, bg):
        self.configure(bg=bg)
        self.label.configure(bg=bg)
        self.arrow.configure(bg=bg)

    def _hover(self, on):
        if self.enabled:
            self._paint(C["hover"] if on else C["field"])

    def _arrow(self, ch):
        self.arrow.configure(text=ch)

    # ---- events
    def _toggle(self, _event=None):
        if not self.enabled:
            return
        if self._popup and self._closing:
            self._destroy_popup()
            self.open()
        elif self._popup:
            self.close()
        else:
            self.open()

    def _outside_click(self, event):
        if self._popup and not self._closing and event.widget not in (self, self.label, self.arrow):
            self.close()

    def _on_configure(self, event):
        if self._popup and event.widget is self.winfo_toplevel():
            self.close(immediate=True)

    def _on_focus_out(self, event):
        # Clicking the list itself moves focus to the list window, which also fires
        # FocusOut on the main window. Only close if the whole app lost focus.
        if self._popup and event.widget is self.winfo_toplevel():
            self.after(150, self._close_if_app_unfocused)

    def _close_if_app_unfocused(self):
        if self._popup and self.focus_displayof() is None:
            self.close(immediate=True)

    def _choose(self, value):
        self.var.set(value)
        self.close()
        if self.command:
            self.command()

    def _wheel(self, event):
        if self._content_h <= self._view_h:
            return
        step = self._item_h * (1 if event.delta > 0 else -1)
        self._scroll = max(0, min(self._scroll - step, self._content_h - self._view_h))
        self._apply(self._full_h * self._prog)

    # ---- popup
    def _open_animated(self):
        self.update_idletasks()
        ls = tkfont.Font(font=FONT).metrics("linespace")
        self._item_h = ls + max(8, ls // 2)
        n = len(self.values)
        view_n = min(n, self.MAX_VISIBLE)
        self._view_h = view_n * self._item_h
        self._content_h = n * self._item_h
        self._full_h = self._view_h + 2
        self._pw = max(self.winfo_width(), 40)
        self._px = self.winfo_rootx()
        below = self.winfo_rooty() + self.winfo_height()
        above = self.winfo_rooty()
        room_below = self.winfo_screenheight() - below - 40
        self._up = self._full_h > room_below and above > room_below
        self._anchor_y = above if self._up else below

        top = tk.Toplevel(self)
        top.withdraw()
        top.overrideredirect(True)
        top.configure(bg=C["border"])
        try:
            top.attributes("-topmost", True)
            top.attributes("-alpha", 0.0)
        except tk.TclError:
            pass

        body = tk.Frame(top, bg=C["panel"])
        current = self.var.get()
        for i, v in enumerate(self.values):
            lab = tk.Label(body, text=v, anchor="w", font=FONT, padx=8, fg=C["fg"],
                           bg=C["sel"] if v == current else C["panel"])
            lab.place(x=0, y=i * self._item_h, relwidth=1.0, height=self._item_h)
            lab.bind("<Enter>", lambda e, l=lab: l.configure(bg=C["hover"]))
            lab.bind("<Leave>", lambda e, l=lab, v=v: l.configure(
                bg=C["sel"] if v == self.var.get() else C["panel"]))
            lab.bind("<Button-1>", lambda e, v=v: self._choose(v))
            lab.bind("<MouseWheel>", self._wheel)
        top.bind("<MouseWheel>", self._wheel)
        body.bind("<MouseWheel>", self._wheel)

        idx = self.values.index(current) if current in self.values else 0
        self._scroll = 0
        if idx >= self.MAX_VISIBLE:
            self._scroll = min((idx - self.MAX_VISIBLE + 1) * self._item_h,
                               self._content_h - self._view_h)

        self._popup, self._body = top, body
        self._closing = False
        self._prog = 0.0
        self._apply(1)
        top.update_idletasks()
        top.deiconify()
        self._arrow("\u25b4")
        self._animate(0.0, 1.0, self.OPEN_MS)

    def _apply(self, h):
        if not self._popup:
            return
        h = max(1, int(h))
        y = self._anchor_y - h if self._up else self._anchor_y
        self._popup.geometry(f"{self._pw}x{h}+{self._px}+{y}")
        by = (h - 1 - self._view_h - self._scroll) if self._up else (1 - self._scroll)
        self._body.place(x=1, y=by, width=self._pw - 2, height=self._content_h)

    def _animate(self, p0, p1, ms, done=None):
        if self._job:
            self.after_cancel(self._job)
            self._job = None
        t0 = time.perf_counter()

        def step():
            if not self._popup:
                return
            p = min(1.0, (time.perf_counter() - t0) * 1000.0 / ms)
            k = p0 + (p1 - p0) * (1 - (1 - p) ** 3)          # ease-out
            self._prog = k
            self._apply(self._full_h * k)
            try:
                self._popup.attributes("-alpha", max(0.0, min(1.0, k)))
            except tk.TclError:
                pass
            if p < 1.0:
                self._job = self.after(12, step)
            else:
                self._job = None
                if done:
                    done()
        step()

    def _destroy_popup(self):
        if self._job:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        if self._popup:
            try:
                self._popup.destroy()
            except tk.TclError:
                pass
        self._popup = None
        self._body = None
        self._closing = False
        self._arrow("\u25be")

    def _fallback_menu(self):
        """Plain (un-animated) menu, only used if the animated list fails."""
        m = tk.Menu(self, tearoff=0)
        for v in self.values:
            m.add_command(label=v, command=lambda v=v: self._choose(v))
        try:
            m.tk_popup(self.winfo_rootx(), self.winfo_rooty() + self.winfo_height())
        finally:
            m.grab_release()


# ------------------------------------------------------------ settings dialog
class SettingsDialog(tk.Toplevel):
    """Image host keys and the tools (lib) folder."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.withdraw()
        self.title("Settings")
        self.configure(bg=C["bg"])
        self.transient(app)

        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.dlg_w = min(int(540 * app.sc), int(sw * 0.94))
        self.key_vars = {h: tk.StringVar(value=app.settings["host_keys"].get(h, "")) for h in PRIORITY}
        self.show_var = tk.BooleanVar(value=False)
        fmt = app.settings.get("screenshot_format")
        self.format_var = tk.StringVar(value=fmt if fmt in SCREENSHOT_FORMATS else DEFAULT_SCREENSHOT_FORMAT)
        self.count_var = tk.StringVar(value=str(clamp_count(app.settings.get("screenshot_count"))))
        self.lib_var = tk.StringVar(value=app.settings.get("lib_dir") or DEFAULT_LIB_DIR)
        self.key_entries = []
        self._build()
        self.lib_var.trace_add("write", lambda *_: self._update_tools())
        self._update_tools()

        self.update_idletasks()
        w = self.dlg_w
        h = min(self.winfo_reqheight(), int(sh * 0.92))
        x = app.winfo_rootx() + (app.winfo_width() - w) // 2
        y = app.winfo_rooty() + int(30 * app.sc)
        x = max(0, min(x, sw - w))
        y = max(0, min(y, sh - h - 40))
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.resizable(False, False)

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda e: self.destroy())
        self.deiconify()
        apply_default_icon(self)
        try:
            self.grab_set()
        except tk.TclError:
            pass
        self.focus_set()

    def _build(self):
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)

        hdr = ttk.Frame(body)
        hdr.pack(fill="x")
        ttk.Label(hdr, text="Image hosts", style="Head.TLabel").pack(side="left")
        ttk.Checkbutton(hdr, text="Show keys", variable=self.show_var,
                        command=self._toggle_show).pack(side="right")
        ttk.Label(body, style="Muted.TLabel", justify="left",
                  wraplength=self.dlg_w - 40,
                  text=f"Screenshots go to {HOSTS[PRIORITY[0]]['label']} first. If it fails, the next "
                       "host that has a key is tried. Clear a key to skip that host.").pack(anchor="w", pady=(2, 8))

        for rank, h in enumerate(PRIORITY):
            info = HOSTS[h]
            role = info.get("role", "")
            ttk.Label(body, text=f"{info['label']} {info['key_label']}" + (f"  ({role})" if role else ""),
                      style="Muted.TLabel").pack(anchor="w")
            row = ttk.Frame(body)
            row.pack(fill="x", pady=(2, 8))
            e = ttk.Entry(row, textvariable=self.key_vars[h], show="\u2022")
            e.pack(side="left", fill="x", expand=True)
            self.key_entries.append(e)
            ttk.Button(row, text="Get key", width=9,
                       command=lambda u=info["url"]: webbrowser.open(u)).pack(side="left", padx=(6, 0))

        shots = ttk.Frame(body)
        shots.pack(fill="x", pady=(6, 2))
        ttk.Label(shots, text="Screenshots", style="Head.TLabel").pack(side="left")
        digits_only = (self.register(lambda v: v == "" or (v.isdigit() and len(v) <= 2)), "%P")
        ttk.Entry(shots, width=4, justify="center", textvariable=self.count_var,
                  validate="key", validatecommand=digits_only).pack(side="right")
        ttk.Label(shots, text=f"How many (1-{MAX_SCREENSHOTS})", style="Muted.TLabel").pack(
            side="right", padx=(0, 8))
        fmts = ttk.Frame(body)
        fmts.pack(fill="x")
        for key, info in SCREENSHOT_FORMATS.items():
            ttk.Radiobutton(fmts, text=info["label"], value=key,
                            variable=self.format_var).pack(side="left", padx=(0, 16))
        ttk.Label(body, style="Muted.TLabel",
                  text="Taken in order, at random moments spread across the video.").pack(anchor="w", pady=(2, 0))

        ttk.Label(body, text="Tools folder (ffmpeg, ffprobe, MediaInfo)",
                  style="Head.TLabel").pack(anchor="w", pady=(12, 4))
        row = ttk.Frame(body)
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.lib_var).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Browse", width=9, command=self._browse_lib).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Open", width=7, command=self._open_lib).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Default", width=9,
                   command=lambda: self.lib_var.set(DEFAULT_LIB_DIR)).pack(side="left", padx=(6, 0))
        self.tools_lbl = ttk.Label(body, text="", style="Muted.TLabel")
        self.tools_lbl.pack(anchor="w", pady=(4, 0))

        btns = ttk.Frame(body)
        btns.pack(fill="x", pady=(14, 0))
        ttk.Label(btns, text=f"{version.APP_NAME}  v{version.APP_VERSION}",
                  style="Muted.TLabel").pack(side="left")
        ttk.Button(btns, text="Save", width=9, style="Accent.TButton", command=self._save).pack(side="right")
        ttk.Button(btns, text="Cancel", width=9, command=self.destroy).pack(side="right", padx=(0, 6))

    def _toggle_show(self):
        for e in self.key_entries:
            e.configure(show="" if self.show_var.get() else "\u2022")

    def _clean_lib(self):
        return self.lib_var.get().strip().strip('"')

    def _browse_lib(self):
        cur = self._clean_lib()
        opts = {"parent": self, "title": "Select the folder with ffmpeg, ffprobe and MediaInfo",
                "mustexist": True}
        if os.path.isdir(cur):
            opts["initialdir"] = cur
        path = filedialog.askdirectory(**opts)
        if path:
            self.lib_var.set(os.path.normpath(path))

    def _open_lib(self):
        lib = self._clean_lib() or DEFAULT_LIB_DIR
        same_as_default = os.path.normcase(os.path.normpath(lib)) == \
            os.path.normcase(os.path.normpath(DEFAULT_LIB_DIR))
        if not os.path.isdir(lib) and same_as_default:
            try:
                os.makedirs(lib, exist_ok=True)
            except OSError:
                pass
        if not os.path.isdir(lib):
            messagebox.showinfo("Folder not found", f"This folder does not exist:\n{lib}")
            return
        try:
            if os.name == "nt":
                os.startfile(lib)
            else:
                subprocess.Popen(["xdg-open", lib])
        except Exception as exc:
            messagebox.showerror("Error", str(exc))

    def _update_tools(self):
        lib = self._clean_lib()
        if not os.path.isdir(lib):
            self.tools_lbl.configure(text="Folder not found - the default lib folder will be used",
                                     style="Bad.TLabel")
            return
        text, ok = tool_status(lib)
        self.tools_lbl.configure(text=text, style="Good.TLabel" if ok else "Bad.TLabel")

    def _save(self):
        s = self.app.settings
        for h in PRIORITY:
            s["host_keys"][h] = self.key_vars[h].get().strip()
        fmt = self.format_var.get()
        s["screenshot_format"] = fmt if fmt in SCREENSHOT_FORMATS else DEFAULT_SCREENSHOT_FORMAT
        s["screenshot_count"] = clamp_count(self.count_var.get())
        lib = self._clean_lib()
        same_as_default = bool(lib) and os.path.normcase(os.path.normpath(lib)) == \
            os.path.normcase(os.path.normpath(DEFAULT_LIB_DIR))
        s["lib_dir"] = "" if (not lib or same_as_default) else lib
        save_settings(s)
        self.app.set_status("Settings saved")
        self.destroy()


# ------------------------------------------------------------- format editor
class FormatDialog(tk.Toplevel):
    """Edit a site's description formats: up to MAX_PRESETS presets (Default, V2, V3 ...) that
    can be switched instantly from the main window."""

    def __init__(self, app, plugin):
        super().__init__(app)
        self.app = app
        self.plugin = plugin
        self.withdraw()
        self.title(f"Edit format - {plugin.name}")
        self.configure(bg=C["bg"])
        self.transient(app)

        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(int(680 * app.sc), int(sw * 0.94))
        h = min(int(560 * app.sc), int(sh * 0.90))
        x = max(0, min(app.winfo_rootx() + (app.winfo_width() - w) // 2, sw - w))
        y = max(0, min(app.winfo_rooty() + int(20 * app.sc), sh - h - 40))
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(min(int(480 * app.sc), w), min(int(360 * app.sc), h))
        self.dlg_w = w

        info = normalize_presets(app.settings.get("presets", {}).get(plugin.key))
        self.slots = []                      # working copy: nothing is saved until Save
        for i, slot in enumerate(info["slots"]):
            if i == 0:
                self.slots.append({"name": default_preset_name(0),
                                   "text": slot["text"] if slot else plugin.default_template})
            else:
                self.slots.append(dict(slot) if slot else None)
        self.current = info["active"]
        self._loading = False

        self._build()
        self._show_slot(self.current)
        self.initial = self._snapshot()

        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda e: self._cancel())
        self.deiconify()
        apply_default_icon(self)
        try:
            self.grab_set()
        except tk.TclError:
            pass
        self.text.focus_set()

    def _build(self):
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)

        tabs = ttk.Frame(body)
        tabs.pack(fill="x")
        ttk.Label(tabs, text="Format", style="Muted.TLabel").pack(side="left", padx=(0, 8))
        self.tab_btns = []
        for i in range(MAX_PRESETS):
            btn = ttk.Button(tabs, width=15, command=lambda i=i: self._select(i))
            btn.pack(side="left", padx=(0, 6))
            self.tab_btns.append(btn)

        name_row = ttk.Frame(body)
        name_row.pack(fill="x", pady=(8, 0))
        ttk.Label(name_row, text="Name", style="Muted.TLabel").pack(side="left", padx=(0, 8))
        self.name_var = tk.StringVar()
        self.name_entry = ttk.Entry(name_row, textvariable=self.name_var, width=PRESET_NAME_MAX + 4)
        self.name_entry.pack(side="left")
        self.name_var.trace_add("write", lambda *_: self._on_name_change())

        ttk.Label(body, style="Muted.TLabel", justify="left", wraplength=self.dlg_w - 40,
                  text="Each tab is a separate format for this site. The one you save last becomes the "
                       "active one, and you can switch between them from the main window. Keep the "
                       "{words in braces} as they are - they are replaced with real values when the "
                       "description is generated."
                  ).pack(anchor="w", pady=(8, 6))

        bottom = ttk.Frame(body)
        bottom.pack(side="bottom", fill="x", pady=(10, 0))
        ttk.Button(bottom, text="Reset to default", command=self._reset).pack(side="left")
        self.delete_btn = ttk.Button(bottom, text="Delete preset", command=self._delete)
        self.delete_btn.pack(side="left", padx=(6, 0))
        ttk.Button(bottom, text="Save", width=9, style="Accent.TButton", command=self._save).pack(side="right")
        ttk.Button(bottom, text="Cancel", width=9, command=self._cancel).pack(side="right", padx=(0, 6))

        box = ttk.Frame(body)
        box.pack(fill="both", expand=True)
        sb = ttk.Scrollbar(box, orient="vertical")
        sb.pack(side="right", fill="y")
        self.text = tk.Text(
            box, wrap="word", font=FONT_MONO, undo=True, bg=C["field"], fg=C["fg"],
            insertbackground=C["fg"], selectbackground=C["accent"], selectforeground="#ffffff",
            relief="flat", highlightthickness=1, highlightbackground=C["border"],
            highlightcolor=C["accent"], padx=8, pady=6, height=4, yscrollcommand=sb.set)
        self.text.pack(side="left", fill="both", expand=True)
        sb.configure(command=self.text.yview)
        self._highlight = enable_highlight(self.text, placeholders=True)

    # ---- working copy
    def _get(self):
        return self.text.get("1.0", "end-1c")

    def _store_current(self):
        slot = self.slots[self.current]
        if slot is not None and not self._loading:
            slot["text"] = self._get()
            if self.current > 0:
                slot["name"] = self.name_var.get().strip()[:PRESET_NAME_MAX]

    def _snapshot(self):
        self._store_current()
        return json.dumps(self.slots, sort_keys=True)

    def _refresh_tabs(self):
        for i, btn in enumerate(self.tab_btns):
            slot = self.slots[i]
            label = (slot["name"] or default_preset_name(i)) if slot else "+ New preset"
            btn.configure(text=label, style="Accent.TButton" if i == self.current else "TButton")

    def _show_slot(self, index):
        self._loading = True
        self.current = index
        slot = self.slots[index]
        self.name_var.set(slot["name"])
        self.name_entry.state(["disabled"] if index == 0 else ["!disabled"])
        self.delete_btn.state(["disabled"] if index == 0 else ["!disabled"])
        self.text.delete("1.0", "end")
        self.text.insert("1.0", slot["text"])
        self.text.edit_reset()
        self._highlight()
        self._loading = False
        self._refresh_tabs()

    def _on_name_change(self):
        if self._loading or self.current == 0:
            return
        slot = self.slots[self.current]
        if slot is not None:
            slot["name"] = self.name_var.get().strip()[:PRESET_NAME_MAX]
            self._refresh_tabs()

    def _free_name(self, index):
        """V2 / V3 ... unless another preset already uses that name."""
        taken = {s["name"].lower() for s in self.slots if s}
        base = default_preset_name(index)
        name, n = base, 2
        while name.lower() in taken:
            name, n = f"{base} ({n})", n + 1
        return name

    # ---- buttons
    def _select(self, index):
        if index == self.current:
            return
        self._store_current()
        if self.slots[index] is None:                      # a new preset starts as the built-in format
            self.slots[index] = {"name": self._free_name(index), "text": self.plugin.default_template}
        self._show_slot(index)

    def _delete(self):
        if self.current == 0 or self.slots[self.current] is None:
            return
        if messagebox.askyesno("Delete preset",
                               f'Delete the "{self.slots[self.current]["name"]}" format?\n'
                               "(Nothing is deleted for good until you press Save.)", parent=self):
            self.slots[self.current] = None
            self._show_slot(0)

    def _reset(self):
        if messagebox.askyesno("Reset format",
                               "Replace this tab's text with the built-in format?\n"
                               "(Nothing is saved until you press Save.)", parent=self):
            self.text.delete("1.0", "end")
            self.text.insert("1.0", self.plugin.default_template)
            self._highlight()

    def _cancel(self):
        if self._snapshot() != self.initial and not messagebox.askyesno(
                "Discard changes?", "Close without saving your changes?", parent=self):
            return
        self.destroy()

    def _save(self):
        self._store_current()
        seen = []
        for i, slot in enumerate(self.slots):
            if slot is None:
                continue
            if not slot["text"].strip():
                self._show_slot(i)
                messagebox.showinfo("Empty format",
                                    f'The "{slot["name"] or default_preset_name(i)}" format is empty. '
                                    "Use Reset to default, or delete that preset.", parent=self)
                return
            if i > 0 and not slot["name"].strip():
                self._show_slot(i)
                messagebox.showinfo("Name needed", "Give this preset a name.", parent=self)
                return
            seen.append(slot["name"].strip().lower())
        if len(set(seen)) != len(seen):
            messagebox.showinfo("Same name", "Each preset needs a different name.", parent=self)
            return

        known = [n for n, _ in self.plugin.placeholders]
        problems = []
        for slot in self.slots:
            unknown = templating.unknown_tokens(slot["text"], known) if slot else []
            if unknown:
                problems.append(f'{slot["name"]}: ' + ", ".join("{" + u + "}" for u in unknown))
        if problems and not messagebox.askyesno(
                "Unknown placeholders",
                "These are not recognised and will be copied as written:\n    "
                + "\n    ".join(problems) + "\n\nSave anyway?", parent=self):
            return

        stored = []
        for i, slot in enumerate(self.slots):
            if slot is None or (i == 0 and slot["text"] == self.plugin.default_template):
                stored.append(None)                         # nothing to remember: it is the built-in one
            else:
                stored.append({"name": slot["name"].strip() if i else default_preset_name(0),
                               "text": slot["text"]})
        info = normalize_presets({"active": self.current, "slots": stored})
        self.app.settings.setdefault("presets", {})[self.plugin.key] = info
        save_settings(self.app.settings)
        name = self.slots[self.current]["name"] or default_preset_name(self.current)
        self.app.set_status(f'{self.plugin.name}: "{name}" format saved')
        self.app._refresh_presets()
        self.destroy()


# ------------------------------------------------------------- torrent creator
def torrent_site_settings(settings, plugin):
    """The saved torrent options of one site, with every missing value filled in."""
    saved = (settings.get("torrent") or {}).get("sites", {}).get(plugin.key)
    saved = saved if isinstance(saved, dict) else {}
    try:
        piece = int(saved.get("piece_size", 0))
    except (TypeError, ValueError):
        piece = 0
    return {
        "trackers": str(saved.get("trackers", "\n".join(plugin.default_trackers))),
        "webseeds": str(saved.get("webseeds", "")),
        "comment": str(saved.get("comment", "")),
        "source": str(saved.get("source", plugin.default_source)),
        "private": bool(saved.get("private", True)),
        "piece_size": piece if piece in torrent.PIECE_SIZES else torrent.AUTO,
        "ignore_dotfiles": bool(saved.get("ignore_dotfiles", True)),
    }


def torrent_file_name(source_path):
    """The .torrent file name: the media file's (or folder's) own name, e.g. 'Movie.2025.1080p.torrent'."""
    full = os.path.abspath(source_path)
    base = os.path.basename(full.rstrip("\\/")) or "torrent"
    name = os.path.splitext(base)[0] if os.path.isfile(full) else base
    return name + ".torrent"


def torrent_output_path(settings, source_path):
    """Where a new torrent goes: the folder last used in the Torrent window, else next to the file."""
    full = os.path.abspath(source_path)
    last = (settings.get("torrent") or {}).get("last_dir", "")
    folder = last if last and os.path.isdir(last) else os.path.dirname(full)
    return os.path.join(folder, torrent_file_name(source_path))


class TorrentDialog(tk.Toplevel):
    """Create a .torrent for the chosen file or folder using one site's tracker settings."""
    AUTO_LABEL = "Auto"

    def __init__(self, app, plugin):
        super().__init__(app)
        self.app = app
        self.plugin = plugin
        self.withdraw()
        self.title(f"Create torrent - {plugin.name}")
        self.configure(bg=C["bg"])
        self.transient(app)

        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(int(640 * app.sc), int(sw * 0.94))
        h = min(int(540 * app.sc), int(sh * 0.92))
        x = max(0, min(app.winfo_rootx() + (app.winfo_width() - w) // 2, sw - w))
        y = max(0, min(app.winfo_rooty() + int(20 * app.sc), sh - h - 40))
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(min(int(520 * app.sc), w), min(int(400 * app.sc), h))

        mine = torrent_site_settings(app.settings, plugin)
        start = app.file_var.get().strip().strip('"')
        self.src_var = tk.StringVar(value=start if os.path.exists(start) else "")
        self.comment_var = tk.StringVar(value=mine["comment"])
        self.source_var = tk.StringVar(value=mine["source"])
        self.dots_var = tk.BooleanVar(value=mine["ignore_dotfiles"])
        self.private_var = tk.BooleanVar(value=mine["private"])
        self.size_labels = [self.AUTO_LABEL] + [torrent.format_size(s) for s in torrent.PIECE_SIZES]
        self.size_var = tk.StringVar(
            value=torrent.format_size(mine["piece_size"]) if mine["piece_size"] else self.AUTO_LABEL)
        self.pieces_var = tk.StringVar(value="0")
        self.out_var = tk.StringVar()
        self.pct_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="")
        self.worker = None
        self.results = queue.Queue()
        self.cancel_event = threading.Event()
        self.closed = False
        self.out_edited = False

        self._build(mine)
        self._default_out()
        self.src_var.trace_add("write", lambda *_: self._on_src_change())

        self.protocol("WM_DELETE_WINDOW", self._close)
        self.deiconify()
        apply_default_icon(self)
        try:
            self.grab_set()
        except tk.TclError:
            pass

    # ---- layout
    def _text_box(self, parent, height):
        return tk.Text(parent, height=height, wrap="none", font=FONT_MONO, undo=True, bg=C["field"],
                       fg=C["fg"], insertbackground=C["fg"], selectbackground=C["accent"],
                       selectforeground="#ffffff", relief="flat", highlightthickness=1,
                       highlightbackground=C["border"], highlightcolor=C["accent"], padx=6, pady=4)

    def _build(self, mine):
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)

        bottom = ttk.Frame(body)                       # packed first so it always stays visible
        bottom.pack(side="bottom", fill="x", pady=(10, 0))
        self.create_btn = ttk.Button(bottom, text="Create torrent", width=14, style="Accent.TButton",
                                     command=self._create)
        self.create_btn.pack(side="right")
        ttk.Button(bottom, text="Close", width=9, command=self._close).pack(side="right", padx=(0, 6))
        ttk.Label(bottom, textvariable=self.pct_var, style="Pct.TLabel", width=5, anchor="w").pack(side="left")
        ttk.Label(bottom, textvariable=self.status_var, style="Muted.TLabel", anchor="w").pack(
            side="left", fill="x", expand=True)

        form = ttk.Frame(body)
        form.pack(fill="both", expand=True)
        form.columnconfigure(1, weight=1)
        pad = {"pady": 3}

        ttk.Label(form, text="Path", style="Muted.TLabel").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(form, textvariable=self.src_var).grid(row=0, column=1, sticky="ew", padx=(8, 6), **pad)
        pick = ttk.Frame(form)
        pick.grid(row=0, column=2, **pad)
        ttk.Button(pick, text="File", width=7, command=self._pick_file).pack(side="left")
        ttk.Button(pick, text="Folder", width=7, command=self._pick_folder).pack(side="left", padx=(6, 0))

        ttk.Label(form, text="Trackers", style="Muted.TLabel").grid(row=1, column=0, sticky="nw", **pad)
        self.trackers = self._text_box(form, 4)
        self.trackers.grid(row=1, column=1, columnspan=2, sticky="nsew", padx=(8, 0), **pad)
        self.trackers.insert("1.0", mine["trackers"])
        form.rowconfigure(1, weight=3)
        ttk.Label(form, text="One address per line. A blank line starts a backup group.",
                  style="Muted.TLabel").grid(row=2, column=1, columnspan=2, sticky="w", padx=(8, 0))

        ttk.Label(form, text="Web seeds", style="Muted.TLabel").grid(row=3, column=0, sticky="nw", **pad)
        self.webseeds = self._text_box(form, 2)
        self.webseeds.grid(row=3, column=1, columnspan=2, sticky="nsew", padx=(8, 0), **pad)
        self.webseeds.insert("1.0", mine["webseeds"])
        form.rowconfigure(3, weight=1)

        ttk.Label(form, text="Comment", style="Muted.TLabel").grid(row=4, column=0, sticky="w", **pad)
        ttk.Entry(form, textvariable=self.comment_var).grid(
            row=4, column=1, columnspan=2, sticky="ew", padx=(8, 0), **pad)
        ttk.Label(form, text="Source", style="Muted.TLabel").grid(row=5, column=0, sticky="w", **pad)
        ttk.Entry(form, textvariable=self.source_var).grid(
            row=5, column=1, columnspan=2, sticky="ew", padx=(8, 0), **pad)

        ttk.Label(form, text="Piece size", style="Muted.TLabel").grid(row=6, column=0, sticky="w", **pad)
        piece = ttk.Frame(form)
        piece.grid(row=6, column=1, columnspan=2, sticky="w", padx=(8, 0), **pad)
        self.size_dd = Dropdown(piece, self.size_var, self.size_labels, command=self._on_size_change)
        self.size_dd.pack(side="left")
        ttk.Button(piece, text="Calculate number of pieces", command=self._calc).pack(side="left", padx=(8, 8))
        ttk.Label(piece, textvariable=self.pieces_var, style="Pct.TLabel").pack(side="left")

        opts = ttk.Frame(form)
        opts.grid(row=7, column=1, columnspan=2, sticky="w", padx=(8, 0), **pad)
        ttk.Checkbutton(opts, text="Ignore dotfiles", variable=self.dots_var).pack(side="left")
        ttk.Checkbutton(opts, text="Private torrent", variable=self.private_var).pack(side="left", padx=(16, 0))

        ttk.Label(form, text="Save to", style="Muted.TLabel").grid(row=8, column=0, sticky="w", **pad)
        out = ttk.Entry(form, textvariable=self.out_var)
        out.grid(row=8, column=1, sticky="ew", padx=(8, 6), **pad)
        out.bind("<Key>", lambda e: setattr(self, "out_edited", True))
        ttk.Button(form, text="Browse", width=9, command=self._pick_out).grid(row=8, column=2, **pad)

    # ---- small helpers
    def _src(self):
        return self.src_var.get().strip().strip('"')

    def _piece_bytes(self):
        label = self.size_var.get()
        return next((s for s in torrent.PIECE_SIZES if torrent.format_size(s) == label), torrent.AUTO)

    def _site_values(self):
        return {
            "trackers": self.trackers.get("1.0", "end-1c").strip(),
            "webseeds": self.webseeds.get("1.0", "end-1c").strip(),
            "comment": self.comment_var.get().strip(),
            "source": self.source_var.get().strip(),
            "private": bool(self.private_var.get()),
            "piece_size": self._piece_bytes(),
            "ignore_dotfiles": bool(self.dots_var.get()),
        }

    def _remember(self, out=None):
        store = self.app.settings.setdefault("torrent", {"sites": {}, "last_dir": ""})
        store.setdefault("sites", {})[self.plugin.key] = self._site_values()
        if out:
            store["last_dir"] = os.path.dirname(os.path.abspath(out))
        save_settings(self.app.settings)

    def _default_out(self):
        src = self._src()
        if not src or not os.path.exists(src):
            return
        self.out_var.set(torrent_output_path(self.app.settings, src))

    def _on_src_change(self):
        self.pieces_var.set("0")
        if not self.out_edited:
            self._default_out()

    def _on_size_change(self):
        self.pieces_var.set("0")

    def _calc(self):
        try:
            info = torrent.scan(self._src(), self.dots_var.get())
        except torrent.TorrentError as exc:
            self.pieces_var.set("0")
            self.status_var.set(str(exc))
            return
        chosen = self._piece_bytes()
        size = chosen or torrent.auto_piece_size(info.total)
        count = torrent.piece_count(info.total, size)
        self.pieces_var.set(str(count))
        self.status_var.set(f"{torrent.human_bytes(info.total)} in {len(info.files)} file(s): "
                            f"{count} pieces of {torrent.format_size(size)}" + ("" if chosen else " (auto)"))

    # ---- pickers
    def _start_dir(self):
        src = self._src()
        if src and os.path.exists(src):
            return os.path.dirname(os.path.abspath(src))
        last = self.app.settings.get("last_dir", "")
        return last if last and os.path.isdir(last) else None

    def _pick_file(self):
        opts = {"parent": self, "title": "Select the file to share"}
        if self._start_dir():
            opts["initialdir"] = self._start_dir()
        path = filedialog.askopenfilename(**opts)
        if path:
            self.src_var.set(os.path.normpath(path))

    def _pick_folder(self):
        opts = {"parent": self, "title": "Select the folder to share", "mustexist": True}
        if self._start_dir():
            opts["initialdir"] = self._start_dir()
        path = filedialog.askdirectory(**opts)
        if path:
            self.src_var.set(os.path.normpath(path))

    def _pick_out(self):
        current = self.out_var.get().strip().strip('"')
        opts = {"parent": self, "title": "Save torrent as", "defaultextension": ".torrent",
                "filetypes": [("Torrent files", "*.torrent"), ("All files", "*.*")]}
        if current:
            opts["initialfile"] = os.path.basename(current)
            if os.path.isdir(os.path.dirname(os.path.abspath(current))):
                opts["initialdir"] = os.path.dirname(os.path.abspath(current))
        path = filedialog.asksaveasfilename(**opts)
        if path:
            self.out_var.set(os.path.normpath(path))
            self.out_edited = True

    # ---- creating
    def _create(self):
        if self.worker is not None and self.worker.is_alive():
            return
        src = self._src()
        if not src or not os.path.exists(src):
            messagebox.showinfo("Nothing to share", "Choose the file or folder first.", parent=self)
            return
        out = self.out_var.get().strip().strip('"')
        if not out:
            messagebox.showinfo("Save to", "Choose where to save the torrent.", parent=self)
            return
        if not out.lower().endswith(".torrent"):
            out += ".torrent"
            self.out_var.set(out)
        if not os.path.isdir(os.path.dirname(os.path.abspath(out))):
            messagebox.showinfo("Folder not found", "The folder to save the torrent in does not exist.", parent=self)
            return

        tiers = torrent.parse_trackers(self.trackers.get("1.0", "end-1c"))
        seeds = torrent.parse_urls(self.webseeds.get("1.0", "end-1c"))
        if not tiers and not messagebox.askyesno(
                "No tracker", "No tracker address is set, so the torrent cannot announce anywhere.\n\n"
                "Create it anyway?", parent=self):
            return
        bad = torrent.invalid_urls(tiers) + torrent.invalid_urls(seeds)
        if bad and not messagebox.askyesno(
                "Check the addresses", "These do not look like web addresses:\n    "
                + "\n    ".join(bad[:5]) + "\n\nCreate the torrent anyway?", parent=self):
            return
        if os.path.exists(out) and not messagebox.askyesno(
                "File exists", f"{os.path.basename(out)} already exists. Replace it?", parent=self):
            return

        self._remember(out)
        options = dict(trackers=tiers, webseeds=seeds, comment=self.comment_var.get(),
                       source_tag=self.source_var.get(), private=bool(self.private_var.get()),
                       piece_size=self._piece_bytes(), ignore_dotfiles=bool(self.dots_var.get()))
        self.results = queue.Queue()
        self.cancel_event.clear()
        results, cancel = self.results, self.cancel_event

        def progress(done, total):
            results.put(("progress", min(99.0, 100.0 * done / total) if total else 0.0))

        def work():
            try:
                made = torrent.create(src, progress=progress, cancel=cancel, **options)
                torrent.write_torrent(out, made.data)
                results.put(("done", (made, out)))
            except torrent.Cancelled:
                results.put(("cancelled", None))
            except torrent.TorrentError as exc:
                results.put(("error", str(exc)))
            except OSError as exc:
                results.put(("error", f"Could not save the torrent: {exc.strerror or exc}"))
            except Exception:
                results.put(("error", traceback.format_exc()))

        self.create_btn.state(["disabled"])
        self.pct_var.set("0%")
        self.status_var.set("Creating the torrent (reading and hashing the files)...")
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()
        self.after(100, self._poll)

    def _poll(self):
        if self.closed:
            return
        finished = False
        try:
            while True:
                kind, value = self.results.get_nowait()
                if kind == "progress":
                    self.pct_var.set(f"{int(value)}%")
                elif kind == "done":
                    made, out = value
                    self.pct_var.set("100%")
                    self.status_var.set(f"Saved {os.path.basename(out)}")
                    messagebox.showinfo(
                        "Torrent created",
                        f"{out}\n\nInfo hash:\n{made.info_hash}\n\n{made.files} file(s), "
                        f"{torrent.human_bytes(made.total)}, {made.pieces} pieces of "
                        f"{torrent.format_size(made.piece_size)}", parent=self)
                    finished = True
                elif kind == "cancelled":
                    self.pct_var.set("")
                    self.status_var.set("Stopped")
                    finished = True
                elif kind == "error":
                    self.pct_var.set("")
                    self.status_var.set("Failed")
                    messagebox.showerror("Could not create the torrent", value, parent=self)
                    finished = True
        except queue.Empty:
            pass
        if finished:
            self.create_btn.state(["!disabled"])
        else:
            self.after(100, self._poll)

    def _close(self):
        if self.worker is not None and self.worker.is_alive():
            if not messagebox.askyesno("Stop?", "A torrent is still being created. Stop it and close?",
                                       parent=self):
                return
            self.cancel_event.set()
        self._remember()
        self.closed = True
        self.destroy()


# ------------------------------------------- file dialog that does not block the app
def _ofn_struct():
    """The Windows OPENFILENAMEW structure (explicit sizes, so it is the same layout as in C)."""
    import ctypes
    u32, u16, ptr = ctypes.c_uint32, ctypes.c_uint16, ctypes.c_void_p

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", u32), ("hwndOwner", ptr), ("hInstance", ptr),
            ("lpstrFilter", ptr), ("lpstrCustomFilter", ptr), ("nMaxCustFilter", u32),
            ("nFilterIndex", u32), ("lpstrFile", ptr), ("nMaxFile", u32),
            ("lpstrFileTitle", ptr), ("nMaxFileTitle", u32), ("lpstrInitialDir", ptr),
            ("lpstrTitle", ptr), ("Flags", u32), ("nFileOffset", u16), ("nFileExtension", u16),
            ("lpstrDefExt", ptr), ("lCustData", ctypes.c_ssize_t), ("lpfnHook", ptr),
            ("lpTemplateName", ptr), ("pvReserved", ptr), ("dwReserved", u32), ("FlagsEx", u32),
        ]
    return OPENFILENAMEW


def native_open_file(title, initial_dir, filetypes, holder):
    """Windows 'Open' dialog meant to run in a worker thread with NO owner window, so the main
    window stays usable while it is open (a file can be dragged from the dialog onto the app).
    Returns the chosen path, or "" if cancelled. Raises RuntimeError if Windows reports a problem."""
    import ctypes
    OPENFILENAMEW = _ofn_struct()
    comdlg32, kernel32, ole32 = ctypes.windll.comdlg32, ctypes.windll.kernel32, ctypes.windll.ole32
    comdlg32.GetOpenFileNameW.argtypes = [ctypes.c_void_p]
    comdlg32.GetOpenFileNameW.restype = ctypes.c_int
    comdlg32.CommDlgExtendedError.restype = ctypes.c_uint32

    filt = "".join(f"{label}\0{patterns.replace(' ', ';')}\0" for label, patterns in filetypes) + "\0"
    filter_buf = (ctypes.c_wchar * len(filt))(*filt)
    file_buf = ctypes.create_unicode_buffer(32768)
    title_buf = ctypes.create_unicode_buffer(title)
    dir_buf = ctypes.create_unicode_buffer(initial_dir) if initial_dir else None

    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.lpstrFilter = ctypes.addressof(filter_buf)
    ofn.nFilterIndex = 1
    ofn.lpstrFile = ctypes.addressof(file_buf)
    ofn.nMaxFile = len(file_buf)
    ofn.lpstrTitle = ctypes.addressof(title_buf)
    if dir_buf is not None:
        ofn.lpstrInitialDir = ctypes.addressof(dir_buf)
    # explorer style | file must exist | path must exist | hide read-only box | keep working folder
    ofn.Flags = 0x80000 | 0x1000 | 0x800 | 0x4 | 0x8

    holder["tid"] = kernel32.GetCurrentThreadId()
    ole32.CoInitialize(None)
    try:
        ok = comdlg32.GetOpenFileNameW(ctypes.addressof(ofn))
    finally:
        ole32.CoUninitialize()
        holder["tid"] = None
    if ok:
        return file_buf.value
    err = comdlg32.CommDlgExtendedError()
    if err:
        raise RuntimeError(f"Windows file dialog error {err}")
    return ""


def close_thread_windows(tid):
    """Ask every top-level window of one thread (here: the Open dialog) to close."""
    if os.name != "nt" or not tid:
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        proc_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t)

        def close_one(hwnd, _lparam):
            user32.PostMessageW(hwnd, 0x0010, 0, 0)               # WM_CLOSE
            return 1

        callback = proc_type(close_one)
        user32.EnumThreadWindows.argtypes = [ctypes.c_uint32, proc_type, ctypes.c_ssize_t]
        user32.EnumThreadWindows(tid, callback, 0)
    except Exception:
        pass


# ---------------------------------------------------------------------- GUI
def _dnd_works():
    """True only if tkinterdnd2 is installed AND its native part loads on this PC."""
    if TkinterDnD is None:
        return False
    try:
        probe = TkinterDnD.Tk()
        probe.destroy()
        return True
    except Exception:
        return False


DND_OK = _dnd_works()
BaseTk = TkinterDnD.Tk if DND_OK else tk.Tk


class App(BaseTk):
    def __init__(self):
        super().__init__()
        self.withdraw()
        self.title(version.APP_NAME)
        self.configure(bg=C["bg"])
        self.sc = 1.0
        self.settings = load_settings()
        self._setup_style()
        self._fit_to_screen()

        self.plugins = []
        self.q = queue.Queue()
        self.busy = False
        self.current_site = None
        self.settings_win = None
        self.format_win = None
        self.torrent_win = None
        self._browse_thread = None
        self._browse_holder = {}
        self._browse_q = queue.Queue()
        self._hint_active = False

        self.site_var = tk.StringVar()
        self.preset_var = tk.StringVar()
        self.file_var = tk.StringVar()
        self.auto_gen = tk.BooleanVar(value=bool(self.settings.get("auto_generate", True)))
        self.auto_copy = tk.BooleanVar(value=bool(self.settings.get("auto_copy", True)))
        self.auto_torrent = tk.BooleanVar(value=bool(self.settings.get("auto_torrent", False)))
        self._torrent_note = ""
        self.status_var = tk.StringVar(value="Ready")
        self.pct_var = tk.StringVar(value="")
        self._pct_target = 0.0
        self._pct_shown = 0.0
        self._pct_running = False

        try:
            os.makedirs(DEFAULT_LIB_DIR, exist_ok=True)     # so users have a place to drop the tools
        except OSError:
            pass

        self._build_ui()
        self.site_var.trace_add("write", self._on_site_change)
        self._load_site_scripts()
        self._check_tools()

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.bind("<Control-o>", lambda e: self.browse())
        self.bind("<Configure>", self._track_geometry)
        if DND_OK:
            self._enable_drop()
        self.update_idletasks()
        self.deiconify()
        apply_default_icon(self)
        if self.settings["window"].get("maximized"):
            try:
                self.state("zoomed")
            except tk.TclError:
                pass

    # ---- window / theme
    def _fit_to_screen(self):
        """Restore the last window size/position, or size it from the screen so it always fits."""
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.sc = max(1.0, self.winfo_fpixels("1i") / 96.0)
        max_w, max_h = int(sw * 0.96), sh - 48
        min_w, min_h = min(int(480 * self.sc), max_w), min(int(320 * self.sc), max_h)
        w = min(int(600 * self.sc), int(sw * 0.92))
        h = min(int(440 * self.sc), int(sh * 0.80))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - int(sh * 0.02))
        saved = self.settings.get("window") or {}
        try:
            w = max(min_w, min(int(saved["w"]), max_w))
            h = max(min_h, min(int(saved["h"]), max_h))
            sx, sy = int(saved["x"]), int(saved["y"])
            if 0 <= sx <= sw - 100 and 0 <= sy <= sh - 100:          # still on this screen
                x, y = min(sx, sw - w), min(sy, sh - h - 40)
            else:
                x, y = max(0, (sw - w) // 2), max(0, (sh - h) // 2)
        except (KeyError, TypeError, ValueError):
            pass
        self.geometry(f"{w}x{h}+{x}+{y}")
        self._normal_geo = f"{w}x{h}+{x}+{y}"
        self.minsize(min_w, min_h)
        self.maxsize(sw, sh)

    def _track_geometry(self, event):
        """Remember the un-maximised size/position so it can be restored next time."""
        if event.widget is self:
            try:
                if self.state() == "normal":
                    self._normal_geo = self.geometry()
            except tk.TclError:
                pass

    def _setup_style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=C["bg"], foreground=C["fg"], font=FONT)
        st.configure("TFrame", background=C["bg"])
        st.configure("TLabel", background=C["bg"], foreground=C["fg"])
        st.configure("Muted.TLabel", foreground=C["muted"])
        st.configure("Head.TLabel", font=(FONT[0], 10, "bold"))
        st.configure("Good.TLabel", foreground=C["good"])
        st.configure("Bad.TLabel", foreground=C["bad"])
        st.configure("Pct.TLabel", foreground=C["accent"], font=(FONT[0], 11, "bold"))
        st.configure("TEntry", fieldbackground=C["field"], foreground=C["fg"],
                     insertcolor=C["fg"], bordercolor=C["border"], lightcolor=C["border"],
                     darkcolor=C["border"], padding=4)
        st.map("TEntry",
               bordercolor=[("focus", C["accent"])], lightcolor=[("focus", C["accent"])],
               darkcolor=[("focus", C["accent"])], fieldbackground=[("disabled", C["bg"])])
        st.configure("TButton", background=C["panel"], foreground=C["fg"],
                     bordercolor=C["border"], lightcolor=C["panel"], darkcolor=C["panel"],
                     focuscolor=C["panel"], padding=(8, 4), anchor="center")
        st.map("TButton",
               background=[("pressed", C["border"]), ("active", C["hover"]), ("disabled", C["bg"])],
               foreground=[("disabled", C["muted"])])
        st.configure("Accent.TButton", background=C["accent"], foreground="#ffffff",
                     bordercolor=C["accent"], lightcolor=C["accent"], darkcolor=C["accent"],
                     focuscolor=C["accent"], padding=(8, 4), anchor="center")
        st.map("Accent.TButton",
               background=[("pressed", C["accent"]), ("active", C["accent_hover"]),
                           ("disabled", C["border"])],
               foreground=[("disabled", C["muted"])])
        st.configure("TCheckbutton", background=C["bg"], foreground=C["fg"],
                     focuscolor=C["bg"], indicatorbackground=C["field"],
                     indicatorforeground="#ffffff", upperbordercolor=C["border"],
                     lowerbordercolor=C["border"])
        st.map("TCheckbutton", background=[("active", C["bg"])],
               indicatorbackground=[("selected", C["accent"]), ("pressed", C["hover"])])
        st.configure("TRadiobutton", background=C["bg"], foreground=C["fg"],
                     focuscolor=C["bg"], indicatorbackground=C["field"],
                     indicatorforeground="#ffffff", upperbordercolor=C["border"],
                     lowerbordercolor=C["border"])
        st.map("TRadiobutton", background=[("active", C["bg"])],
               indicatorbackground=[("selected", C["accent"]), ("pressed", C["hover"])])
        st.configure("Vertical.TScrollbar", background=C["panel"], troughcolor=C["bg"],
                     bordercolor=C["bg"], lightcolor=C["panel"], darkcolor=C["panel"],
                     arrowcolor=C["muted"])
        st.map("Vertical.TScrollbar", background=[("active", C["hover"])])

    # ---- layout
    def _build_ui(self):
        root = ttk.Frame(self, padding=8)
        root.pack(fill="both", expand=True)

        # Site / File / Format rows: the buttons share one column, so they line up
        form = ttk.Frame(root)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="Site", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        self.site_dd = Dropdown(form, self.site_var, placeholder="Select a site")
        self.site_dd.grid(row=0, column=1, sticky="ew", padx=(8, 6), pady=2)
        ttk.Button(form, text="Settings", width=9, command=self.open_settings).grid(row=0, column=2, pady=2)

        ttk.Label(form, text="File", style="Muted.TLabel").grid(row=1, column=0, sticky="w")
        entry = ttk.Entry(form, textvariable=self.file_var)
        entry.grid(row=1, column=1, sticky="ew", padx=(8, 6), pady=2)
        entry.bind("<Return>", lambda e: self.generate())
        ttk.Button(form, text="Browse", width=9, command=self.browse).grid(row=1, column=2, pady=2)

        ttk.Label(form, text="Format", style="Muted.TLabel").grid(row=2, column=0, sticky="w")
        self.preset_dd = Dropdown(form, self.preset_var, placeholder="-", command=self._on_preset_selected)
        self.preset_dd.grid(row=2, column=1, sticky="ew", padx=(8, 6), pady=2)
        ttk.Button(form, text="Edit", width=9, command=self.open_format).grid(row=2, column=2, pady=2)

        # all action buttons on one line
        actions = ttk.Frame(root)
        actions.pack(fill="x", pady=(8, 6))
        self.gen_btn = ttk.Button(actions, text="Generate", width=9, style="Accent.TButton",
                                  command=self.generate)
        self.gen_btn.pack(side="left")
        ttk.Button(actions, text="Copy", width=9, command=self.copy_output).pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="Save", width=9, command=self.save_output).pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="Clear", width=9,
                   command=lambda: self.output.delete("1.0", "end")).pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="Torrent", width=9, command=self.open_torrent).pack(side="left", padx=(6, 0))
        ttk.Label(actions, textvariable=self.pct_var, style="Pct.TLabel", width=5,
                  anchor="e").pack(side="right")

        bottom = ttk.Frame(root)
        bottom.pack(side="bottom", fill="x", pady=(6, 0))
        ttk.Checkbutton(bottom, text="Auto-generate on open", variable=self.auto_gen).pack(side="left")
        ttk.Checkbutton(bottom, text="Copy to Clipboard", variable=self.auto_copy).pack(side="left", padx=(10, 0))
        ttk.Checkbutton(bottom, text="Torrent Creator", variable=self.auto_torrent).pack(side="left", padx=(10, 0))
        ttk.Label(bottom, textvariable=self.status_var, style="Muted.TLabel", anchor="e").pack(
            side="left", fill="x", expand=True, padx=(10, 0))

        box = ttk.Frame(root)
        box.pack(fill="both", expand=True)
        sb = ttk.Scrollbar(box, orient="vertical")
        sb.pack(side="right", fill="y")
        self.output = tk.Text(
            box, wrap="word", font=FONT_MONO, undo=True, bg=C["field"], fg=C["fg"],
            insertbackground=C["fg"], selectbackground=C["accent"], selectforeground="#ffffff",
            relief="flat", highlightthickness=1, highlightbackground=C["border"],
            highlightcolor=C["accent"], padx=8, pady=6, height=4, yscrollcommand=sb.set)
        self.output.pack(side="left", fill="both", expand=True)
        sb.configure(command=self.output.yview)
        self._highlight_output = enable_highlight(self.output)
        self.output.tag_configure("hint", foreground=C["muted"])

    def set_status(self, text):
        text = " ".join(str(text).split())
        self.status_var.set(text if len(text) <= 110 else text[:107] + "...")

    # ---- settings dialog
    # ---- drag & drop
    def _enable_drop(self):
        """Accept dropped files anywhere in the window (every widget has to be registered)."""
        def walk(widget):
            yield widget
            for child in widget.winfo_children():
                yield from walk(child)
        for widget in walk(self):
            try:
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_drop)
            except Exception:
                pass

    def _on_drop(self, event):
        try:
            dropped = list(self.tk.splitlist(event.data))      # handles {paths with spaces}
        except Exception:
            dropped = [str(event.data)]
        files = [p for p in dropped if os.path.isfile(p)]
        if self.busy:
            self.set_status("Busy - drop the file again when this one is finished")
        elif not files:
            self.set_status("Drop a media file (folders are not supported)")
        else:
            self._close_browse_dialog()
            path = os.path.normpath(files[0])
            self.file_var.set(path)
            self.settings["last_dir"] = os.path.dirname(path)
            if len(files) > 1:
                self.set_status("Several files dropped - using the first one")
            if self.auto_gen.get():
                self.generate()
            elif len(files) == 1:
                self.set_status("File selected - press Generate")
        return event.action

    def open_settings(self):
        if self.settings_win is not None:
            try:
                if self.settings_win.winfo_exists():
                    self.settings_win.lift()
                    return
            except tk.TclError:
                pass
        self.settings_win = SettingsDialog(self)

    def open_torrent(self):
        plugin = self.current_plugin()
        if not plugin:
            messagebox.showinfo("Select a site", "Select the site first - its tracker settings are used "
                                "for the torrent.")
            return
        if self.torrent_win is not None:
            try:
                if self.torrent_win.winfo_exists():
                    self.torrent_win.lift()
                    return
            except tk.TclError:
                pass
        self.torrent_win = TorrentDialog(self, plugin)

    def open_format(self):
        plugin = self.current_plugin()
        if not plugin:
            messagebox.showinfo("Select a site", "Select the site first, then edit its format.")
            return
        if not plugin.default_template:
            messagebox.showinfo("Not editable", f"The {plugin.name} format can't be edited.")
            return
        if self.format_win is not None:
            try:
                if self.format_win.winfo_exists():
                    self.format_win.lift()
                    return
            except tk.TclError:
                pass
        self.format_win = FormatDialog(self, plugin)

    # ---- sites (loaded once at startup)
    def _load_site_scripts(self):
        self.plugins, errors = load_plugins()
        names = [p.name for p in self.plugins]
        self.site_dd.set_values(names)
        last = self.settings.get("last_site", "")
        self.site_var.set(last if last in names else "")      # nothing chosen yet on a first run
        if not self.site_var.get():
            self._show_hint("Select a site from the list above to begin."
                            + ("\nThen click Browse, or drag a media file into this window." if DND_OK else ""))
        self.set_status(f"{len(names)} site(s) available")
        self._refresh_presets()
        if errors:
            messagebox.showwarning("Some scripts could not be loaded", "\n\n".join(errors))

    def _check_tools(self):
        tools = resolve_tools(self.settings)
        self.missing_tools = [label for label, base in TOOLS if not tools[base]]
        if self.missing_tools:
            self.set_status("Tools missing - see Settings")
            self.after(300, self._show_tools_hint)

    def _show_tools_hint(self):
        lib = effective_lib_dir(self.settings)
        messagebox.showinfo(
            "Tools needed",
            "These tools were not found:\n    " + ", ".join(self.missing_tools) +
            f"\n\nPut ffmpeg.exe, ffprobe.exe and MediaInfo.exe in this folder:\n{lib}"
            "\n\nor pick another folder under Settings.")

    def _on_site_change(self, *_):
        name = self.site_var.get()
        if name:
            self.settings["last_site"] = name
            self._clear_hint()
        self._refresh_presets()

    def _refresh_presets(self):
        """Fill the Format list with the selected site's presets and show the active one."""
        plugin = self.current_plugin()
        if not plugin or not plugin.default_template:
            self.preset_dd.set_values([])
            self.preset_var.set("")
            self.preset_dd.set_enabled(False)
            return
        info = normalize_presets(self.settings.get("presets", {}).get(plugin.key))
        choices = preset_choices(info)
        self.preset_dd.set_values([name for _, name in choices])
        self.preset_var.set(next((n for i, n in choices if i == info["active"]), choices[0][1]))
        self.preset_dd.set_enabled(not self.busy)

    def _on_preset_selected(self):
        """Switch the site's active format instantly."""
        plugin = self.current_plugin()
        if not plugin or not plugin.default_template:
            return
        info = normalize_presets(self.settings.get("presets", {}).get(plugin.key))
        name = self.preset_var.get()
        info["active"] = next((i for i, n in preset_choices(info) if n == name), 0)
        self.settings.setdefault("presets", {})[plugin.key] = info
        save_settings(self.settings)
        self.set_status(f'{plugin.name}: using the "{name}" format')

    def _show_hint(self, text):
        self.output.delete("1.0", "end")
        self.output.insert("1.0", text, "hint")
        self._hint_active = True

    def _clear_hint(self):
        if self._hint_active:
            self.output.delete("1.0", "end")
            self._hint_active = False

    def current_plugin(self):
        name = self.site_var.get()
        return next((p for p in self.plugins if p.name == name), None)

    # ---- actions
    def browse(self):
        """Open the file dialog. On Windows it runs without blocking this window, so a file can
        also be dragged from the dialog onto the app. Falls back to the normal modal dialog."""
        if self.busy:
            return
        if self._browse_thread is not None and self._browse_thread.is_alive():
            self.set_status("The file window is already open - look in the taskbar")
            return
        last_dir = self.settings.get("last_dir", "")
        last_dir = last_dir if last_dir and os.path.isdir(last_dir) else ""
        if os.name != "nt":
            self._browse_modal(last_dir)
            return

        self._browse_holder = {"tid": None}
        self._browse_q = queue.Queue()
        holder, results = self._browse_holder, self._browse_q

        def work():
            try:
                results.put(("path", native_open_file("Select media file", last_dir, MEDIA_TYPES, holder)))
            except Exception as exc:
                results.put(("error", str(exc)))

        self._browse_thread = threading.Thread(target=work, daemon=True)
        self._browse_thread.start()
        self.set_status("Choose a file in the window that opened - or drag it onto this window")
        self.after(150, lambda: self._poll_browse(last_dir))

    def _poll_browse(self, last_dir):
        try:
            kind, value = self._browse_q.get_nowait()
        except queue.Empty:
            self.after(150, lambda: self._poll_browse(last_dir))
            return
        if kind == "error":
            self._browse_modal(last_dir)               # the non-blocking dialog failed: use the old way
        elif value:
            self._use_file(value)
        elif self.status_var.get().startswith("Choose a file"):
            self.set_status("Ready")

    def _browse_modal(self, last_dir):
        opts = {"title": "Select media file", "filetypes": MEDIA_TYPES}
        if last_dir:
            opts["initialdir"] = last_dir
        path = filedialog.askopenfilename(**opts)
        if path:
            self._use_file(path)

    def _use_file(self, path):
        self.file_var.set(os.path.normpath(path))
        self.settings["last_dir"] = os.path.dirname(path)
        if self.auto_gen.get():
            self.generate()

    def _close_browse_dialog(self):
        if self._browse_thread is not None and self._browse_thread.is_alive():
            close_thread_windows(self._browse_holder.get("tid"))

    def runtime_settings(self, plugin):
        s = dict(self.settings)
        lib = effective_lib_dir(self.settings)
        os.environ["PATH"] = lib + os.pathsep + BASE_PATH
        s["lib_dir"] = lib
        s["app_dir"] = APP_DIR
        tools = resolve_tools(self.settings)
        s["ffmpeg_path"] = tools["ffmpeg"]
        s["ffprobe_path"] = tools["ffprobe"]
        s["mediainfo_path"] = tools["mediainfo"]
        s["upload_image"] = imagehost.UploadChain(self.settings["host_keys"])
        fmt = SCREENSHOT_FORMATS.get(self.settings.get("screenshot_format"),
                                     SCREENSHOT_FORMATS[DEFAULT_SCREENSHOT_FORMAT])
        s["screenshot_ext"] = fmt["ext"]
        s["screenshot_args"] = list(fmt["args"])
        s["screenshot_count"] = clamp_count(self.settings.get("screenshot_count"))
        s["pick_timestamps"] = pick_timestamps
        s["template"] = self.template_for(plugin)
        s["render"] = templating.render
        return s

    def template_for(self, plugin):
        """The format to use for this site: its active preset, or the built-in one."""
        info = normalize_presets(self.settings.get("presets", {}).get(plugin.key))
        slot = info["slots"][info["active"]]
        return slot["text"] if slot else plugin.default_template

    def generate(self):
        if self.busy:
            return
        plugin = self.current_plugin()
        if not plugin:
            self._show_hint("Select the site you want to create the description for "
                            "(use the Site list above), then generate again.")
            self.set_status("Select a site first")
            return
        path = self.file_var.get().strip().strip('"')
        if not os.path.isfile(path):
            messagebox.showinfo("No file", "Choose a media file first.")
            return
        if plugin.uses_image_host and not any(k.strip() for k in self.settings["host_keys"].values()):
            messagebox.showinfo("Image host key needed",
                                "Add at least one image host key in Settings first.")
            self.open_settings()
            return

        save_settings(self.settings)
        self.busy = True
        self.current_site = plugin.name
        self.gen_btn.state(["disabled"])
        self.site_dd.set_enabled(False)
        self.preset_dd.set_enabled(False)
        self._hint_active = False
        self.output.delete("1.0", "end")
        self.set_status(f"[{plugin.name}] Working...")
        self._pct_target = 0.0
        self._pct_shown = 0.0
        self.pct_var.set("0%")
        self._start_pct_loop()

        settings = self.runtime_settings(plugin)
        self._torrent_note = ""
        threading.Thread(target=self._worker, args=(plugin, path, settings, bool(self.auto_torrent.get())),
                         daemon=True).start()
        self.after(100, self._poll)

    def _worker(self, plugin, path, settings, make_torrent=False):
        share = 0.6 if make_torrent else 1.0        # the description gets the first part of the percentage

        def log(msg, percent=None):
            self.q.put(("log", (str(msg), None if percent is None else percent * share)))
        try:
            result = call_generate(plugin.generate, path, settings, log)
            if make_torrent:
                self.q.put(("torrent", self._auto_torrent(plugin, path)))
            self.q.put(("done", result))
        except RuntimeError as exc:
            self.q.put(("user_error", str(exc)))
        except Exception:
            self.q.put(("error", traceback.format_exc()))

    def _auto_torrent(self, plugin, path):
        """Auto-torrent: make the torrent from this site's saved Torrent-window options.
        Never raises - it returns a short note for the status line."""
        site = torrent_site_settings(self.settings, plugin)
        tiers = torrent.parse_trackers(site["trackers"])
        seeds = torrent.parse_urls(site["webseeds"])
        if not tiers:
            return "no torrent: add your tracker address in the Torrent window first"
        bad = torrent.invalid_urls(tiers) + torrent.invalid_urls(seeds)
        if bad:
            return f"no torrent: check the address {bad[0]}"

        def progress(done, total):
            pct = 60.0 + (min(0.99, done / total) * 39.0 if total else 0.0)
            self.q.put(("log", ("Creating the torrent...", pct)))
        try:
            out = torrent_output_path(self.settings, path)
            made = torrent.create(
                path, progress=progress, trackers=tiers, webseeds=seeds, comment=site["comment"],
                source_tag=site["source"], private=site["private"], piece_size=site["piece_size"],
                ignore_dotfiles=site["ignore_dotfiles"])
            torrent.write_torrent(out, made.data)            # an older file of that name is replaced
            return f"torrent saved: {os.path.basename(out)}"
        except torrent.TorrentError as exc:
            return f"no torrent: {exc}"
        except OSError as exc:
            return f"no torrent: could not save it ({exc.strerror or exc})"
        except Exception:
            return "no torrent: unexpected error"

    def _poll(self):
        finished = False
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    msg, pct = payload
                    self.set_status(f"[{self.current_site}] {msg}")
                    if pct is not None:
                        self._pct_target = max(self._pct_target, min(100.0, float(pct)))
                elif kind == "done":
                    self.output.insert("1.0", payload)
                    self._pct_target = 100.0
                    done_text = "Done"
                    if self.auto_copy.get() and payload:
                        copy_to_clipboard(self, payload)
                        done_text = "Done - copied to clipboard"
                    if self._torrent_note:
                        done_text += f" - {self._torrent_note}"
                    self.set_status(f"[{self.current_site}] {done_text}")
                    finished = True
                elif kind == "torrent":
                    self._torrent_note = payload
                elif kind == "user_error":
                    self._pct_reset()
                    self.set_status(f"[{self.current_site}] Failed")
                    messagebox.showerror("Error", payload)
                    finished = True
                elif kind == "error":
                    self._pct_reset()
                    self.output.insert("1.0", payload)
                    self.set_status(f"[{self.current_site}] Script crashed - details in the box")
                    finished = True
        except queue.Empty:
            pass

        if finished:
            self.busy = False
            self.gen_btn.state(["!disabled"])
            self.site_dd.set_enabled(True)
            self._refresh_presets()
        else:
            self.after(100, self._poll)

    # ---- percentage (eases toward the latest reported value)
    def _start_pct_loop(self):
        if not self._pct_running:
            self._pct_running = True
            self._tick_pct()

    def _tick_pct(self):
        diff = self._pct_target - self._pct_shown
        if abs(diff) < 0.5:
            self._pct_shown = self._pct_target
        else:
            self._pct_shown += diff * 0.2
        self.pct_var.set(f"{int(round(self._pct_shown))}%")
        if self.busy or self._pct_shown != self._pct_target:
            self.after(30, self._tick_pct)
        else:
            self._pct_running = False

    def _pct_reset(self):
        self._pct_target = 0.0
        self._pct_shown = 0.0
        self.pct_var.set("")

    # ---- output
    def _get_text(self):
        return "" if self._hint_active else self.output.get("1.0", "end-1c")

    def copy_output(self):
        text = self._get_text()
        if text:
            copy_to_clipboard(self, text)
            self.set_status("Copied to clipboard")

    def save_output(self):
        text = self._get_text()
        if not text:
            return
        stem = os.path.splitext(os.path.basename(self.file_var.get() or "description"))[0]
        site = (self.current_site or "description").replace(" ", "_")
        path = filedialog.asksaveasfilename(
            defaultextension=".txt", initialfile=f"{site}_{stem}.txt",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")])
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            self.set_status(f"Saved {os.path.basename(path)}")

    def on_close(self):
        self._close_browse_dialog()
        self.settings["auto_generate"] = bool(self.auto_gen.get())
        self.settings["auto_copy"] = bool(self.auto_copy.get())
        self.settings["auto_torrent"] = bool(self.auto_torrent.get())
        try:
            maximized = self.state() == "zoomed"
            geo = self._normal_geo if maximized else self.geometry()
            m = re.match(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", geo)
            if m:
                w, h, x, y = (int(g) for g in m.groups())
                self.settings["window"] = {"w": w, "h": h, "x": x, "y": y, "maximized": maximized}
        except (tk.TclError, AttributeError):
            pass
        save_settings(self.settings)
        self.destroy()


if __name__ == "__main__":
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    os.environ["PATH"] = DEFAULT_LIB_DIR + os.pathsep + BASE_PATH
    App().mainloop()
