import http.server
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from starlette.testclient import TestClient

from hikanimals import auth, camera, config, live, motion, store, web
from hikanimals.detect import name_animal, overlap

HOME, OUTSIDE = f"http://test:{config.PORT}", f"https://test:{config.LOGIN_PORT}"
T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
AST = timezone(timedelta(hours=-4))
NS = 'xmlns="http://www.hikvision.com/ver20/XMLSchema"'


class FakeCamera(http.server.BaseHTTPRequestHandler):
    events = []  # (start, end)
    logins = 0

    def log_message(self, *a):
        pass

    def reply(self, code, body, **headers):
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        auth = self.headers.get("Authorization", "")
        if auth:
            type(self).logins += 1
        if 'username="admin"' not in auth:
            return self.reply(401, b"", WWW_Authenticate='Digest qop="auth", realm="IP Camera", nonce="abc", stale="FALSE"')
        if "search" in self.path:
            pos = int(re.search(r"Postion>(\d+)", body)[1])
            a, b = (datetime.fromisoformat(t.replace("Z", "+00:00")) for t in re.findall(r"Time>([^<]+Z)<", body))
            hits = [e for e in self.events if a <= e[0] < b][:camera.SEARCH_LIMIT]
            items = "".join(f"<searchMatchItem><timeSpan><startTime>{s:%Y-%m-%dT%H:%M:%SZ}</startTime><endTime>{e:%Y-%m-%dT%H:%M:%SZ}</endTime></timeSpan>"
                            f"<playbackURI>rtsp://x/?a=1&amp;name={s:%H%M%S}</playbackURI></searchMatchItem>" for s, e in hits[pos:pos + 40])
            more = "MORE" if pos + 40 < len(hits) else "OK"
            return self.reply(200, f"<CMSearchResult {NS}><responseStatusStrg>{more}</responseStatusStrg><matchList>{items}</matchList></CMSearchResult>".encode())
        self.reply(200, f"<Time {NS}><localTime>2026-12-23T18:03:32-04:00</localTime></Time>".encode())

    do_POST = do_GET


@pytest.fixture
def server():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeCamera)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    FakeCamera.logins = 0
    yield f"http://127.0.0.1:{s.server_port}"
    s.shutdown()


@pytest.fixture(autouse=True)
def fresh_db():
    store.setup()
    with store.db() as con:
        for t in ("events", "scanned", "cameras"):
            con.execute(f"DELETE FROM {t}")


def ev(minute, seconds=20, uri="rtsp://x"):
    s = T0 + timedelta(minutes=minute)
    return {"start": s, "end": s + timedelta(seconds=seconds), "uri": uri}


def test_search_follows_pages_and_splits_at_the_limit(server, monkeypatch):
    monkeypatch.setattr(camera, "SEARCH_LIMIT", 100)
    FakeCamera.events = [(T0 + timedelta(minutes=5 * i), T0 + timedelta(minutes=5 * i, seconds=9)) for i in range(250)]
    found = camera.Camera("g", server, "admin", "x").events(T0, T0 + timedelta(days=1))
    assert [e["start"] for e in found] == [e[0] for e in FakeCamera.events]
    assert "&name=" in found[0]["uri"]


def test_camera_time_keeps_its_offset(server):
    assert camera.Camera("g", server, "admin", "x").now().utcoffset() == timedelta(hours=-4)


def test_refused_login_is_tried_once(server):
    with pytest.raises(camera.LoginRefused):
        camera.Camera("g", server, "wrong", "x").now()
    assert FakeCamera.logins == 1


def test_events_are_stored_once_in_camera_time_and_claimed_newest_first():
    assert store.add_events("Garage 1", [ev(0), ev(10)], AST) == 2
    assert store.add_events("Garage 1", [ev(0), {**ev(10), "start": ev(10)["start"] + timedelta(seconds=2)}], AST) == 0
    assert store.add_events("Garage 2", [ev(0)], AST) == 1
    first = store.claim("Garage 1")
    assert first["start_local"] == "2026-11-30T20:10:00"
    assert store.claim("Garage 1")["start_local"] == "2026-11-30T20:00:00"
    assert store.claim("Garage 1") is None


def test_failed_events_wait_then_give_up():
    store.add_events("Garage 1", [ev(0)], AST)
    for n in range(store.MAX_TRIES):
        with store.db() as con:
            con.execute("UPDATE events SET next_try=0")
        store.fail(store.claim("Garage 1"), "camera busy")
        assert store.claim("Garage 1") is None
    with store.db() as con:
        assert con.execute("SELECT status FROM events").fetchone()[0] == "failed"


def row(event_id):
    with store.db() as con:
        return dict(con.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone())


def test_an_unreachable_camera_does_not_use_up_tries():
    store.add_events("Garage 1", [ev(0)], AST)
    for n in range(50):
        store.release(store.claim("Garage 1")["id"])
    assert store.claim("Garage 1")["tries"] == 0
    with pytest.raises(camera.Unreachable):
        camera.Camera("g", "http://127.0.0.1:1", "admin", "x").now()


def test_an_event_that_grew_is_checked_again():
    store.add_events("Garage 1", [ev(0, 10)], AST)
    first = store.claim("Garage 1")
    store.add_events("Garage 1", [ev(0, 40, "rtsp://longer")], AST)
    store.finish(first, animal=0)  # result of the short version arrives late and is ignored
    again = store.claim("Garage 1")
    assert again["uri"] == "rtsp://longer" and again["end_ts"] - again["start_ts"] == 40


def test_a_clip_cut_short_is_refused(server, tmp_path, monkeypatch):
    def short(self):
        if "Authorization" not in self.headers:
            return self.reply(401, b"", WWW_Authenticate='Digest qop="auth", realm="IP Camera", nonce="abc"')
        self.send_response(200)
        self.send_header("Content-Length", "900000")
        self.end_headers()
        self.wfile.write(b"x" * 5000)
    monkeypatch.setattr(FakeCamera, "do_GET", short)
    with pytest.raises(camera.CameraError, match="part of the clip|broke off"):
        camera.Camera("g", server, "admin", "x").download("rtsp://x", tmp_path / "a")


def label(klass, order, family, genus, species, common):
    return ";".join(["id", klass, order, family, genus, species, common])


def test_names():
    deer = label("mammalia", "cetartiodactyla", "cervidae", "odocoileus", "virginianus", "white-tailed deer")
    mule = label("mammalia", "cetartiodactyla", "cervidae", "odocoileus", "hemionus", "mule deer")
    assert name_animal({deer: .9})[0] == "white-tailed deer"
    assert name_animal({deer: .4, mule: .4})[0] == "deer"
    assert name_animal({label("", "", "", "", "", "blank"): .9, deer: .1})[2] == pytest.approx(.9)
    assert name_animal({label("aves", "a", "b", "c", "d", "robin"): .3, label("aves", "", "", "", "", "bird"): .2})[0] == "bird"


def test_species_that_do_not_live_here_are_renamed(monkeypatch):
    monkeypatch.setattr(config, "SPECIES_NAMES", config._pairs("mule deer = white-tailed deer"))
    deer = label("mammalia", "cetartiodactyla", "cervidae", "odocoileus", "virginianus", "white-tailed deer")
    mule = label("mammalia", "cetartiodactyla", "cervidae", "odocoileus", "hemionus", "mule deer")
    name, score, _ = name_animal({deer: .4, mule: .4})
    assert name == "white-tailed deer" and score == pytest.approx(.8)
    store.add_events("Garage 1", [ev(0), ev(5)], AST)
    with store.db() as con:
        con.execute("UPDATE events SET status='done', animal=1, species=CASE WHEN start_ts%600=0 THEN 'mule deer' ELSE 'cat' END")
    store.setup()
    with store.db() as con:
        assert sorted(r[0] for r in con.execute("SELECT species FROM events WHERE status='done'")) == ["cat", "white-tailed deer"]


def test_camera_labels_only_change_the_page(monkeypatch):
    monkeypatch.setattr(config, "CAMERA_LABELS", {"Garage 1": "Garage left"})
    store.add_events("Garage 1", [ev(0)], AST)
    with store.db() as con:
        con.execute("UPDATE events SET status='done', animal=1, species='cat'")
    c = TestClient(web.app, base_url=HOME)
    assert c.get("/api/events?camera=Garage 1").json()["events"][0]["camera"] == "Garage left"
    cam = c.get("/api/status").json()["cameras"][0]
    assert (cam["name"], cam["label"]) == ("Garage 1", "Garage left")


def test_squirrels_and_merging_names(monkeypatch):
    red = label("mammalia", "rodentia", "sciuridae", "tamiasciurus", "hudsonicus", "american red squirrel")
    grey = label("mammalia", "rodentia", "sciuridae", "sciurus", "carolinensis", "eastern gray squirrel")
    assert name_animal({red: .8})[0] == "red squirrel"
    assert name_animal({red: .4, grey: .4})[0] == "squirrel"
    monkeypatch.setattr(config, "SPECIES_NAMES", {"red squirrel": "squirrel"})
    assert name_animal({red: .8})[0] == "squirrel"
    store.add_events("Garage 1", [ev(0)], AST)
    with store.db() as con:
        con.execute("UPDATE events SET status='done', animal=1, species='squirrel family'")
    store.setup()
    with store.db() as con:
        assert con.execute("SELECT species FROM events").fetchone()[0] == "squirrel"


def test_overlap():
    assert overlap((0, 0, 1, 1), (0, 0, 1, 1)) == 1
    assert overlap((0, 0, .2, .2), (.5, .5, .2, .2)) == 0


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    """A dark square crossing a still, textured scene."""
    d = tmp_path_factory.mktemp("clip")
    r = motion.ffmpeg("-f", "lavfi", "-i", "color=c=gray:s=1536x1024:r=10:d=4", "-f", "lavfi", "-i", "color=c=black:s=120x120:r=10:d=4",
                      "-filter_complex", "[0][1]overlay=x=200+250*t:y=600", "-c:v", "libx264", "-pix_fmt", "yuv420p", d / "a.mp4")
    assert r.returncode == 0, r.stderr
    return d / "a.mp4"


def test_crops_follow_the_movement(clip, tmp_path):
    found, moved = motion.crops(clip, tmp_path, 4, 12)
    assert moved and 1 < len(found) <= 12
    for c in found:
        assert np.asarray(c.image.convert("L")).min() < 40  # the square is in every crop
        assert c.size < 1
    # A box on the empty corner has not changed; that is how parked cars are ruled out.
    assert motion.Crop(found[0].image, 0, 0, 1, found[0].changed).share_changed((.4, .2, .2, .1)) == 0


def test_mp4_and_page(clip):
    store.add_events("Garage 1", [ev(0), ev(5), ev(9)], AST)
    motion.to_mp4(clip, config.DATA / "clips/a.mp4")
    with store.db() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM events ORDER BY start_ts")]
    store.finish(row(ids[0]), animal=1, species="raccoon", species_score=.9, clip="clips/a.mp4")
    store.finish(row(ids[1]), animal=0, person_conf=.9)
    c = TestClient(web.app, base_url=HOME)
    assert c.get("/").status_code == 200
    animals = c.get("/api/events").json()["events"]
    assert [e["species"] for e in animals] == ["raccoon"]
    assert len(c.get("/api/events?kind=all").json()["events"]) == 2
    assert len(c.get("/api/events?kind=people&day=2026-11-30").json()["events"]) == 1
    assert c.get("/api/events?before=x:y").status_code == 200
    assert c.post(f"/api/events/{ids[0]}/fetch").json() == {"ok": True}
    part = c.get(f"/api/events/{ids[0]}/clip", headers={"Range": "bytes=0-99"})
    assert part.status_code == 206 and len(part.content) == 100  # Safari needs this
    small = f"/api/events/{ids[0]}/clip?small=1"
    assert c.get(small).status_code == 404  # made on request
    assert c.post(f"/api/events/{ids[0]}/fetch?small=1").json() == {"ok": True}
    assert c.get(small).status_code == 200 and (config.DATA / f"small/{ids[0]}.mp4").exists()
    assert c.post(f"/api/events/{ids[1]}/fetch").status_code == 502  # camera is not there
    c.post(f"/api/events/{ids[0]}/mark?wrong=1")
    assert c.get("/api/events").json()["events"] == []
    s = c.get("/api/status").json()
    assert s["cameras"][0]["waiting"] == 1 and s["cameras"][1]["name"] == "Garage 2"


def test_page_after_page():
    store.add_events("Garage 1", [ev(i) for i in range(web.PAGE + 5)], AST)
    with store.db() as con:
        con.execute("UPDATE events SET status='done', animal=1, species='cat'")
    c = TestClient(web.app, base_url=HOME)
    one = c.get("/api/events").json()
    two = c.get("/api/events", params={"before": one["last"]}).json()
    assert len(one["events"]) == web.PAGE and len(two["events"]) == 5 and one["more"] and not two["more"]
    assert c.get("/api/events", params={"before": two["last"]}).json() == {"events": [], "more": False, "last": None}


def test_jump_bar_days():
    store.add_events("Garage 1", [ev(0), ev(5), ev(9), ev(26 * 60)], AST)
    with store.db() as con:
        con.execute("UPDATE events SET status='done', animal=1, species='cat'")
        con.execute("UPDATE events SET species='raccoon' WHERE id=(SELECT MIN(id) FROM events)")
    c = TestClient(web.app, base_url=HOME)
    days = c.get("/api/days").json()["days"]
    assert days == [{"day": "2026-12-01", "clips": 1, "species": ["cat"]}, {"day": "2026-11-30", "clips": 3, "species": ["cat", "raccoon"]}]
    assert [d["clips"] for d in c.get("/api/days?species=raccoon").json()["days"]] == [1]
    assert len(c.get("/api/events?from=2026-11-30").json()["events"]) == 3
    assert len(c.get("/api/events?since=2026-12-01").json()["events"]) == 1
    assert len(c.get("/api/events?since=2026-11-30&until=2026-11-30").json()["events"]) == 3
    assert [d["day"] for d in c.get("/api/days?until=2026-11-30").json()["days"]] == ["2026-11-30"]


@pytest.fixture
def outside(monkeypatch):
    monkeypatch.setattr(config, "OWNER_PASSWORD", "owner password")
    monkeypatch.setattr(config, "FAMILY_PASSWORD", "family password")
    auth.failures.clear()

    def sign_in(password=None, **headers):
        c = TestClient(web.app, base_url=OUTSIDE, follow_redirects=False, headers=headers)
        if password:
            r = c.post("/login", data={"password": password})
            assert r.status_code == 303, r.text
            assert all(x in r.headers["set-cookie"].lower() for x in ("secure", "httponly", "samesite=lax"))
        return c
    return sign_in


def test_nothing_without_signing_in(outside):
    store.add_events("Garage 1", [ev(0)], AST)
    c = outside(Host=f"test:{config.PORT}", **{"X-Forwarded-Port": str(config.PORT)})
    assert c.get("/").headers["location"] == "login" and c.get("/login").status_code == 200
    for path in ("/api/events", "/api/days", "/api/status", "/api/events/1/still", "/api/events/1/clip", "/healthz", "/login/", "/nope"):
        assert c.get(path).status_code == 401, path
    for path in auth.PUBLIC - {"/login"}:
        assert c.get(path).status_code == 200 and len(c.get(path).content) > 100, path
    assert set(web.ICONS) == auth.PUBLIC - {"/login"}
    for path in ("/api/events/1/fetch", "/api/events/1/mark?wrong=1", "/api/events/1/name?name=cat", "/api/share?ids=1", "/api/unshare?ids=1", "/logout"):
        assert c.post(path).status_code == 401, path
    good = auth.make_token("family")
    role, expires, mark = good.split(".")
    for bad in ("", "x", "owner", f"owner.{expires}.{mark}", f"family.{int(expires) + 1}.{mark}", f"family.1.{auth._sign('family', 1)}", good[:-1], "family.\u0661.x"):
        assert auth.read_token(bad) is None, bad
    assert auth.read_token(good) == "family"


def test_password_decides_the_view_and_changing_it_signs_out(outside, monkeypatch):
    owner, family = outside("owner password"), outside("family password")
    assert "data-family" not in owner.get("/").text.split(">")[1] and "data-family" in family.get("/").text.split(">")[1]
    assert owner.get("/").headers["x-frame-options"] == "DENY"
    monkeypatch.setattr(config, "FAMILY_PASSWORD", "another password")
    assert family.get("/api/status").status_code == 401 and owner.get("/api/status").status_code == 200
    owner.post("/logout")
    assert owner.get("/api/status").status_code == 401


def test_guessing_is_stopped(outside):
    c = outside(**{"X-Real-IP": "203.0.113.5"})
    assert [c.post("/login", data={"password": "wrong"}).status_code for _ in range(7)] == [401] * 5 + [429] * 2
    assert c.post("/login", data={"password": "owner password"}).status_code == 429
    outside("owner password", **{"X-Real-IP": "203.0.113.6"})  # others can still sign in
    for i in range(200):
        r = outside(**{"X-Real-IP": f"198.51.100.{i}"}).post("/login", data={"password": "wrong"})
    assert r.status_code == 429  # many addresses together


def test_no_passwords_means_nobody_gets_in(monkeypatch):
    monkeypatch.setattr(config, "OWNER_PASSWORD", "")
    monkeypatch.setattr(config, "FAMILY_PASSWORD", "")
    c = TestClient(web.app, base_url=OUTSIDE, follow_redirects=False)
    assert c.post("/login", data={"password": ""}).status_code == 403 and c.get("/api/events").status_code == 401


def test_family_sees_animal_clips_only(outside):
    store.add_events("Garage 1", [ev(0), ev(10), ev(20), ev(30)], AST)
    with store.db() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM events ORDER BY start_ts")]
        (config.DATA / "x.jpg").write_bytes(b"x")
        con.execute("UPDATE events SET status='done', animal=1, species='cat', still='x.jpg'")
        con.execute("UPDATE events SET animal=0, species=NULL, person_conf=.9 WHERE id=?", (ids[1],))
        con.execute("UPDATE events SET person_conf=.9 WHERE id=?", (ids[2],))
        con.execute("UPDATE events SET wrong=1 WHERE id=?", (ids[3],))
    store.note("Garage 1", "cannot reach the camera at 192.168.0.70", ok=False)
    home, family = TestClient(web.app, base_url=HOME), outside("family password")
    for kind in ("animals", "all", "people", "wrong", "vehicles"):
        r = family.get(f"/api/events?kind={kind}", headers={"Host": f"test:{config.PORT}", "X-Forwarded-Port": str(config.PORT)})
        assert {e["id"] for e in r.json()["events"]} <= {ids[0]}
    assert [e["id"] for e in family.get("/api/events").json()["events"]] == [ids[0]]
    assert [d["clips"] for d in family.get("/api/days?kind=all").json()["days"]] == [1]
    for i in ids[1:]:
        assert family.get(f"/api/events/{i}/still").status_code == 404 and home.get(f"/api/events/{i}/still").status_code == 200
        assert family.get(f"/api/events/{i}/clip").status_code == 404
        assert family.post(f"/api/events/{i}/fetch").status_code == 404
    assert family.get(f"/api/events/{ids[0]}/still").status_code == 200
    assert family.post(f"/api/events/{ids[0]}/mark?wrong=1").status_code == 403
    assert family.post(f"/api/events/{ids[0]}/name?name=dog").status_code == 403 and row(ids[0])["named"] is None
    assert "192.168" not in family.get("/api/status").text + family.post(f"/api/events/{ids[0]}/fetch").text


def test_naming_by_hand(outside, monkeypatch):
    store.add_events("Garage 1", [ev(0), ev(10), ev(20)], AST)
    with store.db() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM events ORDER BY start_ts")]
        con.execute("UPDATE events SET status='done', animal=1, species='unidentified animal', species_score=.42, wrong=1 WHERE id=?", (ids[0],))
        con.execute("UPDATE events SET status='done', animal=0 WHERE id=?", (ids[1],))
    (config.DATA / "cache").mkdir(exist_ok=True)
    (config.DATA / f"cache/{ids[1]}.mp4").write_bytes(b"video")
    c = TestClient(web.app, base_url=HOME)

    def rename(i, name):
        return c.post(f"/api/events/{ids[i]}/name", params={"name": name})
    got = rename(0, "  Siamese   Cat ").json()
    assert (got["species"], got["score"], got["named"], got["wrong"]) == ("siamese cat", None, True, False)
    assert rename(1, "mule deer").json()["animal"]  # the model saw nothing here
    assert row(ids[1])["clip"] and (config.DATA / row(ids[1])["clip"]).read_bytes() == b"video"
    assert rename(2, "cat").status_code == 404 and rename(0, "x" * 41).status_code == 400
    monkeypatch.setattr(config, "SPECIES_NAMES", {"mule deer": "white-tailed deer"})
    store.setup()  # a restart leaves names picked by hand alone
    assert [e["species"] for e in c.get("/api/events?species=siamese cat").json()["events"]] == ["siamese cat"]
    assert c.get("/api/events?species=unidentified animal").json()["events"] == []
    assert c.get("/api/days").json()["days"][0]["species"] == ["mule deer", "siamese cat"]
    s = c.get("/api/status").json()
    assert s["cameras"][0]["animals"] == 2 and {x["name"] for x in s["species"]} == {"mule deer", "siamese cat"}
    assert len(outside("family password").get("/api/events").json()["events"]) == 2
    assert rename(0, "").json()["species"] == "unidentified animal" and not rename(1, "").json()["animal"]


def test_a_database_from_an_earlier_version_gets_the_new_column():
    with store.db() as con:
        con.execute("ALTER TABLE events DROP COLUMN named")
    store.setup()
    store.add_events("Garage 1", [ev(0)], AST)
    assert store.claim("Garage 1")["named"] is None


def test_a_shared_link_shows_its_clips_and_nothing_else(outside, monkeypatch):
    store.add_events("Garage 1", [ev(0), ev(2), ev(60), ev(62)], AST)
    with store.db() as con:
        con.execute("DELETE FROM shares")
        ids = [r[0] for r in con.execute("SELECT id FROM events ORDER BY start_ts")]
        for name in ("x.jpg", "x.mp4"):
            (config.DATA / name).write_bytes(b"x")
        con.execute("UPDATE events SET status='done', animal=1, species='cat', still='x.jpg', clip='x.mp4'")
        con.execute("UPDATE events SET person_conf=.9 WHERE id=?", (ids[3],))
    home, owner, family, friend = TestClient(web.app, base_url=HOME), outside("owner password"), outside("family password"), outside()

    def share(c, *i):
        return c.post("/api/share", params={"ids": ",".join(map(str, i))})
    assert share(friend, ids[0]).status_code == 401 and share(home, ids[0]).status_code == 403
    assert share(owner, ids[3]).status_code == 400 and share(family).status_code == 400
    assert share(owner, ids[2], ids[3]).json()["left_out"] == 1
    got = share(family, ids[0], ids[1]).json()
    assert got["clips"] == 2 and abs(got["expires"] - time.time() - 30 * 86400) < 10
    assert share(family, ids[1], ids[0]).json()["path"] == got["path"]
    link = "/" + got["path"]
    page = friend.get(link)
    assert page.status_code == 200 and f"data-shared={got['expires']}" in page.text and "data-login" not in page.text.split(">")[1]
    assert friend.get(link[:-1]).headers["location"] == link.split("/")[2] + "/"
    for c in (friend, owner):  # being signed in as well gives nothing extra
        for kind in ("animals", "all", "people", "wrong"):
            assert {e["id"] for e in c.get(f"{link}api/events?kind={kind}").json()["events"]} <= set(ids[:2])
        assert len(c.get(link + "api/events").json()["events"]) == 2
        for i in ids:
            want = 200 if i in ids[:2] else 404
            assert c.get(f"{link}api/events/{i}/still").status_code == want and c.get(f"{link}api/events/{i}/clip").status_code == want
            assert c.post(f"{link}api/events/{i}/fetch").status_code == want
    for path in ("api/status", "api/days", "login", "healthz", "/api/events", "../api/events", "%2e%2e/api/status", "s/x"):
        assert friend.get(link + path).status_code in (401, 404, 410), path
    for path in (f"api/events/{ids[0]}/mark?wrong=1", f"api/events/{ids[0]}/name?name=dog", f"api/share?ids={ids[2]}", "api/unshare?ids=1", "logout"):
        assert friend.post(link + path).status_code == 404, path
    assert friend.get("/api/events").status_code == 401 and not friend.cookies
    for bad in ("/s/", "/s/x/", link[:-2] + "/", "/s/" + "a" * 32 + "/api/events"):
        assert friend.get(bad).status_code == 410, bad
    home.post(f"/api/events/{ids[1]}/mark?wrong=1")  # no longer for family, so no longer for friends
    assert [e["id"] for e in friend.get(link + "api/events").json()["events"]] == [ids[0]]
    now = time.time()
    monkeypatch.setattr(store.time, "time", lambda: now + 30 * 86400 - 60)
    assert friend.get(link).status_code == 200
    monkeypatch.setattr(store.time, "time", lambda: now + 30 * 86400 + 60)
    for path in ("", "api/events", f"api/events/{ids[0]}/clip", f"api/events/{ids[0]}/still"):
        assert friend.get(link + path).status_code == 410, path


def test_stop_sharing_ends_every_link_to_the_clip(outside):
    store.add_events("Garage 1", [ev(0), ev(2)], AST)
    with store.db() as con:
        con.execute("DELETE FROM shares")
        con.execute("UPDATE events SET status='done', animal=1, species='cat'")
        a, b = [r[0] for r in con.execute("SELECT id FROM events ORDER BY id")]
    family = outside("family password")
    one, both, other = [family.post(f"/api/share?ids={i}").json()["path"] for i in (a, f"{a},{b}", b)]
    assert family.post(f"/api/unshare?ids={a}").json() == {"ok": True}
    assert [outside().get("/" + p).status_code for p in (one, both, other)] == [410, 410, 200]


@pytest.fixture
def cameras(monkeypatch):
    monkeypatch.setattr(config, "CAMERAS", {"g": "http://10.0.0.1"})
    monkeypatch.setattr(config, "CAMERA_PASSWORD", "s'e/c@ret")
    monkeypatch.setattr(live, "streams", {})
    yield
    for s in live.streams.values():
        s.stop()


def test_live_view_plays_and_closes_when_nobody_watches(cameras, monkeypatch, tmp_path):
    movie = tmp_path / "m.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=320x240:r=10:d=4", "-c:v", "libx264", "-g", "10", "-pix_fmt", "yuv420p", movie], check=True)
    monkeypatch.setattr(live, "_source", lambda c: (["-re", "-stream_loop", "-1", "-i", str(movie)], ""))
    monkeypatch.setattr(live, "IDLE", 1)
    page = TestClient(web.app, base_url=HOME)
    r = page.get("/api/live/0/live.m3u8")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    piece = re.findall(r"live\d+\.m4s", r.text)[-1]
    assert page.get("/api/live/0/init.mp4").status_code == 200 and len(page.get(f"/api/live/0/{piece}").content) > 1000
    assert [page.get(f"/api/live/{p}").status_code for p in ("0/log", "0/..%2Flog", "1/live.m3u8")] == [404] * 3
    s = live.streams["g"]
    process, folder = s.process, s.folder
    end = time.time() + 8
    while s.process and time.time() < end:
        time.sleep(0.1)
    assert process.poll() is not None and not folder.exists()


def test_live_view_is_for_the_home_port_only(cameras, monkeypatch):
    monkeypatch.setattr(config, "OWNER_PASSWORD", "owner-password")
    monkeypatch.setattr(config, "FAMILY_PASSWORD", "family-password")
    monkeypatch.setattr(live, "get", lambda *a: pytest.fail("the camera was asked"))
    for role in (None, "family", "owner"):
        page = TestClient(web.app, base_url=OUTSIDE, cookies={auth.COOKIE: auth.make_token(role)} if role else {})
        assert page.get("/api/live/0/live.m3u8").status_code == (403 if role else 401)
        assert page.get("/live").status_code == (403 if role else 401)
    assert "Live view" in TestClient(web.app, base_url=HOME).get("/live").text
    store.add_events("g", [ev(0)], AST)
    token, _ = store.share([1])
    for path in ("live", "api/live/0/live.m3u8"):
        assert TestClient(web.app, base_url=OUTSIDE).get(f"/s/{token}/{path}").status_code == 404


def test_streams_end_with_the_service(cameras):
    s = live.streams["g"] = live.Stream("g")
    s.process = subprocess.Popen(["sleep", "60"])
    with TestClient(web.app, base_url=HOME):
        pass
    assert not s.running()


def test_live_view_keeps_the_password_out_of_sight_and_does_not_repeat_a_refused_login(cameras, monkeypatch):
    args, text = live._source("g")
    assert "ret" not in " ".join(args) and "s%27e%2Fc%40ret@10.0.0.1:554/" in text
    started = []
    real = subprocess.Popen

    def refuse(command, **kw):
        started.append(command)
        return real(["sh", "-c", "cat >/dev/null; echo \"Impossible to open 'rtsp://admin:hush@10.0.0.1:554/': 401 Unauthorized\" >&2; exit 1"], **kw)
    monkeypatch.setattr(live.subprocess, "Popen", refuse)
    said = []
    monkeypatch.setattr(live.log, "warning", lambda m, *a: said.append(m % a))
    monkeypatch.setattr(live, "PAUSE", 0)
    page = TestClient(web.app, base_url=HOME)
    for _ in range(2):
        r = page.get("/api/live/0/live.m3u8")
        assert r.status_code == 502 and "refused the login" in r.json()["error"]
    assert len(started) == 1 and "hush" not in said[0] + r.text and "401" in said[0]


def test_live_view_does_not_ask_a_camera_that_refused_the_login(cameras, monkeypatch):
    store.note("g", "the camera refused the login (401)", ok=False)
    monkeypatch.setattr(live.subprocess, "Popen", lambda *a, **k: pytest.fail("the camera was asked"))
    assert TestClient(web.app, base_url=HOME).get("/api/live/0/live.m3u8").status_code == 502
