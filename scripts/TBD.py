"""TorrentBD description script - plugin for Media Describer."""
import os
import random
import subprocess
import tempfile

NAME = "TorrentBD"
USES_IMAGE_HOST = True   # this site needs screenshots uploaded

# The description format. Users can edit it in the app (Format button); this is the
# built-in version that "Reset to default" restores.
DEFAULT_TEMPLATE = """[hr][size=5][center][b][color=#FF8040]Post[url=https://www.torrentbd.net/forums.php?action=viewtopic&topicid=24659] Here![/url] If the download is stalled[/color][/b][/center][/size][hr]
[df][font=Comic Sans MS][size=5][color=#037E8C]I am shared IP user🥲[/color][/size][/font][/df]
[hr][center][img]https://i.ibb.co.com/B2vgc2Tj/Media-Info.png[/img][/center][hr]
[b][size=2][font=consolas][mediainfo]
{mediainfo}
[/mediainfo][/font][/size][/b]

[hr][center][img]https://i.ibb.co.com/TqB0ZcYG/Screen-Shots.png[/img][/center][hr]
[center]
{screenshots}
[/center]
[hr][center][img]https://i.ibb.co.com/tpZFtC5W/Thank-You.png[/img][/center][hr]
[b][center][color=#C63968]"Being Alone Is More Painful Than Getting Hurt"[/color]
[color=#7EC544]"Monkey D. Luffy"[/color][/center][/b]"""

# (name, short description) - shown in the editor's "Insert placeholder" list
PLACEHOLDERS = [
    ("mediainfo", "Full MediaInfo text (folder path removed)"),
    ("screenshots", "All screenshots, one [img] line each"),
    ("filename", "File name only"),
] + [(f"screenshot_{n}", f"Link of screenshot {n} only") for n in range(1, 11)]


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


def get_video_duration(ffprobe, path):
    cmd = [ffprobe, "-v", "error", "-show_entries", "format=duration",
           "-of", "default=noprint_wrappers=1:nokey=1", path]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", startupinfo=_startupinfo())
        return float(res.stdout.strip()) if res.returncode == 0 and res.stdout else None
    except (ValueError, TypeError):
        return None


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
    ffmpeg = settings.get("ffmpeg_path")
    ffprobe = settings.get("ffprobe_path")
    mediainfo = settings.get("mediainfo_path")
    upload = settings.get("upload_image")
    ext = settings.get("screenshot_ext") or "png"                      # chosen in Settings
    out_args = settings.get("screenshot_args") or ["-pix_fmt", "rgb24"]

    _require(ffmpeg, "FFmpeg")
    _require(ffprobe, "FFprobe")
    _require(mediainfo, "MediaInfo")
    if not callable(upload):
        raise RuntimeError("No image uploader available. Run this script from Media Describer.")

    log("Reading media info...", 5)
    mi_text = get_mediainfo(mediainfo, media_path)
    log("Checking video length...", 10)
    duration = get_video_duration(ffprobe, media_path)
    if not duration or duration <= 0:
        raise RuntimeError("Could not determine video duration.")

    count = int(settings.get("screenshot_count") or 3)           # chosen in Settings
    pick = settings.get("pick_timestamps")                       # random moments, in order
    times = pick(duration, count) if callable(pick) else [
        duration * (0.1 + 0.7 * (k + 0.5) / count) for k in range(count)]
    step = 75.0 / count                                          # share of the progress bar per shot

    uploaded_urls = []
    last_error = ""
    with tempfile.TemporaryDirectory() as tmp:
        for i, ts in enumerate(times):
            base = int(15 + i * step)
            log(f"Screenshot {i + 1}/{count}: capturing...", base)
            temp_img = os.path.join(tmp, f"ss_{i}.{ext}")
            cmd = [ffmpeg, "-y", "-ss", str(ts), "-i", media_path,
                   "-frames:v", "1", *out_args, temp_img]
            subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL,
                           startupinfo=_startupinfo())

            if not os.path.isfile(temp_img):
                last_error = "ffmpeg could not capture a frame"
                log(f"Screenshot {i + 1}/{count}: capture failed", int(base + step))
                continue

            log(f"Screenshot {i + 1}/{count}: uploading...", int(base + step * 0.4))
            try:
                uploaded_urls.append(upload(temp_img, log))
                host = getattr(upload, "last_host", "")
                log(f"Screenshot {i + 1}/{count}: uploaded" + (f" ({host})" if host else ""), int(base + step))
            except RuntimeError as exc:
                last_error = str(exc)
                log(f"Screenshot {i + 1}/{count}: upload failed", int(base + step))

    if not uploaded_urls:
        raise RuntimeError(f"No screenshots could be uploaded.\n{last_error}")

    log("Building description...", 95)
    render = settings.get("render")
    if not callable(render):
        raise RuntimeError("No template engine available. Run this script from Media Describer.")
    values = {
        "mediainfo": mi_text,
        "screenshots": "\n".join(f"[img]{u}[/img]" for u in uploaded_urls),
        "filename": os.path.basename(media_path),
    }
    for n in range(10):
        values[f"screenshot_{n + 1}"] = uploaded_urls[n] if n < len(uploaded_urls) else ""
    return render(settings.get("template") or DEFAULT_TEMPLATE, values)