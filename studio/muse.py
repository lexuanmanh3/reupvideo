"""Muse web (muse.ai) video generation with the user's own signed-in account.

The browser work is done by muse2api (github.com/czg86389-hub/muse2api, MIT), pinned to one reviewed commit by
05-chay-tren-mac.sh. Studio starts it only when needed, on 127.0.0.1 with a random port and key, and
stops it on exit. The person signs in on the real muse.ai page in a separate Chrome window: Studio never
sees the password, and only the muse.ai cookies are kept, on this machine.
"""
import atexit
import base64
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import engine as e

HERE = Path(__file__).resolve().parent
CODE = Path(os.environ.get("STUDIO_MUSE_CODE", HERE.parent / "muse2api"))
PYTHON = Path(os.environ.get("STUDIO_MUSE_PYTHON", HERE.parent / ".venv-muse/bin/python"))
DATA = Path(os.environ.get("STUDIO_MUSE_DATA", HERE.parent / "muse-data"))
CHROMES = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
           str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
SITE = "https://muse.ai/"
MIN_SECONDS, MAX_SECONDS = 4, 30  # what Muse Video accepts for one clip
SEGMENT_TIMEOUT = 900
LOCK = threading.RLock()
SERVER = {"proc": None, "base": "", "key": ""}
LOGIN = {"proc": None}


def chrome():
    found = os.environ.get("STUDIO_CHROME") or next((c for c in CHROMES if os.path.isfile(c)), "")
    return found if found and os.path.isfile(found) else ""


def installed():
    return (CODE / "app.py").is_file() and PYTHON.is_file()


def stored_account():
    """Label and health of the saved account, read without starting muse2api. Never returns cookies."""
    try:
        accounts = json.loads((DATA / "data/accounts.json").read_text(encoding="utf-8"))
        a = next(x for x in accounts if x.get("cookies"))
        q = a.get("quota") or {}
        return {"quota": {k: q.get(k) for k in ("weekly_used_pct", "weekly_reset", "extra_left", "checked_at")} if q else None,
                "ok": a.get("ok"), "note": explain(a["note"]) if a.get("ok") is False and a.get("note") else ""}
    except (OSError, ValueError, StopIteration, AttributeError, TypeError):
        return None


def status():
    return {"installed": installed(), "chrome": bool(chrome()), "login_open": alive(LOGIN["proc"]),
            "account": stored_account()}


def alive(proc):
    return bool(proc and proc.poll() is None)


def ready():
    if not installed():
        raise ValueError("Chưa cài phần Muse web. Dừng Studio (Ctrl+C) rồi chạy lại: bash 05-chay-tren-mac.sh")
    if not chrome():
        raise ValueError("Cần Google Chrome để dùng Muse web. Cài tại google.com/chrome rồi thử lại.")


# ---------------------------------------------------------------- muse2api process
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start():
    with LOCK:
        if alive(SERVER["proc"]):
            return
        ready()
        DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
        port, key = free_port(), "m2a_" + secrets.token_hex(24)
        env = {k: v for k, v in os.environ.items() if not k.startswith("MUSE2API_")}
        env.update(MUSE2API_HOME=str(DATA), MUSE2API_PROFILE_ROOT=str(DATA / "profiles"), MUSE2API_HOST="127.0.0.1",
                   MUSE2API_PORT=str(port), MUSE2API_KEY=key, MUSE2API_CHROMIUM=chrome(),
                   MUSE2API_CDP_PORT=str(free_port()), MUSE2API_CONCURRENCY="1",
                   MUSE2API_MANAGED_DEPLOYMENT="1",  # no self-update: only the reviewed commit runs
                   MUSE2API_MEDIA_RETENTION_DAYS="7", PYTHONDONTWRITEBYTECODE="1")
        with (DATA / "muse2api.log").open("wb") as log:
            proc = subprocess.Popen([str(PYTHON), "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port),
                                     "--no-access-log"], cwd=CODE, env=env, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        SERVER.update(proc=proc, base=f"http://127.0.0.1:{port}", key=key)
        for _ in range(120):
            if not alive(proc):
                break
            try:
                with urllib.request.urlopen(SERVER["base"] + "/healthz", timeout=2):
                    return
            except OSError:
                time.sleep(.5)
        stop()
        raise ValueError("Phần Muse web không khởi động được. Xem muse-data/muse2api.log.")


def end(proc, wait=15):
    """Stop a process started here, then whatever is left of its group (muse2api's hidden Chrome)."""
    if not proc:
        return
    if alive(proc):
        proc.terminate()
        try:
            proc.wait(wait)
        except subprocess.TimeoutExpired:
            pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait(5)


def stop():
    with LOCK:
        end(SERVER["proc"])
        SERVER["proc"] = None


@atexit.register
def shutdown():
    end(LOGIN["proc"], 5)
    end(SERVER["proc"], 8)


def request(method, path, body=None, timeout=60):
    req = urllib.request.Request(SERVER["base"] + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + SERVER["key"], "Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)


def call(method, path, body=None, timeout=60):
    try:
        with request(method, path, body, timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        raise ValueError(explain(exc.read(2000).decode("utf-8", "replace"))) from None
    except (OSError, ValueError):
        raise ValueError("Mất kết nối với phần Muse web trên máy. Thử lại.") from None


# muse2api reports errors in Chinese; first match wins.
ERRORS = (
    (("额度面板", "额度查询", "设置"), "Không đọc được lượt dùng từ trang Muse. Bạn vẫn tạo video bình thường, hoặc xem trong Settings của muse.ai."),
    (("额度", "冷却"), "Tài khoản Muse đã hết lượt tạo video hoặc đang phải chờ. Các đoạn đã xong vẫn được giữ, hôm sau bấm tạo lại để làm tiếp."),
    (("过载", "503", "暂时不可用"), "Muse đang quá tải. Thử lại sau ít phút."),
    (("仅返回文本", "拒绝"), "Muse không tạo video mà chỉ trả lời bằng chữ. Có thể prompt bị từ chối, hãy sửa rồi thử lại."),
    (("网络", "网关连接"), "Không kết nối được muse.ai. Kiểm tra mạng rồi thử lại."),
    (("登录", "401", "认证", "没有可用账号", "没有可用的生成账号", "cookie", "One-Tap"),
     "Phiên đăng nhập Muse đã hết hạn. Bấm Đăng nhập Muse để đăng nhập lại."),
    (("assigned",), "Tài khoản này chưa dùng được Muse. Mở muse.ai bằng Chrome để xem trang báo gì (có thể chưa hỗ trợ khu vực của bạn)."),
    (("超时", "时限"), "Muse không trả video kịp thời gian chờ. Mở muse.ai xem video đã có chưa trước khi tạo lại."),
    (("参考",), "Muse không nhận khung hình nối đoạn. Bỏ tick Nối liền mạch rồi thử lại."),
    (("Chromium", "浏览器"), "Không mở được Chrome chạy ngầm. Đóng bớt ứng dụng rồi thử lại."),
)


def explain(text):
    text = str(text or "")
    for words, message in ERRORS:
        if any(w in text for w in words):
            return message
    return "Muse báo lỗi: " + text[:250]


# ---------------------------------------------------------------- sign-in
def login_open():
    """Open muse.ai in a plain Chrome window with its own profile; the person signs in there."""
    with LOCK:
        ready()
        if alive(LOGIN["proc"]):
            return
        profile = DATA / "login"
        shutil.rmtree(profile, ignore_errors=True)
        profile.mkdir(mode=0o700, parents=True)
        LOGIN["proc"] = subprocess.Popen([chrome(), f"--user-data-dir={profile}", "--no-first-run",
                                          "--no-default-browser-check", "--new-window", SITE],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         start_new_session=True)


def login_cancel():
    with LOCK:
        end(LOGIN["proc"])
        LOGIN["proc"] = None
        shutil.rmtree(DATA / "login", ignore_errors=True)


def login_finish(progress=lambda *_: None):
    """Close the sign-in window, move its muse.ai cookies to muse2api and check the session for real."""
    ready()
    profile = DATA / "login"
    if not profile.is_dir():
        raise ValueError("Hãy bấm Đăng nhập Muse trước.")
    progress(.1, "Đang lưu phiên đăng nhập Muse")
    end(LOGIN["proc"])
    LOGIN["proc"] = None
    r = subprocess.run([str(PYTHON), str(HERE / "muse_cookies.py"), chrome(), str(profile)],
                       capture_output=True, text=True, timeout=120)
    try:
        found = json.loads(r.stdout)
    except ValueError:
        raise ValueError("Không đọc được phiên đăng nhập từ Chrome. Bấm Đăng nhập Muse và thử lại.") from None
    if "hatch_sess" not in found["cookies"]:
        raise ValueError("Chưa thấy đăng nhập Muse. Bấm Đăng nhập Muse lại, đăng nhập tới khi thấy khung chat rồi mới bấm Tôi đã đăng nhập xong.")
    progress(.3, "Đang khởi động phần Muse web")
    start()
    old = [a["id"] for a in call("GET", "/admin/accounts")["accounts"]]
    new = call("POST", "/admin/accounts", {"label": "Studio", **found})["added"][0]["id"]
    for aid in old:
        if aid != new:
            call("DELETE", "/admin/accounts/" + aid)
    shutil.rmtree(profile, ignore_errors=True)
    progress(.5, "Đang mở thử muse.ai bằng tài khoản vừa đăng nhập")
    result = call("POST", f"/admin/accounts/{new}/test", timeout=400)
    if not result.get("ok"):
        raise ValueError(explain(result.get("message")))


def refresh_quota():
    """Read the usage figures from Muse's Settings page (about 10 s). Costs nothing."""
    if not stored_account():
        raise ValueError("Chưa đăng nhập Muse. Bấm Đăng nhập Muse trước.")
    start()
    aid = call("GET", "/admin/accounts")["accounts"][0]["id"]
    call("POST", f"/admin/accounts/{aid}/quota", timeout=300)


def logout():
    """Forget the account on this machine: cookies, browser profiles and downloaded copies."""
    login_cancel()
    stop()
    if DATA.is_dir():
        shutil.rmtree(DATA)


# ---------------------------------------------------------------- generation
def seconds_for(segment):
    return max(MIN_SECONDS, min(MAX_SECONDS, round(segment["end"] - segment["start"])))


def job_key(segments, ratio, chain):
    raw = json.dumps([[s["text"], seconds_for(s)] for s in segments] + [ratio, bool(chain)], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def last_frame(path):
    """JPEG of the end of a clip, used as the first frame of the next one."""
    at = max(0, e.probe(path)["duration"] - .15)
    return e.ff("-ss", round(at, 3), *e.source(path), "-map", "0:v:0", "-frames:v", 1, "-c:v", "mjpeg", "-q:v", 2,
                "-f", "image2pipe", "-", timeout=60)


def generate(segments, ratio, chain, folder, stem, done, checkpoint, progress=lambda *_: None):
    """One clip per segment. `done` holds file names already made by an interrupted run of the same job."""
    if not stored_account():
        raise ValueError("Chưa đăng nhập Muse. Bấm Đăng nhập Muse trước.")
    progress(0, "Đang khởi động phần Muse web")
    start()
    files = [folder / n for n in done]
    total = len(segments)
    for i in range(len(files), total):
        body = {"prompt": segments[i]["text"], "duration": seconds_for(segments[i]), "aspect_ratio": ratio,
                "timeout": SEGMENT_TIMEOUT}
        if chain and files:
            body["image"] = "data:image/jpeg;base64," + base64.b64encode(last_frame(files[-1])).decode()
        label = f"Muse đang tạo đoạn {i+1}/{total}"
        progress(i / total, label)
        try:
            job = call("POST", "/v1/videos", body)
            started = time.monotonic()
            while job["status"] in ("queued", "processing"):
                if time.monotonic() - started > SEGMENT_TIMEOUT + 300:
                    raise ValueError(explain("超时"))
                time.sleep(4)
                job = call("GET", "/v1/videos/" + job["id"])
                waited = int(time.monotonic() - started)
                progress((i + min(.95, job.get("progress", 0) / 100)) / total, f"{label} · {waited // 60}:{waited % 60:02d}")
            if job["status"] != "completed":
                raise ValueError(explain(job.get("error")))
            out = folder / f"{stem}-seg{i+1}.mp4"
            tmp = out.with_suffix(".part")
            try:
                with request("GET", f"/v1/videos/{job['id']}/content", timeout=300) as r, tmp.open("wb") as f:
                    shutil.copyfileobj(r, f)
                e.probe(tmp)
                tmp.replace(out)
            except OSError:
                raise ValueError("Tải video từ phần Muse web không xong.") from None
            finally:
                tmp.unlink(missing_ok=True)
        except ValueError as exc:
            kept = f" Đã giữ {len(files)} đoạn xong, bấm tạo lại để làm tiếp từ đoạn {i+1}." if files else ""
            raise ValueError(f"Đoạn {i+1}/{total}: {exc}{kept}") from None
        files.append(out)
        checkpoint([f.name for f in files])
    return files
