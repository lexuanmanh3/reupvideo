"""Join many clips from any source into one long film. Each film is a folder of clips plus film.json."""
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
import engine as e

FPS = 24
MAX_FILM_CLIPS = 1000
SIZES = {"720": 1, "1080": 1.5}
FITS = ("pad", "crop")
ID = re.compile(r"[a-f0-9]{32}\Z")
# Rough upper bound for temporary parts + final file, bytes per second of film.
BYTES_PER_SECOND = 1_750_000


def folder(root, fid):
    if not isinstance(fid, str) or not ID.fullmatch(fid):
        raise ValueError("Mã phim không hợp lệ.")
    p = root / fid
    if p.is_symlink() or not p.is_dir():
        raise ValueError("Không tìm thấy phim.")
    return p


def load(root, fid):
    return json.loads((folder(root, fid) / "film.json").read_text(encoding="utf-8"))


def save(root, d):
    p = folder(root, d["id"])
    tmp = p / f"meta-{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p / "film.json")
    finally:
        tmp.unlink(missing_ok=True)
    return d


def clean_name(name):
    name = " ".join(name.split())[:120] if isinstance(name, str) else ""
    if not name:
        raise ValueError("Nhập tên phim.")
    return name


def create(root, name):
    name = clean_name(name)
    fid = uuid.uuid4().hex
    (root / fid / "clips").mkdir(parents=True, mode=0o700)
    return save(root, {"id": fid, "name": name, "created": time.time(), "ratio": "16:9", "quality": "720",
                       "fit": "pad", "clips": [], "outputs": []})


def seconds(d):
    return sum(c["info"]["duration"] for c in d["clips"])


def listing(root):
    out = []
    for p in root.iterdir():
        if ID.fullmatch(p.name) and not p.is_symlink():
            try:
                d = load(root, p.name)
                out.append({"id": d["id"], "name": d["name"], "count": len(d["clips"]), "duration": seconds(d),
                            "created": d["created"], "outputs": d["outputs"]})
            except (ValueError, OSError, KeyError):
                continue
    return sorted(out, key=lambda x: -x["created"])


def check_room(d):
    if len(d["clips"]) >= MAX_FILM_CLIPS:
        raise ValueError(f"Mỗi phim tối đa {MAX_FILM_CLIPS} clip.")


def add(root, d, p, name, modified=0):
    """Register a file already placed in the film's clips folder. The file is removed if it is not a video."""
    try:
        check_room(d)
        try:
            info = e.probe(p)
            thumb = e.thumb(p, min(1, info["duration"] / 2))
        except ValueError:
            raise ValueError("tệp hỏng hoặc không phải video. Hãy tải lại clip này.") from None
        p.with_suffix(".jpg").write_bytes(thumb)
        d["clips"].append({"id": p.stem, "file": p.name, "name": Path(name).name[:200], "modified": modified, "info": info})
        return save(root, d)
    except Exception:
        p.unlink(missing_ok=True)
        p.with_suffix(".jpg").unlink(missing_ok=True)
        raise


def new_clip_path(root, d, suffix):
    return folder(root, d["id"]) / "clips" / (uuid.uuid4().hex + suffix)


def add_existing(root, d, src, name):
    """Add a video the Studio already made; a hard link avoids a second copy on disk."""
    p = new_clip_path(root, d, src.suffix.lower())
    try:
        os.link(src, p)
    except OSError:
        shutil.copyfile(src, p)
    return add(root, d, p, name, src.stat().st_mtime * 1000)


def clip(d, cid):
    c = next((c for c in d["clips"] if c["id"] == cid), None)
    if not c:
        raise ValueError("Không tìm thấy clip.")
    return c


def reorder(root, d, ids):
    by_id = {c["id"]: c for c in d["clips"]}
    if not isinstance(ids, list) or len(ids) != len(by_id) or not all(isinstance(i, str) for i in ids) or set(ids) != set(by_id):
        raise ValueError("Danh sách clip đã thay đổi. Tải lại trang rồi sắp xếp lại.")
    d["clips"] = [by_id[i] for i in ids]
    return save(root, d)


def remove(root, d, cid):
    c = clip(d, cid)
    d["clips"].remove(c)
    save(root, d)
    p = folder(root, d["id"]) / "clips" / c["file"]
    p.unlink(missing_ok=True)
    p.with_suffix(".jpg").unlink(missing_ok=True)
    return d


def settings(root, d, body):
    ratio, quality, fit = body.get("ratio"), body.get("quality"), body.get("fit")
    if ratio not in e.RATIOS or quality not in SIZES or fit not in FITS:
        raise ValueError("Khung hình không hợp lệ.")
    d.update(name=clean_name(body.get("name")), ratio=ratio, quality=quality, fit=fit)
    return save(root, d)


def output(d, name):
    x = next((x for x in d["outputs"] if x["filename"] == name), None)
    if not x:
        raise ValueError("Tệp xuất không hợp lệ.")
    return x


def remove_output(root, d, name):
    d["outputs"].remove(output(d, name))
    save(root, d)
    (folder(root, d["id"]) / name).unlink(missing_ok=True)
    return d


def _frames(c):
    return max(1, round(c["info"]["duration"] * FPS))


def _part(d, c, encoder):
    key = "|".join((c["id"], d["ratio"], d["quality"], d["fit"], encoder))
    return hashlib.sha256(key.encode()).hexdigest()[:32] + ".mov"


def _normalise(base, d, c, encoder, out):
    """One clip -> same size, fps, colour tags and exact audio length, so parts join without re-encoding video."""
    w, h = (int(n * SIZES[d["quality"]]) for n in e.RATIOS[d["ratio"]])
    if d["fit"] == "crop":
        resize = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    else:
        resize = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
    n = _frames(c)
    audio = c["info"]["audio"]
    args = [*e.source(base / "clips" / c["file"])]
    if not audio:
        args += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    tmp = out.with_name("tmp-" + out.name)
    # PCM audio in the parts: AAC would add a small gap or click at every join.
    e.ff_in(base, *args, "-map", "0:v:0", "-map", "0:a:0" if audio else "1:a:0",
            "-vf", f"{resize},setsar=1,fps={FPS},tpad=stop=-1:stop_mode=clone,format=yuv420p,"
                   "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
            "-af", f"aresample=48000,apad,atrim=0:{n / FPS:.6f}", "-frames:v", n, *e.video_codec(encoder, h),
            "-c:a", "pcm_s16le", "-ac", 2, "-map_metadata", "-1", "-y", tmp, timeout=4 * 3600)
    os.replace(tmp, out)


def join(root, d, progress=lambda *_: None):
    clips = d["clips"]
    if len(clips) < 2:
        raise ValueError("Cần ít nhất 2 clip để ghép.")
    if seconds(d) > e.MAX_DURATION:
        raise ValueError("Phim dài tối đa 4 giờ.")
    base = folder(root, d["id"])
    parts = base / "parts"
    parts.mkdir(exist_ok=True)
    encoder = e.hw_encoder()
    need = {_part(d, c, x) for c in clips for x in {encoder, ""}}
    for p in parts.iterdir():
        if p.name not in need:
            p.unlink()
    have = sum(p.stat().st_size for p in parts.iterdir())
    want = seconds(d) * BYTES_PER_SECOND * SIZES[d["quality"]] + 1024**3 - have
    if shutil.disk_usage(base).free < want:
        raise ValueError(f"Ổ đĩa không đủ chỗ. Cần trống khoảng {want / 1024**3:.0f} GB để ghép phim này.")

    i = 0
    while i < len(clips):
        c = clips[i]
        progress(i / len(clips) * .93, f"Chuẩn bị clip {i+1}/{len(clips)}")
        out = parts / _part(d, c, encoder)
        if not out.is_file():
            try:
                _normalise(base, d, c, encoder, out)
            except ValueError as exc:
                if not encoder:
                    raise ValueError(f"Clip số {i+1} ({c['name']}) bị lỗi, hãy xóa hoặc thay clip này rồi ghép lại. {exc}") from None
                # Parts from two encoders cannot be joined, so a hardware failure moves the whole film to the CPU.
                try:
                    _normalise(base, d, c, "", parts / _part(d, c, ""))
                except ValueError as exc2:
                    raise ValueError(f"Clip số {i+1} ({c['name']}) bị lỗi, hãy xóa hoặc thay clip này rồi ghép lại. {exc2}") from None
                encoder, i = "", 0
                continue
        i += 1

    (parts / "list.txt").write_text("".join(
        f"file '{_part(d, c, encoder)}'\nduration {_frames(c) / FPS:.6f}\n" for c in clips))
    progress(.94, f"Đang ghép {len(clips)} clip thành phim")
    filename = "film-" + uuid.uuid4().hex[:12] + ".mp4"
    joined = parts / "joined.mp4"
    e.ff_in(parts, "-f", "concat", "-safe", 1, "-i", "list.txt", "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-y", joined, timeout=4 * 3600)
    result = e.probe(joined)
    expected = sum(_frames(c) for c in clips) / FPS
    if abs(result["duration"] - expected) > 1:
        raise ValueError("Phim ghép ra sai thời lượng. Hãy thử ghép lại.")
    os.replace(joined, base / filename)
    result["encoder"] = "VideoToolbox" if encoder else "CPU (libx264)"
    d["outputs"].insert(0, {"filename": filename, "info": result, "ratio": d["ratio"], "clips": len(clips), "made": time.time()})
    save(root, d)
    shutil.rmtree(parts)
