"""Settings, all from environment variables. See .env.example."""
import os
from pathlib import Path


def _secret(name):
    if path := os.environ.get(name + "_FILE"):
        return Path(path).read_text().strip()
    return os.environ.get(name, "")


def _cameras(text):
    """'Garage 1=http://192.168.0.70, Garage 2=http://192.168.0.71' -> {name: url}"""
    out = {}
    for part in filter(None, (p.strip() for p in text.split(","))):
        name, sep, url = part.partition("=")
        if not sep or not url.strip().startswith("http"):
            raise SystemExit(f"CAMERAS entry '{part}' should look like 'Garage 1=http://192.168.0.70'")
        out[name.strip()] = url.strip().rstrip("/")
    return out


def _pairs(text):
    """'a=b, c=d' -> {'a': 'b', 'c': 'd'}"""
    pairs = (p.partition("=") for p in text.split(",") if "=" in p)
    return {a.strip(): b.strip() for a, _, b in pairs if a.strip() and b.strip()}


CAMERAS = _cameras(os.environ.get("CAMERAS", ""))
# Names for the page only. The name in CAMERAS is the key in the database, so changing that starts the camera over.
CAMERA_LABELS = _pairs(os.environ.get("CAMERA_LABELS", ""))
CAMERA_USER = os.environ.get("CAMERA_USER", "admin")
CAMERA_PASSWORD = _secret("CAMERA_PASSWORD")
TRACK = os.environ.get("CAMERA_TRACK", "101")
EVENT = os.environ.get("CAMERA_EVENT", "VMD")

DATA = Path(os.environ.get("DATA_DIR", "/data"))
MODEL = os.environ.get("MODEL_DIR", "/models/speciesnet")
PORT = int(os.environ.get("PORT", "8080"))
LOGIN_PORT = int(os.environ.get("LOGIN_PORT", "8081"))  # the only port to put on the internet, see README
OWNER_PASSWORD = _secret("OWNER_PASSWORD")
FAMILY_PASSWORD = _secret("FAMILY_PASSWORD")

BACKFILL_DAYS = int(os.environ.get("BACKFILL_DAYS", "365"))
POLL_SECONDS = float(os.environ.get("POLL_MINUTES", "2")) * 60
MIN_CONFIDENCE = float(os.environ.get("MIN_CONFIDENCE", "0.5"))
SPECIES_NAMES = {a.lower(): b.lower() for a, b in _pairs(os.environ.get("SPECIES_NAMES", "")).items()}
MAX_CROPS = int(os.environ.get("MAX_CROPS", "12"))
THREADS = int(os.environ.get("THREADS", "0"))
KEEP_CLIPS = os.environ.get("KEEP_CLIPS", "animals").lower()  # animals | all
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "30"))  # only for non-animal clips when KEEP_CLIPS=all
MIN_FREE_GB = float(os.environ.get("MIN_FREE_GB", "5"))
CACHE_GB = float(os.environ.get("CACHE_GB", "2"))
