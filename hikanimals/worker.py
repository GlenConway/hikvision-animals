"""Finds new and old events on each camera, downloads the clips and checks them."""
import logging
import queue
import shutil
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path

from . import config, motion, store
from .camera import Camera, CameraError, LoginRefused, Unreachable, slug

log = logging.getLogger("worker")
refused = {}  # camera name -> threading.Event, set when the login fails


def tell(cam, message, ok=True):
    """Status line on the page. A login refusal stays; a full disk must not stop the thread."""
    if ok and refused[cam.name].is_set():
        return
    try:
        store.note(cam.name, message, ok)
    except Exception as e:
        log.warning("%s: could not save the status: %s", cam.name, e)


def stop_camera(cam, error):
    refused[cam.name].set()
    log.error("%s: %s. Not trying again until restart, so the account is not locked.", cam.name, error)
    tell(cam, f"{error}. Fix the login and restart the container.", ok=False)


def find_events(cam):
    """Keep looking for new events, and walk back through the recordings one day at a time."""
    last, back, walk_started = None, 0, time.time()
    while not refused[cam.name].is_set():
        try:
            now = cam.now()
            # Leave the last minute alone: an event still being recorded has no final end time.
            until = now - timedelta(minutes=1)
            since = (last or now) - (timedelta(hours=1) if last else timedelta(days=1))
            new = store.add_events(cam.name, cam.events(since, until), now.tzinfo)
            last = until
            if new:
                log.info("%s: %d new events", cam.name, new)
            tell(cam, "connected")
            next_poll = time.time() + config.POLL_SECONDS
            if time.time() - walk_started > 86400:
                back, walk_started = 0, time.time()  # once a day, look again at recent and empty days
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            while back < config.BACKFILL_DAYS and time.time() < next_poll:
                start = midnight - timedelta(days=back)
                day = start.strftime("%Y-%m-%d")
                with store.db() as con:
                    known = con.execute("SELECT 1 FROM scanned WHERE camera=? AND day=?", (cam.name, day)).fetchone()
                if not known:
                    found = cam.events(start, min(until, start + timedelta(days=1)))
                    n = store.add_events(cam.name, found, now.tzinfo)
                    if n:
                        log.info("%s: %s has %d events not seen before", cam.name, day, n)
                    # An empty day may only mean the recording disk was away, so it is not ticked off.
                    if found and back > 1:
                        with store.db() as con:
                            con.execute("INSERT OR IGNORE INTO scanned VALUES (?,?)", (cam.name, day))
                back += 1
            time.sleep(max(1, next_poll - time.time()))
        except LoginRefused as e:
            stop_camera(cam, e)
        except Exception as e:
            log.warning("%s: %s", cam.name, e)
            tell(cam, str(e), ok=False)
            time.sleep(60)


def fetch_clips(cam, ready, tmp):
    while not refused[cam.name].is_set():
        event = None
        try:
            if shutil.disk_usage(config.DATA).free < config.MIN_FREE_GB * 1e9:
                tell(cam, f"paused: less than {config.MIN_FREE_GB:g} GB free on the data disk", ok=False)
                time.sleep(60)
                continue
            event = store.claim(cam.name)
            if not event:
                time.sleep(5)
                continue
            clip = tmp / f"{event['id']}.mpg"
            try:
                cam.download(event["uri"], clip)
            except LoginRefused as e:
                store.release(event["id"])
                stop_camera(cam, e)
                return
            except Unreachable as e:
                clip.unlink(missing_ok=True)
                store.release(event["id"])
                tell(cam, str(e), ok=False)
                time.sleep(60)
                continue
            except CameraError as e:
                clip.unlink(missing_ok=True)
                log.warning("%s %s: %s", cam.name, event["start_local"], e)
                store.fail(event, e)
                time.sleep(5)
                continue
            ready.put((event, clip))
            event = None
            time.sleep(0.5)  # lets the web page take the camera lock when someone wants to watch a clip
        except Exception:
            log.exception("%s: download loop", cam.name)
            time.sleep(30)
            if event:
                try:
                    store.fail(event, "internal error, see the log")
                except Exception:
                    log.exception("%s: could not put the event back", cam.name)


def check(detector, event, clip, tmp):
    work = tmp / "work"
    work.mkdir(exist_ok=True)
    started = time.time()
    crops, moved = motion.crops(clip, work, event["end_ts"] - event["start_ts"], config.MAX_CROPS)
    result, picture = detector.check(crops)
    stamp = event["start_local"].replace(":", "")
    place = f"{slug(event['camera'])}/{stamp[:7]}/{stamp}"
    still = f"stills/{place}.jpg"
    (config.DATA / still).parent.mkdir(parents=True, exist_ok=True)
    if not result["animal"]:
        picture.thumbnail((640, 640))
    picture.save(config.DATA / still, quality=88 if result["animal"] else 75)
    saved = None
    if result["animal"] or config.KEEP_CLIPS == "all":
        saved = f"clips/{place}.mp4"
        motion.to_mp4(clip, config.DATA / saved)
    if result["animal"]:
        try:
            motion.to_small(config.DATA / saved, config.DATA / "small" / f"{event['id']}.mp4")
        except Exception as e:  # the page makes it when it is asked for
            log.warning("%s %s: no small copy: %s", event["camera"], event["start_local"], e)
    store.finish(event, animal=int(result["animal"]), animal_conf=result["animal_conf"],
                 species=result["species"] if result["animal"] else None,
                 species_score=result["species_score"] if result["animal"] else None,
                 person_conf=result["person_conf"], vehicle_conf=result["vehicle_conf"], moved=int(moved), still=still, clip=saved)
    log.info("%s %s: %s (%d pictures, %.0fs)", event["camera"], event["start_local"],
             result["species"].upper() if result["animal"] else "no animal", len(crops), time.time() - started)


def tidy():
    """With KEEP_CLIPS=all, drop old clips without an animal. They can still be fetched from the camera."""
    while True:
        try:
            if config.KEEP_CLIPS == "all" and config.KEEP_DAYS:
                with store.db() as con:
                    old = con.execute("SELECT id, clip FROM events WHERE clip IS NOT NULL AND animal=0 AND named IS NULL AND start_ts<?",
                                      (time.time() - config.KEEP_DAYS * 86400,)).fetchall()
                    for row in old:
                        (config.DATA / row["clip"]).unlink(missing_ok=True)
                        con.execute("UPDATE events SET clip=NULL WHERE id=?", (row["id"],))
        except Exception:
            log.exception("tidy")
        time.sleep(6 * 3600)


def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    from .detect import Detector
    log.info("loading the models")
    detector = Detector()
    ready, jobs = queue.Queue(maxsize=2), []
    with tempfile.TemporaryDirectory(prefix="hikanimals") as folder:
        tmp = Path(folder)
        threading.Thread(target=tidy, daemon=True).start()
        for name, url in config.CAMERAS.items():
            refused[name] = threading.Event()
            cam = Camera(name, url)
            for job, args in ((find_events, (cam,)), (fetch_clips, (cam, ready, tmp))):
                t = threading.Thread(target=job, args=args, daemon=True)
                t.start()
                jobs.append((name, t))
        while True:
            for name, t in jobs:
                if not t.is_alive() and not refused[name].is_set():
                    raise SystemExit(f"{name}: a thread died")  # Docker restarts the container
            try:
                event, clip = ready.get(timeout=60)
            except queue.Empty:
                continue
            try:
                check(detector, event, clip, tmp)
            except Exception as e:
                log.warning("%s %s: %s", event["camera"], event["start_local"], e)
                try:
                    store.fail(event, e)
                except Exception:
                    log.exception("could not record the failure")
                    time.sleep(30)
            finally:
                clip.unlink(missing_ok=True)
