"""Live video. While someone watches a camera, one ffmpeg repacks its stream for the browser without re-encoding it."""
import atexit
import logging
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import config, store

IDLE = 20  # seconds without a request before the stream is closed
START = 15  # seconds a camera gets to deliver its first pictures
PAUSE = 30  # seconds before a camera that failed is asked again
FILES = re.compile(r"live\.m3u8|init\.mp4|live\d+\.m4s")
log = logging.getLogger("uvicorn.error")
streams, watching = {}, threading.Lock()


class LiveError(RuntimeError):
    pass


def _source(camera):
    """ffmpeg's input arguments and what it reads on stdin. The address has the password in it, so it stays off the command line."""
    login = f"{quote(config.CAMERA_USER, safe='')}:{quote(config.CAMERA_PASSWORD, safe='')}"
    address = f"rtsp://{login}@{urlsplit(config.CAMERAS[camera]).hostname}:554/Streaming/Channels/{config.TRACK}"
    return (["-f", "concat", "-safe", "0", "-protocol_whitelist", "pipe,rtsp,rtp,tcp", "-i", "pipe:0"],
            f"ffconcat version 1.0\nfile '{address}'\noption rtsp_transport tcp\noption timeout 10000000\n")


class Stream:
    def __init__(self, camera):
        self.camera, self.lock = camera, threading.Lock()
        self.process = self.folder = self.refused = None
        self.asked = self.failed = 0

    def running(self):
        return self.process is not None and self.process.poll() is None

    def stop(self):
        if self.running():
            self.process.kill()
            self.process.wait()
        if self.folder:
            shutil.rmtree(self.folder, ignore_errors=True)
        self.process = self.folder = None

    def _why(self):
        text = (self.folder / "log").read_text(errors="replace")
        return re.sub(r"rtsp://\S+", "the camera", text).strip()[-300:]

    def start(self):
        """Returns once there is something to play."""
        with self.lock:
            if self.running():
                return
            if self.refused:
                raise LiveError(self.refused)
            if time.time() - self.failed < PAUSE:
                raise LiveError("the camera is not sending live video, trying again shortly")
            with store.db() as con:
                note = con.execute("SELECT ok, message FROM cameras WHERE name=?", (self.camera,)).fetchone()
            if note and not note["ok"] and "refused the login" in note["message"]:  # more tries would lock the account
                raise LiveError(note["message"])
            self.stop()
            self.folder = Path(tempfile.mkdtemp(prefix="live"))
            args, text = _source(self.camera)
            with open(self.folder / "log", "w") as errors:
                self.process = subprocess.Popen(
                    ["ffmpeg", "-hide_banner", "-loglevel", "error", *args, "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-ar", "16000",
                     "-f", "hls", "-hls_time", "1", "-hls_list_size", "8", "-hls_delete_threshold", "4", "-hls_segment_type", "fmp4",
                     "-hls_start_number_source", "epoch", "-hls_flags", "delete_segments+omit_endlist+independent_segments",
                     "-hls_segment_filename", str(self.folder / "live%d.m4s"), str(self.folder / "live.m3u8")],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errors, text=True)
            try:
                self.process.stdin.write(text)
                self.process.stdin.close()
            except OSError:
                pass  # it stopped already; the loop below says why
            playlist, end = self.folder / "live.m3u8", time.time() + START
            while time.time() < end and self.running():
                if playlist.exists() and playlist.read_text().count("#EXTINF") >= 3:  # Chrome refuses a shorter one
                    self.asked = time.time()
                    return
                time.sleep(0.1)
            why = self._why()
            self.stop()
            self.failed = time.time()
            log.warning("%s: no live video: %s", self.camera, why or "nothing arrived in time")
            if "401" in why or "403" in why:
                self.refused = "the camera refused the login for live video. Fix it and restart the container"
                raise LiveError(self.refused)
            raise LiveError("the camera is not sending live video")


def _close_idle():
    while True:
        time.sleep(2)
        for s in list(streams.values()):
            if s.running() and time.time() - s.asked > IDLE and s.lock.acquire(blocking=False):
                try:
                    if time.time() - s.asked > IDLE:
                        s.stop()
                finally:
                    s.lock.release()


def get(camera, name):
    """Path of the playlist or one piece of video, or None. Asking for the playlist starts the stream."""
    if not FILES.fullmatch(name):
        return None
    with watching:
        if not streams:
            threading.Thread(target=_close_idle, daemon=True).start()
            atexit.register(lambda: [s.stop() for s in streams.values()])
        s = streams.setdefault(camera, Stream(camera))
    if name == "live.m3u8":
        s.asked = time.time()
        s.start()
    folder = s.folder
    if not folder or not (folder / name).exists():
        return None
    s.asked = time.time()
    return folder / name
