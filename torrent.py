"""
Create .torrent files (BitTorrent v1) - pure Python, no extra packages.

Used by the app's "Torrent" window. Everything here is independent of the user
interface, so it can also be run and tested on its own.
"""
import hashlib
import os
import time
from collections import namedtuple

KIB = 1024
MIB = 1024 * KIB
PIECE_SIZES = [16 * KIB, 32 * KIB, 64 * KIB, 128 * KIB, 256 * KIB, 512 * KIB,
               1 * MIB, 2 * MIB, 4 * MIB, 8 * MIB, 16 * MIB, 32 * MIB, 64 * MIB]
AUTO = 0                      # "choose the piece size for me"
_READ_CHUNK = 1 * MIB
_URL_PREFIXES = ("http://", "https://", "udp://", "ws://", "wss://")

Scan = namedtuple("Scan", "name files total single")          # files: [(full path, [name parts], size)]
Result = namedtuple("Result", "data info_hash piece_size pieces total name files")


class TorrentError(Exception):
    """Something the user can fix (bad path, empty folder, unreadable file...)."""


class Cancelled(Exception):
    """The user stopped the job."""


# ------------------------------------------------------------------ bencoding
def bencode(value):
    out = bytearray()
    _enc(value, out)
    return bytes(out)


def _enc(v, out):
    if isinstance(v, bool):
        raise TypeError("bool is not bencodable")
    if isinstance(v, int):
        out += b"i%de" % v
    elif isinstance(v, (bytes, bytearray)):
        out += b"%d:" % len(v)
        out += v
    elif isinstance(v, str):
        raw = v.encode("utf-8")
        out += b"%d:" % len(raw)
        out += raw
    elif isinstance(v, (list, tuple)):
        out += b"l"
        for item in v:
            _enc(item, out)
        out += b"e"
    elif isinstance(v, dict):
        out += b"d"
        keyed = sorted(((k.encode("utf-8") if isinstance(k, str) else bytes(k)), x) for k, x in v.items())
        for k, x in keyed:
            _enc(k, out)
            _enc(x, out)
        out += b"e"
    else:
        raise TypeError(f"cannot bencode {type(v).__name__}")


def bdecode(data):
    """Strict decoder (strings come back as bytes). Used to check files and in tests."""
    value, end = _dec(data, 0)
    if end != len(data):
        raise ValueError("extra data after the torrent")
    return value


def _dec(data, i):
    c = data[i:i + 1]
    if c == b"i":
        end = data.index(b"e", i)
        return int(data[i + 1:end]), end + 1
    if c == b"l":
        i += 1
        items = []
        while data[i:i + 1] != b"e":
            item, i = _dec(data, i)
            items.append(item)
        return items, i + 1
    if c == b"d":
        i += 1
        result = {}
        while data[i:i + 1] != b"e":
            key, i = _dec(data, i)
            result[key], i = _dec(data, i)
        return result, i + 1
    if c.isdigit():
        colon = data.index(b":", i)
        length = int(data[i:colon])
        start = colon + 1
        return data[start:start + length], start + length
    raise ValueError("not a valid torrent")


# ---------------------------------------------------------------- helpers
def format_size(n):
    """16 KiB, 4 MiB ... for piece sizes."""
    return f"{n // MIB} MiB" if n >= MIB else f"{n // KIB} KiB"


def human_bytes(n):
    value = float(n)
    for unit in ("bytes", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)} bytes" if unit == "bytes" else f"{value:.2f} {unit}"
        value /= 1024


def auto_piece_size(total):
    """About 2000 pieces, from 16 KiB up to 16 MiB (a power of two)."""
    target = max(total // 2048, 1)
    for size in PIECE_SIZES:
        if size >= target or size >= 16 * MIB:
            return size
    return PIECE_SIZES[-1]


def piece_count(total, piece_size):
    return -(-total // piece_size)


def parse_trackers(text):
    """One URL per line; a blank line starts a new tier (backup group)."""
    tiers, current = [], []
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            current.append(line)
        elif current:
            tiers.append(current)
            current = []
    if current:
        tiers.append(current)
    return tiers


def parse_urls(text):
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def invalid_urls(urls):
    """Lines that do not look like a tracker / web seed address."""
    flat = [u for tier in urls for u in tier] if urls and isinstance(urls[0], list) else list(urls)
    return [u for u in flat if not u.lower().startswith(_URL_PREFIXES)]


# ------------------------------------------------------------------ scanning
def scan(source, ignore_dotfiles=True):
    """Look at a file or folder: its torrent name, the files to include and the total size."""
    source = os.path.abspath(source)
    if os.path.isfile(source):
        size = os.path.getsize(source)
        name = os.path.basename(source)
        return Scan(name, [(source, [name], size)], size, True)
    if not os.path.isdir(source):
        raise TorrentError("The file or folder to share does not exist.")

    files = []
    for root, dirs, names in os.walk(source):
        dirs[:] = sorted((d for d in dirs if not (ignore_dotfiles and d.startswith("."))), key=str.lower)
        for n in sorted(names, key=str.lower):
            if ignore_dotfiles and n.startswith("."):
                continue
            full = os.path.join(root, n)
            if not os.path.isfile(full):
                continue
            files.append((full, os.path.relpath(full, source).split(os.sep), os.path.getsize(full)))
    if not files:
        raise TorrentError("The folder has no files to share.")
    name = os.path.basename(source.rstrip("\\/")) or source
    return Scan(name, files, sum(f[2] for f in files), False)


# ------------------------------------------------------------------ creating
def create(source, trackers="", webseeds="", comment="", source_tag="", private=True,
           piece_size=AUTO, ignore_dotfiles=True, created_by="", progress=None, cancel=None):
    """Build a v1 torrent. Returns a Result whose .data are the bytes of the .torrent file.

    progress(done_bytes, total_bytes) is called now and then; cancel is a threading.Event.
    """
    info_scan = scan(source, ignore_dotfiles)
    if info_scan.total <= 0:
        raise TorrentError("The selected file is empty.")
    psize = piece_size or auto_piece_size(info_scan.total)
    if psize not in PIECE_SIZES:
        raise TorrentError("Unsupported piece size.")

    pieces = bytearray()
    digest = hashlib.sha1()
    filled = 0
    done = 0
    last_report = 0.0
    for path, _parts, _size in info_scan.files:
        try:
            handle = open(path, "rb")
        except OSError as exc:
            raise TorrentError(f"Could not read {path}: {exc.strerror or exc}") from None
        with handle:
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                try:
                    chunk = handle.read(min(psize - filled, _READ_CHUNK))
                except OSError as exc:
                    raise TorrentError(f"Could not read {path}: {exc.strerror or exc}") from None
                if not chunk:
                    break
                digest.update(chunk)
                filled += len(chunk)
                done += len(chunk)
                if filled == psize:
                    pieces += digest.digest()
                    digest = hashlib.sha1()
                    filled = 0
                if progress is not None:
                    now = time.monotonic()
                    if now - last_report >= 0.1:
                        last_report = now
                        progress(done, info_scan.total)
    if filled:
        pieces += digest.digest()
    if done != info_scan.total:
        raise TorrentError("A file changed while the torrent was being created. Please try again.")
    if progress is not None:
        progress(done, info_scan.total)

    info = {"name": info_scan.name, "piece length": psize, "pieces": bytes(pieces)}
    if info_scan.single:
        info["length"] = info_scan.total
    else:
        info["files"] = [{"length": size, "path": parts} for _path, parts, size in info_scan.files]
    if private:
        info["private"] = 1
    if source_tag.strip():
        info["source"] = source_tag.strip()

    meta = {"info": info, "creation date": int(time.time())}
    if created_by:
        meta["created by"] = created_by
    if comment.strip():
        meta["comment"] = comment.strip()
    tiers = parse_trackers(trackers) if isinstance(trackers, str) else [list(t) for t in trackers]
    if tiers:
        meta["announce"] = tiers[0][0]
        if sum(len(t) for t in tiers) > 1:
            meta["announce-list"] = tiers
    seeds = parse_urls(webseeds) if isinstance(webseeds, str) else list(webseeds)
    if seeds:
        meta["url-list"] = seeds

    return Result(bencode(meta), hashlib.sha1(bencode(info)).hexdigest(), psize,
                  piece_count(info_scan.total, psize), info_scan.total, info_scan.name,
                  len(info_scan.files))


def write_torrent(path, data):
    with open(path, "wb") as f:
        f.write(data)
