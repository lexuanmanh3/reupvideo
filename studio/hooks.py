"""Offline hook finder: combines speech (transcript), loudness and visual cuts. No API calls."""
import math
import re
from bisect import bisect_left, bisect_right
from statistics import median

import engine as e

PHRASES = [
    # Vietnamese
    "tại sao", "vì sao", "bí mật", "sự thật", "không ai", "đừng", "bạn có biết", "lý do", "bất ngờ", "sốc",
    "thật ra", "thực ra", "cực kỳ", "nhất", "mẹo", "sai lầm", "cảnh báo", "quan trọng", "hãy xem", "chưa từng",
    "kinh khủng", "tuyệt vời", "nguy hiểm", "kết quả", "không thể tin", "điều gì", "thế nào", "làm sao",
    "cuối cùng", "đột nhiên", "trời ơi", "ôi", "chú ý", "đáng sợ", "miễn phí", "triệu", "tỷ",
    # English
    "why", "secret", "truth", "nobody", "never", "don't", "did you know", "the reason", "shocking", "actually",
    "mistake", "warning", "how to", "watch this", "best", "worst", "insane", "crazy", "finally", "wait",
]
PHRASE_RE = re.compile("|".join(r"(?<!\w)" + re.escape(x) + r"(?!\w)" for x in PHRASES), re.IGNORECASE)
NUMBER_RE = re.compile(r"\d")


def loudness(p, info, progress=lambda *_: None):
    """Per-second RMS level (dBFS) for the first audio stream."""
    if not info["audio"]:
        return []
    duration = info["duration"]
    levels = []
    for i in range(math.ceil(duration / 1800)):
        offset = i * 1800
        length = min(1800, duration - offset)
        progress(offset / duration, f"Đo âm lượng {e.clock(offset)} / {e.clock(duration)}")
        raw = e.ff("-ss", offset, "-threads", e.THREADS, *e.source(p), "-t", length, "-map", "0:a:0", "-vn",
                   "-ac", 1, "-ar", 8000, "-af",
                   "asetnsamples=n=8000:p=0,astats=metadata=1:reset=1,"
                   "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-",
                   "-f", "null", "-", timeout=1800).decode("utf-8", "replace")
        for m in re.finditer(r"RMS_level=(-?[\d.]+|-inf)", raw):
            levels.append(-90.0 if m[1] == "-inf" else max(-90.0, float(m[1])))
    return [round(x, 1) for x in levels[:math.ceil(duration)]]


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _words(text):
    return len(text.split())


def snap(a, b, segments, duration, min_len=4, max_len=15):
    """Move a hook to sentence boundaries: start at a segment start, end at a segment end."""
    if not segments:
        return a, b
    starts = [s["start"] for s in segments]
    i = bisect_right(starts, a + 1.5) - 1
    if i >= 0 and segments[i]["end"] > a - .5 and a - segments[i]["start"] <= 2.5:
        a = segments[i]["start"]
    best = None
    for s in segments[max(0, i):]:
        if s["start"] > a + max_len:
            break
        if s["end"] - a >= min_len:
            if best is None or abs(s["end"] - b) < abs(best - b):
                best = s["end"]
    if best is not None and best - a <= max_len + 1:
        b = best
    b = min(duration, max(b, a + 1))
    return round(a, 3), round(b, 3)


def find(info, scenes, transcript, levels, limit=30, window=30):
    duration = info["duration"]
    transcript = sorted(transcript or [], key=lambda s: s["start"])
    cuts = sorted(s["start"] for s in scenes[1:]) if scenes else []
    voiced = [x for x in levels or [] if x > -60]
    med = median(voiced) if voiced else None
    starts_t = [s["start"] for s in transcript]

    candidates = {round(s["start"], 1) for s in transcript}
    candidates |= {round(c, 1) for c in cuts}
    if not candidates:
        candidates = {float(x) for x in range(0, int(duration), 5)}
    candidates = sorted(c for c in candidates if c < duration - 3)

    def text_in(a, b):
        i = bisect_left(starts_t, a - 30)
        return " ".join(s["text"] for s in transcript[i:] if s["start"] < b and s["end"] > a)

    scored = []
    for a in candidates:
        reasons, score = [], 0.0
        first = text_in(a, a + 8)
        hook_text = text_in(a, a + 12)
        if transcript:
            wps = _words(first) / 8
            score += 25 * min(1, wps / 3)
            if wps >= 2:
                reasons.append(f"nói dồn dập ({wps:.1f} từ/giây)")
            phrases = {m.lower() for m in PHRASE_RE.findall(hook_text)}
            score += 25 * min(1, len(phrases) / 2)
            if phrases:
                reasons.append("có từ khóa gây tò mò: " + ", ".join(sorted(phrases)[:4]))
            if "?" in first or "!" in first:
                score += 8
                reasons.append("mở bằng câu hỏi/cảm thán")
            if NUMBER_RE.search(first):
                score += 4
                reasons.append("có con số")
            if a in starts_t or any(abs(a - x) < .05 for x in starts_t[bisect_left(starts_t, a - .1):][:2]):
                score += 4
        if levels and med is not None:
            loud = _mean(levels[int(a):int(a) + 5])
            if loud is not None:
                diff = loud - med
                score += 20 * min(1, max(0, (diff + 3) / 12))
                if diff >= 4:
                    reasons.append(f"âm lượng cao hơn trung bình {diff:.0f} dB")
                if loud < med - 15:
                    score -= 15
        n_cuts = bisect_right(cuts, a + 15) - bisect_left(cuts, a)
        score += 15 * min(1, n_cuts / 4)
        if n_cuts >= 2:
            reasons.append(f"{n_cuts} lần chuyển cảnh trong 15 giây")
        if not transcript and not levels:
            score += 10 * min(1, n_cuts / 2)
        hs, he = snap(a, min(duration, a + 8), transcript, duration)
        end = min(duration, hs + window)
        scored.append({"start": round(hs, 3), "end": round(end, 3), "hook_start": hs, "hook_end": min(he, end),
                       "score": round(max(0, min(100, score)), 1), "source": "local",
                       "description": (hook_text or text_in(hs, end))[:300] or "Không có lời thoại; chọn theo hình ảnh và âm lượng.",
                       "reason": "; ".join(reasons) or "Điểm thấp: ít tín hiệu nổi bật."})

    scored.sort(key=lambda x: -x["score"])
    kept = []
    for c in scored:
        if all(abs(c["start"] - k["start"]) >= window for k in kept):
            kept.append(c)
        if len(kept) >= limit:
            break
    return kept


def windows_from_hooks(hooks, duration, count):
    """30 s analysis windows centred on the best local hooks, for cheaper AI review."""
    out = []
    for h in sorted(hooks, key=lambda x: -x["score"]):
        a = max(0.0, min(h["hook_start"] - 3, duration - 30))
        b = min(duration, a + 30)
        if all(b <= x or a >= y for x, y in out):
            out.append((round(a, 3), round(b, 3)))
        if len(out) >= count:
            break
    return sorted(out)
