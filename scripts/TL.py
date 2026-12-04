"""TorrentLeech-style description script - plugin for Media Describer."""
import os
import subprocess
import json
import random
import re
import tempfile
import textwrap

NAME = "TorrentLeech"
USES_IMAGE_HOST = True   # this site needs screenshots uploaded
COLLAPSE_BLANK_LINES = True   # empty optional sections (e.g. no subtitles) leave no gap

# The description format. Users can edit it in the app (Format button); this is the
# built-in version that "Reset to default" restores.
DEFAULT_TEMPLATE = '''{general}

{video}

{audio}

{subtitle}

{chapters}

{screenshots}

<center><strong><span style="text-align: center"><span style="color: #C63968">"Being Alone Is More Painful Than Getting Hurt"</span>
<span style="color: #7EC544">"Monkey D. Luffy"</span></span></strong></center>'''

# (name, short description) - shown in the editor's "Insert placeholder" list
PLACEHOLDERS = [
    ("general", "Ready-made GENERAL section"),
    ("video", "Ready-made VIDEO section (empty if none)"),
    ("audio", "Ready-made AUDIO section(s), one per track"),
    ("subtitle", "Ready-made SUBTITLE section (empty if none)"),
    ("chapters", "Ready-made CHAPTERS section"),
    ("filename", "File name"),
    ("container", "Container, e.g. Matroska"),
    ("filesize", "File size"),
    ("duration", "Duration"),
    ("overall_bitrate", "Overall bit rate"),
    ("video_codec", "Video codec"),
    ("resolution", "Resolution, e.g. 1920x1080"),
    ("video_bitrate", "Video bit rate"),
    ("aspect_ratio", "Aspect ratio"),
    ("frame_rate", "Frame rate"),
    ("audio_count", "Number of audio tracks"),
    ("audio_format", "First audio track: format"),
    ("audio_bitrate", "First audio track: bit rate"),
    ("audio_channels", "First audio track: channels"),
    ("audio_language", "First audio track: language"),
    ("subtitle_languages", "Subtitle languages"),
    ("subtitle_format", "Subtitle format"),
    ("has_chapters", "Chapters status (Yes / No)"),
    ("screenshots", "Ready-made SCREENSHOTS section"),
] + [(f"screenshot_{n}", f"Link of screenshot {n} only") for n in range(1, 11)]
FIELD_NAMES = [name for name, _ in PLACEHOLDERS]

# --- LANGUAGE CODE MAP (ISO 639-1 / 639-2 / BCP-47 fallback) ---
LANG_MAP = {
    "en": "English", "eng": "English",
    "ja": "Japanese", "jpn": "Japanese",
    "ko": "Korean", "kor": "Korean",
    "es": "Spanish", "spa": "Spanish",
    "es-419": "Spanish", "es-es": "Spanish",
    "de": "German", "deu": "German", "ger": "German",
    "fr": "French", "fra": "French", "fre": "French",
    "it": "Italian", "ita": "Italian",
    "pt": "Portuguese", "por": "Portuguese",
    "pt-br": "Portuguese", "pt-pt": "Portuguese",
    "ru": "Russian", "rus": "Russian",
    "hi": "Hindi", "hin": "Hindi",
    "bn": "Bengali", "ben": "Bengali",
    "ar": "Arabic", "ara": "Arabic",
    "bg": "Bulgarian", "bul": "Bulgarian",
    "cs": "Czech", "ces": "Czech", "cze": "Czech",
    "da": "Danish", "dan": "Danish",
    "el": "Greek", "ell": "Greek", "gre": "Greek",
    "fi": "Finnish", "fin": "Finnish",
    "fil": "Filipino", "tl": "Tagalog",
    "he": "Hebrew", "heb": "Hebrew",
    "hr": "Croatian", "hrv": "Croatian",
    "hu": "Hungarian", "hun": "Hungarian",
    "id": "Indonesian", "ind": "Indonesian",
    "ms": "Malay", "msa": "Malay", "may": "Malay",
    "nl": "Dutch", "nld": "Dutch", "dut": "Dutch",
    "no": "Norwegian", "nor": "Norwegian", "nb": "Norwegian Bokmål",
    "pl": "Polish", "pol": "Polish",
    "ro": "Romanian", "ron": "Romanian", "rum": "Romanian",
    "sv": "Swedish", "swe": "Swedish",
    "th": "Thai", "tha": "Thai",
    "tr": "Turkish", "tur": "Turkish",
    "uk": "Ukrainian", "ukr": "Ukrainian",
    "vi": "Vietnamese", "vie": "Vietnamese",
    "zh": "Chinese", "zho": "Chinese", "chi": "Chinese",
    "zh-hans": "Chinese (Simplified)", "zh-hant": "Chinese (Traditional)",
    "zh-cn": "Chinese (Simplified)", "zh-tw": "Chinese (Traditional)"
}

def resolve_language(track):
    """Resolves language code to clean human-readable name without regional tags like (US)."""
    raw_code = (track.get("Language") or "").strip().lower()
    if raw_code in LANG_MAP:
        return LANG_MAP[raw_code]

    base_code = raw_code.split("-")[0]
    if base_code in LANG_MAP:
        return LANG_MAP[base_code]

    lang_full = track.get("Language_String") or track.get("Language_String1")
    if lang_full and not re.match(r'^[a-z]{2,3}(-[a-z0-9]+)?$', lang_full.strip(), re.I):
        cleaned = lang_full.strip()
        # Keep Simplified / Traditional qualifiers for Chinese, strip country/region tags like (US), (JP)
        if not re.search(r'\((Simplified|Traditional)\)', cleaned, re.I):
            cleaned = re.sub(r'\s*\([^)]*\)', '', cleaned).strip()
        return cleaned

    return raw_code.capitalize() if raw_code else "Unknown"

def extract_chapter_names(menus):
    """Extracts ordered chapter names from MediaInfo Menu track(s)."""
    names = []
    for menu in menus:
        extra = menu.get("extra")
        if not isinstance(extra, dict):
            continue
        for key, val in extra.items():
            # MediaInfo JSON encodes chapter timestamps as keys like "_00_00_00_000"
            if re.match(r'^_\d{2}_\d{2}_\d{2}_\d{3}$', key) and isinstance(val, str):
                # Strip optional language prefix such as "en:" or "eng:"
                title = re.sub(r'^[a-z]{2,3}(?:-[a-z0-9]+)?\s*:\s*', '', val.strip(), flags=re.I).strip()
                if title:
                    names.append(title)
        if names:
            break
    return names

def format_pad(label, value, dot_count=11):
    """Pads with a fixed number of dots after the label to match the target layout."""
    dots = "." * max(1, dot_count)
    return f"{label}{dots}: {value}"

def format_bytes(byte_val):
    try:
        n = float(byte_val)
        for unit in ['Bytes', 'KiB', 'MiB', 'GiB', 'TiB']:
            if n < 1024.0:
                return f"{n:.2f} {unit}"
            n /= 1024.0
        return f"{n:.2f} PiB"
    except (ValueError, TypeError):
        return str(byte_val)

def format_bitrate(br_val):
    try:
        val = float(br_val)
        kbps = int(round(val / 1000))
        return f"{kbps:,}".replace(",", " ") + " kb/s"
    except (ValueError, TypeError):
        return str(br_val)

def clean_duration(raw_dur, raw_sec_fallback=0):
    """Strips milliseconds like '872 ms' and retains only h / min / s."""
    if raw_dur:
        cleaned = re.sub(r'\b\d+\s*ms\b', '', str(raw_dur), flags=re.I).strip()
        cleaned = re.sub(r'\s{2,}', ' ', cleaned)
        if cleaned:
            return cleaned

    try:
        total_sec = int(float(raw_sec_fallback))
        h = total_sec // 3600
        m = (total_sec % 3600) // 60
        s = total_sec % 60
        parts = []
        if h > 0:
            parts.append(f"{h} h")
        if m > 0 or h > 0:
            parts.append(f"{m} min")
        parts.append(f"{s} s")
        return " ".join(parts)
    except (ValueError, TypeError):
        return ""

def get_startupinfo():
    if os.name == 'nt':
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
                             errors="replace", startupinfo=get_startupinfo())
        return float(res.stdout.strip()) if res.returncode == 0 and res.stdout else None
    except (ValueError, TypeError):
        return None

def take_screenshots(ffmpeg, media_path, duration, upload, log, ext="png", out_args=("-pix_fmt", "rgb24"),
                     count=3, pick=None):
    """Capture `count` frames at random moments in order, upload them (primary host first,
    then fallbacks), and return their links."""
    times = pick(duration, count) if callable(pick) else [
        duration * (0.1 + 0.7 * (k + 0.5) / count) for k in range(count)]
    step = 75.0 / count
    urls = []
    last_error = ""
    with tempfile.TemporaryDirectory() as tmp:
        for i, ts in enumerate(times):
            base = int(15 + i * step)
            log(f"Screenshot {i + 1}/{count}: capturing...", base)
            temp_img = os.path.join(tmp, f"ss_{i}.{ext}")
            cmd = [ffmpeg, "-y", "-ss", str(ts), "-i", media_path,
                   "-frames:v", "1", *out_args, temp_img]
            subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL,
                           startupinfo=get_startupinfo())

            if not os.path.isfile(temp_img):
                last_error = "ffmpeg could not capture a frame"
                log(f"Screenshot {i + 1}/{count}: capture failed", int(base + step))
                continue

            log(f"Screenshot {i + 1}/{count}: uploading...", int(base + step * 0.4))
            try:
                urls.append(upload(temp_img, log))
                host = getattr(upload, "last_host", "")
                log(f"Screenshot {i + 1}/{count}: uploaded" + (f" ({host})" if host else ""), int(base + step))
            except RuntimeError as exc:
                last_error = str(exc)
                log(f"Screenshot {i + 1}/{count}: upload failed", int(base + step))

    if not urls:
        raise RuntimeError(f"No screenshots could be uploaded.\n{last_error}")
    return urls

def collect_values(file_path, mediainfo_path):
    """Read the file with MediaInfo and return {placeholder: text} for the template."""
    cmd = [mediainfo_path, "--Full", "--Output=JSON", file_path]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        startupinfo=get_startupinfo()
    )

    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError("MediaInfo returned no data for this file.")

    data = json.loads(res.stdout)
    tracks = data.get("media", {}).get("track", [])

    general = next((t for t in tracks if t.get("@type") == "General"), {})
    video = next((t for t in tracks if t.get("@type") == "Video"), {})
    audios = [t for t in tracks if t.get("@type") == "Audio"]
    texts = [t for t in tracks if t.get("@type") == "Text"]
    menus = [t for t in tracks if t.get("@type") == "Menu"]

    values = {name: "" for name in FIELD_NAMES}
    audio_blocks = []

    # --- GENERAL ---
    clean_filename = os.path.basename(file_path)
    file_size = general.get("FileSize_String") or format_bytes(general.get("FileSize", ""))

    raw_dur_str = general.get("Duration_String") or general.get("Duration_String1")
    duration = clean_duration(raw_dur_str, general.get("Duration", 0))

    container = general.get("Format", "")

    ov_br = general.get("OverallBitRate_String") or format_bitrate(general.get("OverallBitRate", ""))

    general_lines = [
        '<span style="color: #7EC544">GENERAL</span>',
        format_pad("File name", clean_filename, 11),
        format_pad("Container", container, 11),
        format_pad("File size", file_size, 11),
        format_pad("Duration", duration, 11),
        format_pad("Overall bit rate", ov_br, 2)
    ]
    values.update(filename=clean_filename, container=container, filesize=file_size,
                  duration=duration, overall_bitrate=ov_br)
    values["general"] = "\n".join(general_lines)

    # --- VIDEO ---
    if video:
        v_codec = video.get("Format", "")
        width = video.get("Width", "")
        height = video.get("Height", "")
        resolution = f"{width}x{height}" if width and height else ""

        v_br = video.get("BitRate_String") or format_bitrate(video.get("BitRate", ""))

        dar = video.get("DisplayAspectRatio_String")
        if not dar or ":" not in dar:
            dar = "16:9" if str(video.get("DisplayAspectRatio", "")).startswith(("1.77", "1.78")) else (video.get("DisplayAspectRatio_String") or video.get("DisplayAspectRatio", ""))

        fps_str = video.get("FrameRate_String") or video.get("FrameRate", "")
        if fps_str and "FPS" not in fps_str:
            fps_str = f"{fps_str} FPS"

        video_lines = [
            '<span style="color: #7EC544">VIDEO</span>',
            format_pad("Codec", v_codec, 11),
            format_pad("Resolution", resolution, 6),
            format_pad("Bit rate", v_br, 8),
            format_pad("Aspect ratio", dar, 4),
            format_pad("Frame rate", fps_str, 6)
        ]
        values.update(video_codec=v_codec, resolution=resolution, video_bitrate=v_br,
                      aspect_ratio=dar, frame_rate=fps_str)
        values["video"] = "\n".join(video_lines)

    # --- AUDIO ---
    for i, a in enumerate(audios, start=1):
        fmt = a.get("Format_Commercial_IfAny") or a.get("Format_Commercial") or a.get("Format", "")
        a_br = a.get("BitRate_String") or format_bitrate(a.get("BitRate", ""))
        ch = a.get("Channels_String") or f"{a.get('Channels', '')} channels"
        lang = resolve_language(a)

        audio_lines = [
            f'<span style="color: #7EC544">AUDIO-{i}</span>',
            format_pad("Format", fmt, 5),
            format_pad("Bit rate", a_br, 3),
            format_pad("Channels", ch, 3),
            format_pad("Language", lang, 3)
        ]
        if i == 1:
            values.update(audio_format=fmt, audio_bitrate=a_br, audio_channels=ch, audio_language=lang)
        audio_blocks.append("\n".join(audio_lines))
    values["audio"] = "\n\n".join(audio_blocks)
    values["audio_count"] = str(len(audios))

    # --- SUBTITLE ---
    if texts:
        sub_entries = []
        for t in texts:
            full_name = resolve_language(t)
            if not full_name or full_name == "Unknown":
                continue

            tags = []
            if str(t.get("Default", "")).lower() == "yes":
                tags.append("Default")
            if str(t.get("Forced", "")).lower() == "yes":
                tags.append("Forced")
            title = (t.get("Title") or "").upper()
            if "SDH" in title:
                tags.append("SDH")

            entry = f"{full_name} [{' '.join(tags)}]" if tags else full_name
            if entry not in sub_entries:
                sub_entries.append(entry)

        langs_str = ", ".join(sub_entries) if sub_entries else "None"
        # Prevent wrapping inside a single subtitle entry (e.g. splitting "Japanese [SDH]")
        protected_entries = [e.replace(" ", "\u00A0") for e in sub_entries]
        wrapped_langs = textwrap.fill(
            ", ".join(protected_entries) if protected_entries else "None",
            width=82,
            subsequent_indent=" " * 12,
            break_long_words=False,
            break_on_hyphens=False
        ).replace("\u00A0", " ")

        sub_fmt = texts[0].get("Format", "UTF-8")

        sub_lines = [
            '<span style="color: #7EC544">SUBTITLE</span>',
            format_pad("Subtitles", wrapped_langs, 1),
            format_pad("Format", sub_fmt, 4)
        ]
        values.update(subtitle_languages=langs_str, subtitle_format=sub_fmt)
        values["subtitle"] = "\n".join(sub_lines)

    # --- CHAPTERS ---
    if menus:
        chapter_names = extract_chapter_names(menus)
        if chapter_names:
            chap_raw = f"Yes ({', '.join(chapter_names)})"
            protected_chapters = [c.replace(" ", "\u00A0") for c in chapter_names]
            chap_display = textwrap.fill(
                f"Yes ({', '.join(protected_chapters)})",
                width=82,
                subsequent_indent=" " * 12,
                break_long_words=False,
                break_on_hyphens=False
            ).replace("\u00A0", " ")
        else:
            chap_raw = "Yes"
            chap_display = "Yes"
    else:
        chap_raw = "No"
        chap_display = "No"

    chapters_lines = [
        '<span style="color: #7EC544">CHAPTERS</span>',
        format_pad("Chapters", chap_display, 2)
    ]
    values["has_chapters"] = chap_raw
    values["chapters"] = "\n".join(chapters_lines)

    return values

def generate(media_path, settings, log=None):
    log = log or (lambda *a, **k: None)
    ffmpeg = settings.get("ffmpeg_path")
    ffprobe = settings.get("ffprobe_path")
    mediainfo = settings.get("mediainfo_path")
    upload = settings.get("upload_image")
    render = settings.get("render")

    _require(ffmpeg, "FFmpeg")
    _require(ffprobe, "FFprobe")
    _require(mediainfo, "MediaInfo")
    if not callable(upload):
        raise RuntimeError("No image uploader available. Run this script from Media Describer.")
    if not callable(render):
        raise RuntimeError("No template engine available. Run this script from Media Describer.")

    log("Reading media info...", 5)
    values = collect_values(media_path, mediainfo)

    log("Checking video length...", 10)
    duration = get_video_duration(ffprobe, media_path)
    if not duration or duration <= 0:
        raise RuntimeError("Could not determine video duration.")

    urls = take_screenshots(ffmpeg, media_path, duration, upload, log,
                            ext=settings.get("screenshot_ext") or "png",
                            out_args=settings.get("screenshot_args") or ["-pix_fmt", "rgb24"],
                            count=int(settings.get("screenshot_count") or 3),
                            pick=settings.get("pick_timestamps"))
    values["screenshots"] = "\n".join(
        ['<span style="color: #7EC544">SCREENSHOTS</span>', "<center>"]
        + [f'<img src="{u}">' for u in urls]
        + ["</center>"])
    for n in range(10):
        values[f"screenshot_{n + 1}"] = urls[n] if n < len(urls) else ""

    log("Building description...", 95)
    return render(settings.get("template") or DEFAULT_TEMPLATE, values, collapse=COLLAPSE_BLANK_LINES)
