"""SQLite: one row per camera event. Shared by the worker and the web process."""
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager

from . import config

MAX_TRIES = 10  # with the waits in fail(), about a week
RENAMED = {"squirrel family": "squirrel", "raccoon family": "raccoon"}  # what earlier versions called them

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, camera TEXT NOT NULL,
  start_ts INTEGER NOT NULL, end_ts INTEGER NOT NULL,   -- UTC epoch seconds
  start_local TEXT NOT NULL,                            -- camera's own time, as shown on the video
  uri TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',               -- pending, working, done, failed
  tries INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0, error TEXT,
  animal INTEGER, animal_conf REAL, species TEXT, species_score REAL,
  person_conf REAL, vehicle_conf REAL, moved INTEGER,
  still TEXT, clip TEXT, wrong INTEGER NOT NULL DEFAULT 0, checked_ts INTEGER,
  named TEXT,                                           -- name picked by hand; used in place of species
  UNIQUE (camera, start_ts));
CREATE INDEX IF NOT EXISTS by_status ON events (camera, status, start_ts);
CREATE INDEX IF NOT EXISTS by_start ON events (start_ts);
CREATE TABLE IF NOT EXISTS shares (token TEXT PRIMARY KEY, ids TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS scanned (camera TEXT, day TEXT, PRIMARY KEY (camera, day));
CREATE TABLE IF NOT EXISTS cameras (name TEXT PRIMARY KEY, message TEXT, ok INTEGER, updated INTEGER);
"""


@contextmanager
def db():
    """One short transaction."""
    con = sqlite3.connect(config.DATA / "events.db", timeout=30)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


def setup():
    config.DATA.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        if "named" not in [r["name"] for r in con.execute("PRAGMA table_info(events)")]:  # made by an earlier version
            con.execute("ALTER TABLE events ADD COLUMN named TEXT")
        # Interrupted last time. The try was counted, so a clip that crashes the worker is put off, not repeated at once.
        con.execute("UPDATE events SET status='pending', next_try=?+300*(tries-1) WHERE status='working'", (int(time.time()),))
        con.execute("DELETE FROM cameras")
        for old, new in (RENAMED | config.SPECIES_NAMES).items():  # clips named before the change
            con.execute("UPDATE events SET species=? WHERE species=?", (new, old))


SHARE_DAYS = 30


def share(ids):
    """A link to these clips: (token, expires). Asking twice on one day gives the same link."""
    now, ids = int(time.time()), json.dumps(sorted(ids))
    with db() as con:
        con.execute("DELETE FROM shares WHERE expires<=?", (now,))
        row = con.execute("SELECT token, expires FROM shares WHERE ids=? AND created>? ORDER BY created DESC", (ids, now - 86400)).fetchone()
        if not row:
            row = (secrets.token_urlsafe(24), now + SHARE_DAYS * 86400)
            con.execute("INSERT INTO shares VALUES (?,?,?,?)", (row[0], ids, now, row[1]))
        return tuple(row)


def shared(token):
    """(clip ids, expires) for a link that still works, or None."""
    with db() as con:
        row = con.execute("SELECT ids, expires FROM shares WHERE token=? AND expires>?", (token, int(time.time()))).fetchone()
    return (json.loads(row["ids"]), row["expires"]) if row else None


def unshare(ids):
    """End every link that has any of these clips."""
    with db() as con:
        for row in con.execute("SELECT token, ids FROM shares").fetchall():
            if set(json.loads(row["ids"])) & set(ids):
                con.execute("DELETE FROM shares WHERE token=?", (row["token"],))


def add_events(camera, events, tz):
    """Insert new events. An event already known under a slightly different start is skipped."""
    added = 0
    with db() as con:
        for e in events:
            s, t = int(e["start"].timestamp()), int(e["end"].timestamp())
            # The camera can list an event that is still being recorded; take the longer version later.
            if con.execute("UPDATE events SET end_ts=?, uri=?, status='pending', tries=0, next_try=0 WHERE camera=? AND start_ts=? AND end_ts<?",
                           (t, e["uri"], camera, s, t)).rowcount:
                continue
            if con.execute("SELECT 1 FROM events WHERE camera=? AND start_ts<? AND end_ts>? OR camera=? AND start_ts=?",
                           (camera, t, s, camera, s)).fetchone():
                continue
            con.execute("INSERT INTO events (camera,start_ts,end_ts,start_local,uri) VALUES (?,?,?,?,?)",
                        (camera, s, t, e["start"].astimezone(tz).strftime("%Y-%m-%dT%H:%M:%S"), e["uri"]))
            added += 1
    return added


def claim(camera):
    """Newest waiting event, so fresh ones come before the backlog."""
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM events WHERE camera=? AND status='pending' AND next_try<=? ORDER BY start_ts DESC LIMIT 1",
                          (camera, int(time.time()))).fetchone()
        if row:
            con.execute("UPDATE events SET status='working', tries=tries+1 WHERE id=?", (row["id"],))
        return dict(row) if row else None


def release(event_id):
    """Put back an event whose failure was not its own fault."""
    with db() as con:
        con.execute("UPDATE events SET status='pending', tries=MAX(tries-1,0) WHERE id=? AND status='working'", (event_id,))


def fail(event, error):
    tries = event["tries"] + 1
    with db() as con:
        con.execute("UPDATE events SET status=?, next_try=?, error=? WHERE id=? AND uri=?",
                    ("failed" if tries >= MAX_TRIES else "pending", int(time.time()) + min(86400, 300 * 4 ** tries),
                     str(error)[:300], event["id"], event["uri"]))


def finish(event, **values):
    values |= {"status": "done", "error": None, "checked_ts": int(time.time())}
    with db() as con:
        con.execute(f"UPDATE events SET {', '.join(k + '=?' for k in values)} WHERE id=? AND uri=?",
                    (*values.values(), event["id"], event["uri"]))


def note(camera, message, ok=True):
    with db() as con:
        con.execute("INSERT OR REPLACE INTO cameras VALUES (?,?,?,?)", (camera, message, int(ok), int(time.time())))
