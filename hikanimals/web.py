"""The web page: browse events, watch clips."""
import asyncio
import tempfile
import threading
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import auth, config, live, motion, store
from .camera import Camera, CameraError, LoginRefused

PAGE = 60
SEEN = 0.6  # person or vehicle score that counts in the filters
ANIMAL, NAME = "(animal=1 OR named IS NOT NULL)", "COALESCE(named,species)"  # a name picked by hand wins over the model
KINDS = {"animals": f"{ANIMAL} AND wrong=0", "people": f"person_conf>={SEEN}", "vehicles": f"vehicle_conf>={SEEN}",
         "wrong": "wrong=1", "all": "1=1"}
# What family may see: animals, and nobody walking past in the same clip.
FAMILY = f"status='done' AND {ANIMAL} AND wrong=0 AND COALESCE(person_conf,0)<{SEEN}"
fetching = defaultdict(threading.Lock)
turns = asyncio.Semaphore(4)  # copying from a camera is slow; keep it from blocking the rest of the page


def _family(request):
    """Set by auth.Gate. Anything but the owner gets the family view."""
    return request.scope.get("role") != "owner"


def _allowed(request):
    """The clips this visitor may see, as SQL."""
    if not _family(request):
        return "1=1"
    if request.scope.get("role") == "family":
        return FAMILY
    ids = (request.scope.get("share") or ([], 0))[0]  # a shared link: these clips, as long as family may see them
    return f"{FAMILY} AND id IN ({','.join(str(int(i)) for i in ids)})"


def _rows(sql, args=()):
    with store.db() as con:
        return [dict(r) for r in con.execute(sql, args)]


def _label(camera):
    return config.CAMERA_LABELS.get(camera, camera)


def _is_animal(e):
    return bool(e["animal"] or e["named"])


def _public(e):
    return {"id": e["id"], "camera": _label(e["camera"]), "start": e["start_local"], "seconds": e["end_ts"] - e["start_ts"],
            "animal": _is_animal(e), "species": e["named"] or e["species"], "score": None if e["named"] else e["species_score"], "named": bool(e["named"]), "conf": e["animal_conf"],
            "person": (e["person_conf"] or 0) >= SEEN, "vehicle": (e["vehicle_conf"] or 0) >= SEEN,
            "still": bool(e["still"]), "saved": bool(e["clip"]), "wrong": bool(e["wrong"])}


def _filters(request):
    q = request.query_params
    where, args = ["status='done'", _allowed(request), KINDS.get(q.get("kind", "animals"), KINDS["animals"])], []
    for key, column in (("camera", "camera"), ("species", NAME)):
        if q.get(key):
            where.append(f"{column}=?")
            args.append(q[key])
    if q.get("day"):
        where.append("substr(start_local,1,10)=?")
        args.append(q["day"])
    for key, sign in (("since", ">="), ("until", "<=")):  # days, both included
        if q.get(key):
            where.append(f"substr(start_local,1,10){sign}?")
            args.append(q[key])
    return where, args


def events(request):
    q = request.query_params
    where, args = _filters(request)
    if q.get("from"):  # start at this day and go back in time
        where.append("substr(start_local,1,10)<=?")
        args.append(q["from"])
    if q.get("before", "").count(":") == 1:
        ts, last = q["before"].split(":")
        if ts.isdigit() and last.isdigit():
            where.append("(start_ts<? OR start_ts=? AND id<?)")
            args += [int(ts), int(ts), int(last)]
    rows = _rows(f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY start_ts DESC, id DESC LIMIT {PAGE + 1}", args)
    more = len(rows) > PAGE
    rows = rows[:PAGE]
    return JSONResponse({"events": [_public(e) for e in rows], "more": more,
                         "last": f"{rows[-1]['start_ts']}:{rows[-1]['id']}" if rows else None})


def days(request):
    """Every day with matching clips, newest first, for the jump bar."""
    where, args = _filters(request)
    out = {}
    for r in _rows(f"SELECT substr(start_local,1,10) day, {NAME} name, COUNT(*) n FROM events WHERE {' AND '.join(where)} "
                   "GROUP BY day, name ORDER BY day DESC, n DESC, name", args):
        d = out.setdefault(r["day"], {"day": r["day"], "clips": 0, "species": []})
        d["clips"] += r["n"]
        if r["name"]:
            d["species"].append(r["name"])
    return JSONResponse({"days": list(out.values())})


def status(request):
    if _family(request):  # no camera messages: they can name addresses on the home network
        n = {r["camera"]: r["n"] for r in _rows(f"SELECT camera, COUNT(*) n FROM events WHERE {FAMILY} GROUP BY camera")}
        species = _rows(f"SELECT {NAME} name, COUNT(*) n FROM events WHERE {FAMILY} GROUP BY name ORDER BY n DESC")
        return JSONResponse({"cameras": [{"name": c, "label": _label(c), "ok": True, "animals": n.get(c, 0)} for c in config.CAMERAS],
                             "species": species})
    counts = _rows(f"SELECT camera, SUM(status='done') done, SUM(status IN ('pending','working')) waiting, SUM(status='failed') failed, "
                   f"SUM({ANIMAL} AND wrong=0) animals, MIN(CASE WHEN status='done' THEN start_local END) back_to FROM events GROUP BY camera")
    notes = {r["name"]: r for r in _rows("SELECT * FROM cameras")}
    by = {r["camera"]: r for r in counts}
    cams = []
    for name in config.CAMERAS:
        r, n = by.get(name, {}), notes.get(name)
        cams.append({"name": name, "label": _label(name), "ok": bool(n["ok"]) if n else True, "message": n["message"] if n else "starting",
                     **{k: r.get(k) or 0 for k in ("done", "waiting", "failed", "animals")}, "back_to": r.get("back_to")})
    species = _rows(f"SELECT {NAME} name, COUNT(*) n FROM events WHERE status='done' AND {ANIMAL} AND wrong=0 GROUP BY name ORDER BY n DESC")
    return JSONResponse({"cameras": cams, "species": species})


def _event(request):
    rows = _rows(f"SELECT * FROM events WHERE id=? AND {_allowed(request)}", (request.path_params["id"],))
    return rows[0] if rows else None


def still(request):
    e = _event(request)
    if not e or not e["still"] or not (config.DATA / e["still"]).exists():
        return JSONResponse({"error": "no picture"}, 404)
    return FileResponse(config.DATA / e["still"], headers={"Cache-Control": "private, max-age=86400"})


def _clip_path(e):
    if e["clip"] and (config.DATA / e["clip"]).exists():
        return config.DATA / e["clip"]
    return config.DATA / "cache" / f"{e['id']}.mp4"


def _small_path(e):
    """Small copies of saved animal clips are kept; the rest share the cache."""
    return config.DATA / "small" / f"{e['id']}.mp4" if _is_animal(e) and e["clip"] else config.DATA / "cache" / f"{e['id']}-small.mp4"


def _wanted(request, e):
    return _small_path(e) if request.query_params.get("small") == "1" else _clip_path(e)


def clip(request):
    e = _event(request)
    path = _wanted(request, e) if e else None
    if not path or not path.exists():
        return JSONResponse({"error": "clip not here yet"}, 404)
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private"})


def _fetch(e, small):
    with fetching[e["id"]]:
        path = _small_path(e) if small else _clip_path(e)
        if path.exists():
            path.touch()  # keeps recently watched clips in the cache
            return
        if not _clip_path(e).exists():
            _copy(e, _clip_path(e))
        if small:
            motion.to_small(_clip_path(e), path)
        kept = 0
        for f in sorted((config.DATA / "cache").glob("*.mp4"), key=lambda f: -f.stat().st_mtime):
            kept += f.stat().st_size
            if kept > config.CACHE_GB * 1e9 and f != path:
                f.unlink(missing_ok=True)


def _copy(e, path):
    """Copy a clip from the camera."""
    if e["camera"] not in config.CAMERAS:
        raise CameraError("this camera is no longer configured")
    note = _rows("SELECT * FROM cameras WHERE name=?", (e["camera"],))
    if note and not note[0]["ok"] and "refused the login" in note[0]["message"]:
        raise CameraError(note[0]["message"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as t:
        raw = Path(t) / "clip.mpg"
        try:
            Camera(e["camera"], config.CAMERAS[e["camera"]]).download(e["uri"], raw)
        except LoginRefused as x:
            store.note(e["camera"], str(x), ok=False)
            raise
        motion.to_mp4(raw, path)


async def fetch(request):
    """Make sure the clip is on disk, copying it from the camera if it was not kept."""
    e = await run_in_threadpool(_event, request)
    if not e:
        return JSONResponse({"error": "no such event"}, 404)
    try:
        if _wanted(request, e).exists():
            return JSONResponse({"ok": True})
        async with turns:
            if await request.is_disconnected():  # moved on to another clip while waiting
                return JSONResponse({"error": "no longer wanted"}, 499)
            await run_in_threadpool(_fetch, e, request.query_params.get("small") == "1")
    except (CameraError, motion.ClipError, OSError) as x:
        return JSONResponse({"error": "it could not be copied from the camera" if _family(request) else str(x)}, 502)
    return JSONResponse({"ok": True})


def mark(request):
    """Flag a detection as wrong, or take the flag back."""
    if _family(request):
        return JSONResponse({"error": "not allowed"}, 403)
    wrong = 1 if request.query_params.get("wrong") == "1" else 0
    with store.db() as con:
        con.execute("UPDATE events SET wrong=? WHERE id=?", (wrong, request.path_params["id"]))
    return JSONResponse({"ok": True})


def name(request):
    """Set the animal's name by hand. An empty name goes back to what the model said."""
    if _family(request):
        return JSONResponse({"error": "not allowed"}, 403)
    e = _event(request)
    if not e or e["status"] != "done":
        return JSONResponse({"error": "no such event"}, 404)
    wanted = " ".join(request.query_params.get("name", "").split()).lower()  # the model's names are lower case too
    if len(wanted) > 40:
        return JSONResponse({"error": "that name is too long"}, 400)
    with fetching[e["id"]]:
        kept, cached = e["clip"], config.DATA / "cache" / f"{e['id']}.mp4"
        if wanted and not kept and cached.exists():  # keep it like any other animal clip
            kept = f"clips/named/{e['id']}.mp4"
            (config.DATA / kept).parent.mkdir(parents=True, exist_ok=True)
            cached.rename(config.DATA / kept)
        with store.db() as con:
            con.execute("UPDATE events SET named=?, clip=?, wrong=CASE WHEN ? THEN 0 ELSE wrong END WHERE id=?",
                        (wanted or None, kept, bool(wanted), e["id"]))
    return JSONResponse(_public(_event(request)))


def share(request):
    """Make a link to these clips for someone without a password, or end the links to them."""
    if not request.scope.get("signed_in"):
        return JSONResponse({"error": "open the page through its public address to share clips"}, 403)
    asked = {int(i) for i in request.query_params.get("ids", "").split(",") if i.isascii() and i.isdigit() and len(i) < 12}
    if not 0 < len(asked) <= 200:
        return JSONResponse({"error": "choose between 1 and 200 clips"}, 400)
    if request.url.path.endswith("/unshare"):
        store.unshare(asked)
        return JSONResponse({"ok": True})
    # Even the owner shares only what family may see, so nobody walking past ends up in a link.
    ids = [r["id"] for r in _rows(f"SELECT id FROM events WHERE {FAMILY} AND id IN ({','.join(map(str, asked))})")]
    if not ids:
        return JSONResponse({"error": "these clips can't be shared"}, 400)
    token, expires = store.share(ids)
    return JSONResponse({"path": f"s/{token}/", "expires": expires, "clips": len(ids), "left_out": len(asked) - len(ids)})


LIVE_TYPES = {".m3u8": "application/vnd.apple.mpegurl", ".mp4": "video/mp4", ".m4s": "video/iso.segment"}


def _at_home(request):
    return not _family(request) and not request.scope.get("signed_in")


async def live_page(request):
    if not _at_home(request):
        return JSONResponse({"error": "not allowed"}, 403)
    return FileResponse(Path(__file__).parent / "static" / "live.html", headers={"Cache-Control": "no-cache"})


def live_video(request):
    """Live pictures, on the home port only: never through a login or a shared link."""
    if not _at_home(request):
        return JSONResponse({"error": "not allowed"}, 403)
    cameras, n = list(config.CAMERAS), request.path_params["n"]
    if n >= len(cameras):
        return JSONResponse({"error": "no such camera"}, 404)
    try:
        path = live.get(cameras[n], request.path_params["file"])
        body = path.read_bytes() if path else None
    except live.LiveError as x:
        return JSONResponse({"error": str(x)}, 502)
    except FileNotFoundError:  # old pieces are deleted all the time
        body = None
    if body is None:
        return JSONResponse({"error": "not here"}, 404)
    return Response(body, media_type=LIVE_TYPES[path.suffix], headers={"Cache-Control": "no-store"})


async def home(request):
    page = (Path(__file__).parent / "static" / "index.html").read_text()
    if _family(request):
        page = page.replace("<html ", "<html data-family ", 1)
    if request.scope.get("share"):
        page = page.replace("<html ", f"<html data-shared={request.scope['share'][1]} ", 1)
    if request.scope.get("signed_in"):
        page = page.replace("<html ", "<html data-login ", 1)
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


ICONS = {"/icon.svg": "image/svg+xml", "/icon-180.png": "image/png", "/icon-512.png": "image/png", "/site.webmanifest": "application/manifest+json"}


async def icon(request):
    path = request.scope["path"]
    return FileResponse(Path(__file__).parent / "static" / path[1:], media_type=ICONS[path], headers={"Cache-Control": "max-age=86400"})


async def healthz(request):
    return JSONResponse({"ok": True})


@asynccontextmanager
async def lifespan(app):
    yield
    live.stop_all()


app = auth.Gate(Starlette(lifespan=lifespan, routes=[
    Route("/login", auth.login, methods=["GET", "POST"]),
    Route("/logout", auth.logout, methods=["POST"]),
    Route("/", home),
    Route("/healthz", healthz),
    *(Route(p, icon) for p in ICONS),
    Route("/api/events", events),
    Route("/api/days", days),
    Route("/api/status", status),
    Route("/api/events/{id:int}/still", still),
    Route("/api/events/{id:int}/clip", clip),
    Route("/api/events/{id:int}/fetch", fetch, methods=["POST"]),
    Route("/api/events/{id:int}/mark", mark, methods=["POST"]),
    Route("/api/events/{id:int}/name", name, methods=["POST"]),
    Route("/live", live_page),
    Route("/api/live/{n:int}/{file}", live_video),
    Route("/api/share", share, methods=["POST"]),
    Route("/api/unshare", share, methods=["POST"]),
]))
