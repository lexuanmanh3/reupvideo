"""Auto-reframe for vertical/square exports: follow the main face with a smooth, stable virtual camera.

MediaPipe face detection is used when installed (with its .tflite model); OpenCV's Haar cascade is the fallback.
Nothing here leaves the machine.
"""
import os
import subprocess
from bisect import bisect_right
from pathlib import Path

import engine as e

HERE = Path(__file__).resolve().parent
MODELS = Path(os.environ.get("STUDIO_MODELS", HERE.parent / "models"))
SAMPLE_FPS = 4
SAMPLE_W = 480


def _mediapipe():
    model = MODELS / "blaze_face_short_range.tflite"
    if not model.is_file():
        return None
    try:
        import mediapipe as mp
        opts = mp.tasks.vision.FaceDetectorOptions(
            base_options=mp.tasks.BaseOptions(model_asset_path=str(model)), min_detection_confidence=.5)
        det = mp.tasks.vision.FaceDetector.create_from_options(opts)
    except Exception:
        return None

    def detect(rgb):
        res = det.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb))
        return [(b.origin_x, b.origin_y, b.width, b.height) for b in
                (d.bounding_box for d in res.detections)]
    return detect


def _opencv():
    try:
        import cv2
        cascade = cv2.CascadeClassifier(os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml"))
        profile = cv2.CascadeClassifier(os.path.join(cv2.data.haarcascades, "haarcascade_profileface.xml"))
    except Exception:
        return None
    if cascade.empty():
        return None

    def detect(rgb):
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        faces = list(cascade.detectMultiScale(gray, 1.1, 5, minSize=(18, 18)))
        if not faces and not profile.empty():
            faces = list(profile.detectMultiScale(gray, 1.1, 5, minSize=(18, 18)))
        return [tuple(int(v) for v in f) for f in faces]
    return detect


def detector():
    """Returns (name, detect_fn) or (None, None). Mediapipe + OpenCV fallback when both exist."""
    mp_detect, cv_detect = _mediapipe(), _opencv()
    if mp_detect and cv_detect:
        return "MediaPipe + OpenCV", lambda rgb: mp_detect(rgb) or cv_detect(rgb)
    if mp_detect:
        return "MediaPipe", mp_detect
    if cv_detect:
        return "OpenCV", cv_detect
    return None, None


def available():
    try:
        import numpy  # noqa: F401
    except ImportError:
        return ""
    return detector()[0] or ""


def _frames(p, start, length, w, h):
    """Yield (t, rgb ndarray) sampled at SAMPLE_FPS, scaled to SAMPLE_W."""
    import numpy as np
    sh = max(2, round(SAMPLE_W * h / w / 2) * 2)
    args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-ss", str(start), "-threads", str(e.THREADS),
            *e.source(p), "-t", str(length), "-map", "0:v:0", "-vf", f"fps={SAMPLE_FPS},scale={SAMPLE_W}:{sh}",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    size = SAMPLE_W * sh * 3
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    try:
        i = 0
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            yield i / SAMPLE_FPS, np.frombuffer(buf, np.uint8).reshape(sh, SAMPLE_W, 3)
            i += 1
    finally:
        proc.stdout.close()
        proc.kill()
        proc.wait()


def _pick(faces, prev, fw):
    """Main subject: the largest face, but stick to the previous subject when a similar-size face is near it."""
    if not faces:
        return None
    biggest = max(f[2] * f[3] for f in faces)
    good = [f for f in faces if f[2] * f[3] >= .45 * biggest]
    centre = lambda f: (f[0] + f[2] / 2) / fw
    if prev is not None:
        return centre(min(good, key=lambda f: abs(centre(f) - prev)))
    return centre(max(good, key=lambda f: f[2] * f[3]))


def _median(xs):
    s = sorted(xs)
    return s[len(s) // 2]


def track(p, start, end, w, h, cuts=(), detect=None):
    """Smoothed horizontal subject centre (0..1) every 1/SAMPLE_FPS s for the clip [start,end]."""
    if detect is None:
        detect = detector()[1]
    raw, prev = [], None
    for t, rgb in _frames(p, start, end - start, w, h):
        c = _pick(detect(rgb), prev, SAMPLE_W)
        raw.append((t, c))
        if c is not None:
            prev = c
    if not raw:
        return []
    # Split at scene cuts so the camera can jump on a cut instead of sliding across it.
    local_cuts = sorted(c - start for c in cuts if start < c < end)
    groups = {}
    for t, c in raw:
        groups.setdefault(bisect_right(local_cuts, t), []).append((t, c))
    out, last = [], .5
    for _, items in sorted(groups.items()):
        known = [c for _, c in items if c is not None]
        if not known:
            out += [(t, last) for t, _ in items]
            continue
        filled, hold = [], known[0]
        for t, c in items:
            hold = c if c is not None else hold
            filled.append((t, hold))
        # Median filter removes single-frame false detections.
        med = [(t, _median([c for _, c in filled[max(0, i-2):i+3]])) for i, (t, _) in enumerate(filled)]
        cur = _median([c for _, c in med[:3]])
        for t, target in med:
            if abs(target - cur) > .06:      # dead zone: ignore small head movements
                cur += (target - cur) * .3   # ease toward the subject
            out.append((t, cur))
        last = cur
    return out


def crop_commands(path_points, w, h, ow, oh):
    """sendcmd script moving a crop window of the output aspect over a w×h source."""
    cw = min(w, round(h * ow / oh / 2) * 2)
    ch = min(h, round(cw * oh / ow / 2) * 2)
    lines, last = [], None
    for t, c in path_points:
        x = int(max(0, min(w - cw, round(c * w - cw / 2))))
        if x != last:
            lines.append(f"{t:.3f} crop x {x};")
            last = x
    return cw, ch, "\n".join(lines) + "\n"
