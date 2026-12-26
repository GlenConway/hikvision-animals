"""Login for the port that faces the internet. The home port needs none.

The password decides the role: the owner sees everything, family sees animal clips only.
"""
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import time
from collections import defaultdict
from urllib.parse import parse_qs

from starlette.datastructures import MutableHeaders
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import config, store

PUBLIC = {"/login", "/icon.svg", "/icon-180.png", "/icon-512.png", "/site.webmanifest"}
SHARED = re.compile(r"/s/([\w-]{20,64})(/.*)?", re.ASCII)  # a link to a few clips, for someone without a password
GUEST = re.compile(r"/|/api/events|/api/events/\d+/(still|clip|fetch)|/icon\.svg|/icon-180\.png|/icon-512\.png|/site\.webmanifest", re.ASCII)
COOKIE = "__Host-wildlife"  # browsers only accept this name over HTTPS, for this exact host
DAYS = 180
TRIES, WINDOW = 5, 15 * 60  # wrong passwords per address
ALL_TRIES, ALL_WINDOW = 100, 3600  # and from everyone together, against guessing from many addresses
log = logging.getLogger("uvicorn.error")
failures = defaultdict(list)  # address -> times; "" holds all of them

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Sign in</title>
<link rel="icon" href="icon.svg?v=2" type="image/svg+xml"><link rel="apple-touch-icon" href="icon-180.png?v=2"><link rel="manifest" href="site.webmanifest?v=2"><meta name="theme-color" content="#2f6b45">
<style>
:root { color-scheme:light dark; --bg:#f3f4f0; --card:#fff; --ink:#1d241f; --line:#8b968d; --accent:#2f6b45; --on:#fff; --bad:#a93a1c }
@media (prefers-color-scheme:dark) { :root { --bg:#141815; --card:#1e2420; --ink:#e8ece6; --line:#6d786f; --accent:#7cc496; --on:#10160f; --bad:#f08a6c } }
* { box-sizing:border-box } body { margin:0; min-height:100vh; display:grid; place-items:center; background:var(--bg); color:var(--ink); font:16px/1.45 system-ui,sans-serif }
form { width:min(340px,calc(100vw - 32px)); background:var(--card); padding:24px; border-radius:11px } h1 { font-size:1.35rem; margin:0 0 16px }
label { display:block; margin-bottom:6px } input, button { width:100%; font:inherit; min-height:46px; padding:8px 12px; border-radius:7px; border:1px solid var(--line); background:transparent; color:inherit }
button { margin-top:14px; background:var(--accent); color:var(--on); border:0; cursor:pointer } p { color:var(--bad); margin:12px 0 0 } :focus-visible { outline:3px solid var(--accent); outline-offset:2px }
</style></head>
<body><form method="post" action="login"><h1>Driveway wildlife</h1>
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required autofocus>
<button>Sign in</button>MESSAGE</form></body></html>"""


ENDED = PAGE.split("<body>")[0].replace("<title>Sign in", "<title>Link ended").replace('href="', 'href="../../') + """<body><form><h1>Driveway wildlife</h1>
This link has expired or is not valid. Ask the person who sent it for a new one.</form></body></html>"""


def passwords():
    return {role: p for role, p in (("owner", config.OWNER_PASSWORD), ("family", config.FAMILY_PASSWORD)) if p}


def check_settings():
    known = passwords()
    if any(len(p) < 10 for p in known.values()):
        raise SystemExit("OWNER_PASSWORD and FAMILY_PASSWORD need at least 10 characters.")
    if len(set(known.values())) < len(known):
        raise SystemExit("OWNER_PASSWORD and FAMILY_PASSWORD must be different.")


def _secret():
    path = config.DATA / "session.key"
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(os.urandom(32))
    except FileExistsError:
        pass
    key = path.read_bytes()
    if len(key) != 32:
        raise RuntimeError(f"{path} is damaged. Delete it and restart; everyone signs in again.")
    return key


def _sign(role, expires):
    # The password is part of the key, so changing it signs out everyone who used it.
    key = hmac.digest(_secret(), passwords()[role].encode(), "sha256")
    return hmac.new(key, f"{role}.{expires}".encode(), "sha256").hexdigest()


def make_token(role):
    expires = int(time.time()) + DAYS * 86400
    return f"{role}.{expires}.{_sign(role, expires)}"


def read_token(token):
    """The role, or None."""
    role, _, rest = (token or "").partition(".")
    expires, _, mark = rest.partition(".")
    if role not in passwords() or not (expires.isascii() and expires.isdigit() and len(expires) < 12) or not mark.isascii():
        return None
    return role if hmac.compare_digest(mark, _sign(role, int(expires))) and int(expires) > time.time() else None


def _address(request):
    """nginx puts the visitor's address in X-Real-IP. An IPv6 home has a whole /64, so that counts as one."""
    text = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
    try:
        ip = ipaddress.ip_address(text.strip())
    except ValueError:
        return "unknown"
    return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if ip.version == 6 else str(ip)


def _blocked(who):
    now = time.time()
    for k in list(failures):
        failures[k] = [t for t in failures[k] if t > now - (WINDOW if k else ALL_WINDOW)]
        if not failures[k]:
            del failures[k]
    return len(failures.get(who, ())) >= TRIES or len(failures.get("", ())) >= ALL_TRIES


def _page(message="", status=200):
    return HTMLResponse(PAGE.replace("MESSAGE", f'<p role="alert">{message}</p>' if message else ""), status, {"Cache-Control": "no-store"})


async def login(request):
    if request.method != "POST":
        return _page()
    if not passwords():
        return _page("No password has been set up yet.", 403)
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > 4096:
            return _page("That is too long.", 413)
    who = _address(request)
    # Nothing below waits, so many requests at once cannot slip past the count.
    if _blocked(who):
        return _page("Too many wrong passwords. Try again in a while.", 429)
    given = hashlib.sha256(parse_qs(body.decode(errors="replace")).get("password", [""])[0].encode()).digest()
    role = None
    for r, p in passwords().items():
        if hmac.compare_digest(given, hashlib.sha256(p.encode()).digest()):
            role = r
    if not role:
        failures[who].append(time.time())
        failures[""].append(time.time())
        log.warning("wrong password from %s", who)
        return _page("That password is not right.", 401)
    failures.pop(who, None)
    log.info("%s signed in from %s", role, who)
    r = RedirectResponse("./", 303, {"Cache-Control": "no-store"})
    r.set_cookie(COOKIE, make_token(role), max_age=DAYS * 86400, path="/", secure=True, httponly=True, samesite="lax")
    return r


def logout(request):
    r = RedirectResponse("login", 303, {"Cache-Control": "no-store"})
    r.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return r


class Gate:
    """Sets scope["role"] for every request. Only the home port gets in without signing in.

    The port is a fact of the connection; nothing the visitor sends can change it.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if (scope.get("server") or (None, None))[1] == config.PORT:
            return await self.app(scope | {"role": "owner", "signed_in": False}, receive, send)

        async def guarded(message):
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                h["X-Frame-Options"] = "DENY"
                h["X-Content-Type-Options"] = "nosniff"
                h["Referrer-Policy"] = "no-referrer"
                h["X-Robots-Tag"] = "noindex"
            await send(message)

        if scope["path"].startswith("/s/"):
            return await self._guest(scope, receive, guarded)
        request = Request(scope)
        role, path = read_token(request.cookies.get(COOKIE)), scope["path"]
        if role or path in PUBLIC:
            return await self.app(scope | {"role": role, "signed_in": True}, receive, guarded)
        answer = RedirectResponse("login", 303, {"Cache-Control": "no-store"}) if path == "/" else JSONResponse({"error": "sign in first"}, 401)
        await answer(scope, receive, guarded)

    async def _guest(self, scope, receive, send):
        """Someone with a shared link. They reach the listed paths only, and web.py gives them the shared clips only."""
        found = SHARED.fullmatch(scope["path"])
        share = await run_in_threadpool(store.shared, found[1]) if found else None
        if not share:
            answer = HTMLResponse(ENDED, 410, {"Cache-Control": "no-store"})
        elif not found[2]:
            answer = RedirectResponse(found[1] + "/", 303, {"Cache-Control": "no-store"})
        elif not GUEST.fullmatch(found[2]):
            answer = JSONResponse({"error": "not part of this link"}, 404)
        else:
            path = found[2]
            return await self.app(scope | {"role": "guest", "signed_in": False, "share": share, "path": path, "raw_path": path.encode()}, receive, send)
        await answer(scope, receive, send)
