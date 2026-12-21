"""Speech to text: local whisper.cpp first, OpenAI-compatible API as fallback."""
import json
import re
import os
import platform
import shutil
import subprocess
import tempfile
from pathlib import Path

import engine as e

HERE = Path(__file__).resolve().parent
MODELS = Path(os.environ.get("STUDIO_MODELS", HERE.parent / "models"))
LANGUAGES = {"auto", "vi", "en", "zh", "ja", "ko", "th", "fr", "es", "de"}
CHUNK = int(os.environ.get("STUDIO_WHISPER_CHUNK", "600"))  # seconds per whisper.cpp run; also the resume step


def whisper_setup():
    """Return (binary, model) when whisper.cpp can run here, else None."""
    binary = os.environ.get("STUDIO_WHISPER_BIN") or shutil.which("whisper-cli") or shutil.which("whisper-cpp")
    model = os.environ.get("STUDIO_WHISPER_MODEL")
    if not model and MODELS.is_dir():
        found = sorted(MODELS.glob("ggml-*.bin"), key=lambda p: -p.stat().st_size)
        model = str(found[0]) if found else None
    if binary and model and Path(model).is_file():
        return binary, model
    return None


def vad_model():
    found = sorted(MODELS.glob("ggml-silero-*.bin")) if MODELS.is_dir() else []
    return str(found[-1]) if found else None


# Phrases whisper invents over music/silence (learned from YouTube subtitles), in several languages.
HALLUCINATIONS = re.compile("|".join([
    r"subscribe", r"đăng ký kênh", r"đăng kí kênh", r"ghiền mì gõ", r"không bỏ lỡ những video", r"la la school",
    r"bấm like", r"subtitles by", r"amara\.org", r"字幕", r"订阅", r"點贊", r"点赞", r"请不吝", r"구독",
]), re.IGNORECASE)
# Real people say these too, so they are only dropped when they come back more than once.
SOFT = re.compile("|".join([
    r"cảm ơn các bạn đã (xem|theo dõi)", r"hẹn gặp lại các bạn", r"thanks? (you )?for watching",
    r"please like and", r"ご視聴ありがとう",
]), re.IGNORECASE)


def _norm(text):
    return re.sub(r"[^\w]+", " ", text.lower()).strip()


def clean(segments):
    """Drop invented lines: known YouTube-outro phrases, and long sentences repeated many times."""
    counts = {}
    for s in segments:
        k = _norm(s["text"])
        counts[k] = counts.get(k, 0) + 1
    out, removed, last = [], 0, None
    for s in segments:
        k = _norm(s["text"])
        repeated = counts[k] >= 4 and len(k.split()) >= 5
        soft = SOFT.search(s["text"]) and counts[k] >= 2
        if HALLUCINATIONS.search(s["text"]) or soft or repeated or (k == last and len(k.split()) >= 3):
            removed += 1
            continue
        out.append(s)
        last = k
    return out, removed


def detect_language(p, info, binary, model):
    """Majority vote of whisper's language detection on 3 samples (25/50/75% of the video)."""
    votes = {}
    for f in (.25, .5, .75):
        at = max(0.0, info["duration"] * f - 15)
        with tempfile.TemporaryDirectory(dir=e.TMP) as tmp:
            wav = Path(tmp) / "d.wav"
            _audio(p, at, min(info["duration"], at + 30), wav)
            r = subprocess.run([binary, "-m", model, "-f", str(wav), "-l", "auto", "-dl"], capture_output=True,
                               stdin=subprocess.DEVNULL, timeout=600, text=True, errors="replace")
        m = re.search(r"auto-detected language:\s*(\w+)\s*\(p\s*=\s*([\d.]+)", r.stderr + r.stdout)
        if m and float(m[2]) >= .5:
            votes[m[1]] = votes.get(m[1], 0) + 1
    return max(votes, key=votes.get) if votes else ""


def capabilities():
    w = whisper_setup()
    return {"whisper": bool(w), "whisper_model": Path(w[1]).name if w else "", "vad": bool(vad_model()),
            "gpu": platform.system() == "Darwin"}


def _audio(p, start, end, out):
    e.ff("-ss", start, "-threads", e.THREADS, *e.source(p), "-t", round(end - start, 3), "-map", "0:a:0",
         "-vn", "-ac", 1, "-ar", 16000, "-c:a", "pcm_s16le", out, timeout=900)


def _clean(text):
    text = " ".join(str(text).split())
    # whisper.cpp marks non-speech as [Music], (applause) ...; keep real words only.
    if not text or (text[0] in "[(" and text[-1] in "])"):
        return ""
    return text[:600]


def chunks(ranges, size):
    for a, b in ranges:
        while a < b - .05:
            yield a, min(b, a + size)
            a = min(b, a + size)


def local(p, info, ranges, language="auto", progress=lambda *_: None, checkpoint=None):
    """Transcribe source ranges with whisper.cpp; returns segments in absolute source seconds."""
    setup = whisper_setup()
    if not setup:
        raise ValueError("Chưa có Whisper.cpp trên máy. Chạy script cài đặt cho Mac hoặc dùng API.")
    if not info["audio"]:
        raise ValueError("Video không có âm thanh.")
    if language not in LANGUAGES:
        raise ValueError("Ngôn ngữ không hợp lệ.")
    binary, model = setup
    parts = list(chunks(ranges, CHUNK))
    total = sum(b - a for a, b in parts) or 1
    done, segments = 0, []
    for a, b in parts:
        progress(done / total, f"Whisper đang nghe {e.clock(a)} / {e.clock(info['duration'])}")
        with tempfile.TemporaryDirectory(dir=e.TMP) as tmp:
            wav, base = Path(tmp) / "a.wav", Path(tmp) / "out"
            _audio(p, a, b, wav)
            # -mc 0: don't feed the previous text back in (stops one invented line repeating forever);
            # -sns: suppress non-speech tokens; VAD: skip music/silence entirely when the model is present.
            args = [binary, "-m", model, "-f", str(wav), "-l", language, "-oj", "-of", str(base), "-np", "-pp",
                    "-t", str(max(2, e.THREADS)), "-mc", "0", "-sns"]
            if vad_model():
                args += ["--vad", "-vm", vad_model()]
            # Read whisper's own progress so long chunks don't sit at the same percentage.
            proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                    text=True, errors="replace")
            tail = []
            for line in proc.stderr:
                tail = (tail + [line])[-8:]
                m = re.search(r"progress\s*=\s*(\d+)%", line)
                if m:
                    f = (done + (b - a) * int(m[1]) / 100) / total
                    progress(f, f"Whisper đang nghe {e.clock(a + (b - a) * int(m[1]) / 100)} / {e.clock(info['duration'])}")
            if proc.wait(timeout=3 * 3600) or not (base.with_suffix(".json")).is_file():
                raise ValueError("Whisper.cpp lỗi: " + "".join(tail)[-300:])
            data = json.loads(base.with_suffix(".json").read_text(encoding="utf-8", errors="replace"))
        for s in data.get("transcription", []):
            text = _clean(s.get("text", ""))
            off = s.get("offsets") or {}
            if not text or "from" not in off:
                continue
            s0 = a + off["from"] / 1000
            s1 = min(b, a + max(off.get("to", off["from"]), off["from"] + 200) / 1000)
            segments.append({"start": round(s0, 3), "end": round(s1, 3), "text": text})
        done += b - a
        segments, _ = clean(segments)
        if checkpoint:
            checkpoint(list(segments), b)
    return segments


def remote(p, info, ranges, provider, key, model=None, progress=lambda *_: None):
    """Fallback: send 30 s audio chunks to the provider's /audio/transcriptions (coarse timestamps)."""
    from openai import APIError
    if not info["audio"]:
        raise ValueError("Video không có âm thanh.")
    parts = list(chunks(ranges, 30))
    if len(parts) > 480:
        raise ValueError("Tối đa 480 đoạn 30 giây (4 giờ) mỗi lần.")
    model = model or e.PROVIDERS[provider]["transcribe"]
    segments = []
    with e.client(provider, key, 120) as c:
        for i, (a, b) in enumerate(parts):
            progress(i / len(parts), f"Nhận dạng lời nói qua API {i+1}/{len(parts)}")
            with tempfile.TemporaryDirectory(dir=e.TMP) as tmp:
                wav = Path(tmp) / "audio.wav"
                _audio(p, a, b, wav)
                try:
                    with wav.open("rb") as f:
                        r = c.audio.transcriptions.create(model=model, file=f)
                except APIError as exc:
                    raise ValueError(f"API phiên âm lỗi {getattr(exc, 'status_code', '')}. "
                                     "Kiểm tra model phiên âm, key và số dư.") from None
            text = _clean(getattr(r, "text", "") or "")
            if text:
                segments.append({"start": round(a, 3), "end": round(b, 3), "text": text})
    return clean(segments)[0]



def for_timeline(segments, clips):
    """Map source segments onto the edited timeline; returns SRT text and line count."""
    lines, elapsed = [], 0.0
    for c in clips:
        for s in segments:
            a, b = max(s["start"], c["start"]), min(s["end"], c["end"])
            if b - a < .25:
                continue
            t0, t1 = elapsed + a - c["start"], elapsed + b - c["start"]
            lines.append(f"{len(lines)+1}\n{e.srt_time(t0)} --> {e.srt_time(t1)}\n{s['text']}\n")
        elapsed += c["end"] - c["start"]
    return "\n".join(lines), len(lines)


def srt(segments):
    return "\n".join(f"{i+1}\n{e.srt_time(s['start'])} --> {e.srt_time(s['end'])}\n{s['text']}\n"
                     for i, s in enumerate(segments))


def window_text(segments, a, b, relative=True, limit=2500):
    """Transcript lines inside [a,b] for prompts: '[3.2-6.8] text'."""
    out, n = [], 0
    for s in segments:
        if s["end"] <= a or s["start"] >= b:
            continue
        x, y = max(s["start"], a), min(s["end"], b)
        if relative:
            x, y = x - a, y - a
        line = f"[{x:.1f}-{y:.1f}] {s['text']}"
        n += len(line)
        if n > limit:
            break
        out.append(line)
    return "\n".join(out)
