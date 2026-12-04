"""
Image host uploaders for Media Describer.

app.py hands every site script an `upload_image(path, log=None) -> url` object in
settings["upload_image"]. It tries ImgBB first and falls back to the next host
(in PRIORITY order) whenever one fails or has no key.
To add another host: add an entry to HOSTS, an _upload_<id> function, and list it
in PRIORITY.
"""
import base64

# Upload order: the first is the primary host, the others are fallbacks.
PRIORITY = ["imgbb", "freeimage", "imgur"]
DEFAULT_HOST = PRIORITY[0]

HOSTS = {
    "imgbb": {
        "label": "ImgBB",
        "role": "Primary",        # shown in brackets in Settings; change freely
        "key_label": "API key",
        "default_key": "",
        "url": "https://api.imgbb.com/",
        "hint": "Free API key from api.imgbb.com",
    },
    "freeimage": {
        "label": "Freeimage",
        "role": "Fallback",        # shown in brackets in Settings; change freely
        "key_label": "API key",
        "default_key": "6d207e02198a847aa98d0a2a901485a5",
        "url": "https://freeimage.host/api",
        "hint": "Freeimage.host's public key is pre-filled. You can use your own instead.",
    },
    "imgur": {
        "label": "Imgur",
        "role": "Fallback",        # shown in brackets in Settings; change freely
        "key_label": "Client ID",
        "default_key": "",
        "url": "https://api.imgur.com/oauth2/addclient",
        "hint": "Register an app (anonymous usage) and paste its Client ID.",
    },
}


def _requests():
    try:
        import requests
    except ImportError:
        raise RuntimeError("The 'requests' package is missing.\nRun:  pip install requests")
    return requests


def _json(resp):
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _msg(err, status):
    if isinstance(err, dict):
        err = err.get("message") or err.get("error")
    return str(err) if err else f"HTTP {status}"


def _upload_imgbb(requests, key, path, timeout):
    with open(path, "rb") as f:
        data = {"key": key, "image": base64.b64encode(f.read())}
    r = requests.post("https://api.imgbb.com/1/upload", data=data, timeout=timeout)
    j = _json(r)
    url = (j.get("data") or {}).get("url") if isinstance(j.get("data"), dict) else None
    if r.status_code == 200 and url:
        return url
    raise RuntimeError(_msg(j.get("error"), r.status_code))


def _upload_freeimage(requests, key, path, timeout):
    with open(path, "rb") as f:
        r = requests.post(
            "https://freeimage.host/api/1/upload",
            data={"key": key, "action": "upload", "format": "json"},
            files={"source": f},
            timeout=timeout,
        )
    j = _json(r)
    url = (j.get("image") or {}).get("url") if isinstance(j.get("image"), dict) else None
    if r.status_code == 200 and url:
        return url
    raise RuntimeError(_msg(j.get("error"), r.status_code))


def _upload_imgur(requests, key, path, timeout):
    with open(path, "rb") as f:
        r = requests.post(
            "https://api.imgur.com/3/image",
            headers={"Authorization": f"Client-ID {key}"},
            files={"image": f},
            timeout=timeout,
        )
    j = _json(r)
    d = j.get("data") if isinstance(j.get("data"), dict) else {}
    if r.status_code == 200 and d.get("link"):
        return d["link"]
    raise RuntimeError(_msg(d.get("error"), r.status_code))


_UPLOADERS = {
    "imgbb": _upload_imgbb,
    "freeimage": _upload_freeimage,
    "imgur": _upload_imgur,
}


def upload(host, key, path, timeout=20):
    """Upload one image file and return its direct URL. Raises RuntimeError on failure."""
    if host not in HOSTS:
        raise RuntimeError(f"Unknown image host: {host}")
    label = HOSTS[host]["label"]
    key = (key or "").strip()
    if not key:
        raise RuntimeError(f"No {HOSTS[host]['key_label']} set for {label}. Enter it in the app.")
    requests = _requests()
    try:
        return _UPLOADERS[host](requests, key, path, timeout)
    except RuntimeError as exc:
        raise RuntimeError(f"{label}: {exc}") from None
    except requests.RequestException as exc:
        raise RuntimeError(f"{label}: network error ({exc.__class__.__name__})") from None
    except OSError as exc:
        raise RuntimeError(f"{label}: could not read the screenshot ({exc})") from None


class UploadChain:
    """Primary host first, then fallbacks.

    Hosts without a key are skipped. A host that fails is not retried for the rest
    of this chain's life (one chain is created per Generate run).
    """

    def __init__(self, keys, timeout=10):
        self.keys = {h: (keys.get(h) or "").strip() for h in PRIORITY}
        self.timeout = timeout
        self.failed = {}          # host id -> error text
        self.last_host = ""       # label of the host that served the last upload

    def configured(self):
        return [h for h in PRIORITY if self.keys[h]]

    def __call__(self, path, log=None):
        configured = self.configured()
        if not configured:
            raise RuntimeError("No image host key is set.\nOpen Settings and add at least one key.")
        todo = [h for h in configured if h not in self.failed]
        for n, host in enumerate(todo):
            try:
                url = upload(host, self.keys[host], path, self.timeout)
                self.last_host = HOSTS[host]["label"]
                return url
            except RuntimeError as exc:
                self.failed[host] = str(exc)
                if log and n + 1 < len(todo):
                    log(f"{exc} - trying {HOSTS[todo[n + 1]]['label']}...")
        raise RuntimeError("All image hosts failed:\n" + "\n".join(self.failed.values()))
