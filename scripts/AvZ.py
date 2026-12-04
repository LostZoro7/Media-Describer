"""AvistaZ description script - plugin for Media Describer."""
#AvZ needs mediainfo so this one is for MI only.. for desc/autofill you need to use scripts.
import os
import subprocess

NAME = "AvistaZ"
USES_IMAGE_HOST = False   # no screenshots uploaded

# Raw MediaInfo only (folder path stripped). Users can still customize in the Format editor.
DEFAULT_TEMPLATE = "{mediainfo}"

# (name, short description) - shown in the editor's "Insert placeholder" list
PLACEHOLDERS = [
    ("mediainfo", "Full MediaInfo text (folder path removed)"),
    ("filename", "File name only"),
]


def _startupinfo():
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        return si
    return None


def _require(path, label):
    if not path or not os.path.isfile(path):
        raise RuntimeError(
            f"{label} not found.\nPut it in the 'lib' folder next to the app, or pick the tools folder in Settings."
        )


def get_mediainfo(mediainfo, path):
    """Fetches mediainfo text and replaces the full folder path with just the file name."""
    res = subprocess.run([mediainfo, path], capture_output=True, text=True, encoding="utf-8",
                         errors="replace", startupinfo=_startupinfo())
    raw_output = res.stdout.strip() if res.stdout else ""
    clean_filename = os.path.basename(path)

    clean_lines = []
    for line in raw_output.splitlines():
        if line.startswith("Complete name"):
            line = f"Complete name                            : {clean_filename}"
        clean_lines.append(line)
    return "\n".join(clean_lines)


def generate(media_path, settings, log=None):
    log = log or (lambda *a, **k: None)
    mediainfo = settings.get("mediainfo_path")

    _require(mediainfo, "MediaInfo")

    log("Reading media info...", 20)
    mi_text = get_mediainfo(mediainfo, media_path)

    log("Building description...", 90)
    render = settings.get("render")
    if not callable(render):
        raise RuntimeError("No template engine available. Run this script from Media Describer.")

    values = {
        "mediainfo": mi_text,
        "filename": os.path.basename(media_path),
    }
    return render(settings.get("template") or DEFAULT_TEMPLATE, values)
