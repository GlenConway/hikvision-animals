"""Hikvision ISAPI: list recorded events and download clips."""
import fcntl
import http.client
import re
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

from . import config

SEARCH_LIMIT = 4000  # the camera stops here without saying so


class CameraError(RuntimeError):
    pass


class Unreachable(CameraError):
    """The camera itself is away; says nothing about the clip that was asked for."""


class LoginRefused(CameraError):
    """Never retried: repeated failures lock the account on the camera."""


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "camera"


class _OneLogin(urllib.request.HTTPDigestAuthHandler):
    """The standard handler sends a refused password six times, enough to lock the camera account."""

    def http_error_401(self, req, fp, code, msg, headers):
        if req.has_header("Authorization"):
            return None
        return super().http_error_401(req, fp, code, msg, headers)


class Camera:
    def __init__(self, name, base, user=None, password=None):
        self.name, self.base = name, base
        self.user = user if user is not None else config.CAMERA_USER
        self.password = password if password is not None else config.CAMERA_PASSWORD

    @contextmanager
    def lock(self):
        """One request at a time per camera, across processes: it answers 500 to a second download."""
        path = config.DATA / "locks" / f"{slug(self.name)}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def _open(self, path, body=None, method="GET", timeout=60):
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, self.base, self.user, self.password)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _OneLogin(mgr))
        req = urllib.request.Request(self.base + path, data=body.encode() if body else None, method=method,
                                     headers={"Content-Type": "application/xml"} if body else {})
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise LoginRefused(f"the camera refused the login ({e.code})") from None
            detail = re.sub(r"<[^>]+>|\s+", " ", e.read().decode(errors="replace"))
            raise CameraError(f"camera answered {e.code}: {' '.join(detail.split())[:200]}") from None
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise Unreachable(f"cannot reach the camera: {e}") from None

    def _xml(self, *args, **kw):
        try:
            with self._open(*args, **kw) as r:
                return ET.fromstring(r.read())
        except (ET.ParseError, OSError, http.client.HTTPException) as e:
            raise CameraError(f"unreadable answer from the camera: {e}") from None

    def now(self):
        with self.lock():
            text = self._xml("/ISAPI/System/time").findtext("{*}localTime")
        t = datetime.fromisoformat(text)
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)

    def events(self, start, end):
        """Events between two aware datetimes, oldest first. Splits the span if it hits the camera's limit."""
        found = self._search(start, end)
        if len(found) >= SEARCH_LIMIT and end - start > timedelta(minutes=10):
            middle = start + (end - start) / 2
            merged = {e["start"]: e for e in self.events(start, middle) + self.events(middle, end)}
            return [merged[k] for k in sorted(merged)]
        return found

    def _search(self, start, end):
        a, b = (t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for t in (start, end))
        search_id, found = str(uuid.uuid4()).upper(), []
        while len(found) < SEARCH_LIMIT:
            # "searchResultPostion" is Hikvision's own spelling.
            body = f"""<?xml version="1.0" encoding="utf-8"?>
<CMSearchDescription><searchID>{search_id}</searchID>
<trackList><trackID>{escape(config.TRACK)}</trackID></trackList>
<timeSpanList><timeSpan><startTime>{a}</startTime><endTime>{b}</endTime></timeSpan></timeSpanList>
<maxResults>40</maxResults><searchResultPostion>{len(found)}</searchResultPostion>
<metadataList><metadataDescriptor>//recordType.meta.std-cgi.com/{escape(config.EVENT)}</metadataDescriptor></metadataList>
</CMSearchDescription>"""
            with self.lock():
                root = self._xml("/ISAPI/ContentMgmt/search", body, "POST")
            items = root.findall(".//{*}searchMatchItem")
            for m in items:
                s, e = (m.findtext(".//{*}" + k) for k in ("startTime", "endTime"))
                uri = m.findtext(".//{*}playbackURI")
                if s and e and uri:
                    s, e = (datetime.fromisoformat(t.replace("Z", "+00:00")) for t in (s, e))
                    found.append({"start": s, "end": e, "uri": uri})
            if not items or (root.findtext("{*}responseStatusStrg") or "").upper() != "MORE":
                break
        return found

    def download(self, uri, dest):
        body = ('<?xml version="1.0" encoding="utf-8"?><downloadRequest>'
                f"<playbackURI>{escape(uri)}</playbackURI></downloadRequest>")
        with self.lock():
            try:
                with self._open("/ISAPI/ContentMgmt/download", body, "GET", 120) as r, open(dest, "wb") as f:
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
                    promised = int(r.headers.get("Content-Length") or 0)
            except (OSError, http.client.HTTPException) as e:
                raise CameraError(f"download broke off: {e}") from None
        # Python does not complain when a download stops early.
        if dest.stat().st_size < max(1000, promised):
            raise CameraError("the camera sent only part of the clip")
