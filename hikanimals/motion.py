"""Find what moved in a clip and cut full-resolution pictures of it."""
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

W, H, CELL = 384, 256, 8  # small grey copy used to look for movement
COLS, ROWS = W // CELL, H // CELL
MAX_FRAMES = 300
# On-screen text that changes by itself, as fractions of the frame: left, top, right, bottom.
OVERLAYS = [(0.03, 0.04, 0.33, 0.10), (0.70, 0.85, 0.86, 0.93)]


class ClipError(RuntimeError):
    pass


@dataclass
class Crop:
    image: Image.Image
    left: float  # position in the full frame, as fractions
    top: float
    size: float
    changed: np.ndarray  # per-pixel difference from the still background, H x W

    def full_box(self, box):
        x, y, w, h = box
        return (self.left + x * self.size, self.top + y * self.size,
                self.left + (x + w) * self.size, self.top + (y + h) * self.size)

    def share_changed(self, box):
        """How much of a detected box differs from the background: tells a deer from a snowy car."""
        l, t, r, b = self.full_box(box)
        x0, y0 = min(W - 1, max(0, int(l * W))), min(H - 1, max(0, int(t * H)))
        part = self.changed[y0:max(y0 + 1, round(b * H)), x0:max(x0 + 1, round(r * W))]
        return float((part > 12).mean())


def ffmpeg(*args, timeout=600):
    try:
        return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ClipError("ffmpeg took too long") from None


def _skip_cells():
    skip = np.zeros((ROWS, COLS), bool)
    for l, t, r, b in OVERLAYS:
        skip[int(t * ROWS):int(b * ROWS) + 1, int(l * COLS):int(r * COLS) + 1] = True
    return skip


def moving_boxes(diff, skip):
    """(area, left, top, right, bottom) in cells for each connected area that changed, largest first."""
    counts = (diff > 22).reshape(ROWS, CELL, COLS, CELL).sum(axis=(1, 3))
    live = {(int(y), int(x)) for y, x in zip(*np.nonzero((counts >= 5) & ~skip))}
    boxes = []
    while live:
        todo, seen = [live.pop()], []
        while todo:
            y, x = todo.pop()
            seen.append((y, x))
            for near in ((y + dy, x + dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1)):
                if near in live:
                    live.remove(near)
                    todo.append(near)
        ys, xs = zip(*seen)
        boxes.append((int(sum(counts[c] for c in seen)), min(xs), min(ys), max(xs) + 1, max(ys) + 1))
    return sorted(boxes, reverse=True)


def _choose(found, slots, total):
    """The largest movement in each stretch of the clip, plus one more somewhere else in the frame."""
    picks = []
    for k in range(slots):
        part = sorted((f for f in found if f[0] * slots // total == k), key=lambda f: -f[1][0])
        if not part:
            continue
        _, (_, l, t, r, b) = part[0]
        picks.append(part[0])
        picks += [f for f in part if f[1][1] >= r or f[1][3] <= l or f[1][2] >= b or f[1][4] <= t][:1]
    return sorted(picks, key=lambda f: f[0])


def crops(clip: Path, work: Path, seconds: float, limit: int):
    """Returns (list of Crop, whether anything moved). With no movement, a few whole frames."""
    step = max(1, int(seconds * 30 / MAX_FRAMES))
    r = ffmpeg("-i", clip, "-an", "-vf", f"select='not(mod(n,{step}))',scale={W}:{H}:flags=area,format=gray",
               "-fps_mode", "passthrough", "-f", "rawvideo", "-")
    total = len(r.stdout) // (W * H)
    if not total:
        raise ClipError("no video in the clip: " + r.stderr.decode(errors="replace").strip()[-200:])
    small = np.frombuffer(r.stdout, np.uint8, total * W * H).reshape(total, H, W)
    background = np.median(small[[total * k // 9 for k in range(9)]], axis=0).astype(np.int16)
    diff = lambda n: np.abs(small[n].astype(np.int16) - background)

    skip = _skip_cells()
    found = [(n, box) for n in range(0, total, max(1, total // 100)) for box in moving_boxes(diff(n), skip)[:3]]
    picks = _choose(found, max(1, limit // 2), total)
    moved = bool(picks)
    if not moved:
        picks = [(n, None) for n in sorted({total * (2 * k + 1) // 8 for k in range(4)})]

    wanted = sorted({n for n, _ in picks})
    for old in work.glob("full*.jpg"):
        old.unlink()
    ffmpeg("-i", clip, "-an", "-vf", "select='" + "+".join(f"eq(n,{n * step})" for n in wanted) + "'",
           "-fps_mode", "passthrough", "-q:v", "2", work / "full%04d.jpg")
    full = dict(zip(wanted, sorted(work.glob("full*.jpg"))))

    out = []
    for n, box in picks:
        if n not in full:
            continue
        left = top = 0.0
        size = 1.0
        if box:
            _, l, t, rt, b = box
            # Pad, and keep at least a quarter of the frame so the detector sees some surroundings.
            size = min(1.0, max(0.25, 1.6 * max((rt - l) / COLS, (b - t) / ROWS)))
            left = min(max((l + rt) / 2 / COLS - size / 2, 0), 1 - size)
            top = min(max((t + b) / 2 / ROWS - size / 2, 0), 1 - size)
        with Image.open(full[n]) as im:
            iw, ih = im.size
            pic = im.convert("RGB").crop((int(left * iw), int(top * ih), int((left + size) * iw), int((top + size) * ih)))
        if pic.width > 1280:
            pic = pic.resize((1280, round(pic.height * 1280 / pic.width)), Image.LANCZOS)
        out.append(Crop(pic, left, top, size, diff(n)))
    if not out:
        raise ClipError("could not cut pictures from the clip")
    return out, moved


def to_small(clip: Path, dest: Path):
    """1080p copy for phones, about a fifth of the size."""
    _write(dest, "-i", clip, "-map", "0:v:0", "-map", "0:a:0?", "-vf", "scale=-2:'min(1080,ih)'", "-c:v", "libx264", "-preset", "veryfast",
           "-crf", "26", "-maxrate", "3M", "-bufsize", "6M", "-pix_fmt", "yuv420p", "-c:a", "aac")


def _write(dest, *args):
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(".part.mp4")
    r = ffmpeg(*args, "-movflags", "+faststart", part)
    if r.returncode or not part.exists():
        part.unlink(missing_ok=True)
        raise ClipError("could not make an MP4: " + r.stderr.decode(errors="replace").strip()[-200:])
    part.replace(dest)


def to_mp4(clip: Path, dest: Path):
    """Browser-playable copy. H.264 is copied as is; anything else (H.265) is converted."""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
                        "-of", "csv=p=0", str(clip)], capture_output=True, text=True, timeout=60)
    video = ["-c:v", "copy"] if r.stdout.strip().startswith("h264") else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p"]
    _write(dest, "-i", clip, "-map", "0:v:0", "-map", "0:a:0?", *video, "-c:a", "aac")
