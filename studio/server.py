"""Loopback-only browser studio, run without host Docker access."""
import json
import os
import re
import secrets
import shutil
import signal
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, quote, unquote
import engine as e
import hooks as hk
import speech
import reframe
import prompts as pr
import muse
import films

HERE = Path(__file__).resolve().parent
WORK = Path(os.environ.get("STUDIO_WORKSPACE", "/work")).resolve()
ROOT = WORK / "studio-projects"
FILMS = WORK / "studio-films"
PORT = int(os.environ.get("STUDIO_PORT", "7860"))
TOKEN = secrets.token_urlsafe(32)
LOCK = threading.RLock()
THUMB_LOCK = threading.BoundedSemaphore(2)
JOB = {"running": False, "progress": 0, "message": "", "project": None, "error": ""}
MAX_UPLOAD = 20 * 1024**3
ID = re.compile(r"[a-f0-9]{32}\Z")
CAPS = speech.capabilities() | {"face": reframe.available(), "encoder": "VideoToolbox" if e.hw_encoder() else "CPU",
                                 "burn": e.burn_backend(), "version": 5}
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"), "/film.js": ("film.js", "text/javascript; charset=utf-8"), "/style.css": ("style.css", "text/css; charset=utf-8")}


def safe_file(p):
    p = Path(p)
    if not p.is_relative_to(WORK):
        raise ValueError("Tệp không thuộc workspace.")
    for part in (p, *p.parents):
        if part == WORK:
            break
        if part.is_symlink():
            raise ValueError("Không hỗ trợ liên kết tượng trưng.")
    if not p.is_file():
        raise ValueError("Không tìm thấy tệp.")
    return p


def safe_dir(p):
    if p.is_symlink() or not p.is_dir() or not p.resolve().is_relative_to(WORK):
        raise ValueError("Thư mục dự án không hợp lệ.")
    return p


def project_dir(pid):
    if not isinstance(pid, str) or not ID.fullmatch(pid):
        raise ValueError("Mã dự án không hợp lệ.")
    return safe_dir(ROOT / pid)


def load(pid):
    p = project_dir(pid)
    return json.loads(safe_file(p/"project.json").read_text(encoding="utf-8"))


def save(d):
    p = project_dir(d["id"])
    tmp = p / f"meta-{uuid.uuid4().hex}.tmp"
    try:
        with tmp.open("x", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, p/"project.json")
    finally:
        tmp.unlink(missing_ok=True)


def signature(p):
    s = p.stat()
    return [s.st_size, s.st_mtime_ns]


def video(d):
    p = safe_file(WORK / d["source"])
    if signature(p) != d["signature"]:
        raise ValueError("Tệp nguồn đã thay đổi. Hãy mở lại thành dự án mới.")
    return p


def make_project(pid, p, name):
    info = e.probe(p)
    d = {"id": pid, "name": name[:200], "source": str(p.relative_to(WORK)), "signature": signature(p),
         "info": info, "scenes": [], "reviews": [], "plan": [{"start":0,"end":info["duration"]}],
         "ratio":"16:9", "fit":"pad", "exports":[], "review_count":0, "plan_source":"manual", "subtitles":None}
    save(d)
    return d


def projects():
    out=[]
    for p in sorted(ROOT.iterdir(),key=lambda p:p.stat().st_mtime,reverse=True):
        if ID.fullmatch(p.name) and not p.is_symlink() and (p/"project.json").is_file():
            try:
                d=load(p.name)
                out.append({"id":d["id"],"name":d["name"],"duration":d["info"]["duration"]})
            except (ValueError,OSError,KeyError):
                continue
        if len(out)>=100:
            break
    return out


def workspace_videos():
    return [{"name": p.name, "bytes":p.stat().st_size} for p in sorted(WORK.iterdir())
            if p.suffix.lower() in e.VIDEO_EXTS and p.is_file() and not p.is_symlink()][:200]


def available():
    if JOB["running"]:
        raise ValueError("Đang có một tác vụ chạy. Chờ hoàn tất.")


def begin(pid, label, task):
    with LOCK:
        available()
        JOB.update(running=True, progress=0, message=label, project=pid,error="")
    def progress(f, message):
        with LOCK:
            JOB.update(progress=max(0,min(1,f)), message=message)
    def worker():
        try:
            task(progress)
            with LOCK:
                JOB.update(progress=1,message="Hoàn thành",running=False)
        except (ValueError,OSError) as exc:
            with LOCK:
                JOB.update(running=False,error=str(exc)[:500],message="Chưa hoàn thành")
        except Exception:
            with LOCK:
                JOB.update(running=False,error="Tác vụ gặp lỗi nội bộ. Kiểm tra định dạng, dung lượng và Docker.",message="Chưa hoàn thành")
    threading.Thread(target=worker, daemon=True).start()


def textval(x, limit):
    if not isinstance(x,str):
        raise ValueError("Văn bản không hợp lệ.")
    return x[:limit]


def api_key(body):
    key = textval(body.get("key"), 512).strip()
    if len(key)<10 or any(ord(c)<33 or ord(c)>126 for c in key):
        raise ValueError("API key không hợp lệ.")
    return key


def remote_settings(body):
    provider=e.provider_of(body.get("provider","openrouter"))
    if body.get("consent") is not True:
        raise ValueError(f"Cần xác nhận cho phép gửi dữ liệu lên {e.PROVIDERS[provider]['name']}.")
    return api_key(body), provider


def model_name(body):
    model=textval(body.get("model") or e.DEFAULT_MODEL,150).strip()
    if not e.MODEL_RE.fullmatch(model):
        raise ValueError("Tên model không hợp lệ.")
    return model


def burn_text(d, body, clips):
    """SRT text to burn into the video, from the saved transcript, when the user asked for it."""
    if body.get("burn") is not True:
        return None
    if not CAPS["burn"]:
        raise ValueError("FFmpeg trên máy này không có bộ lọc phụ đề (libass).")
    if not d.get("transcript"):
        raise ValueError("Cần tạo lời thoại trước khi đốt phụ đề vào video.")
    text,n=speech.for_timeline(d["transcript"],clips)
    return text if n else None


def side_file(pid, name):
    """Small per-project JSON cache kept out of project.json (loudness curve)."""
    return project_dir(pid)/name


def action(pid, name, body):
    with LOCK:
        available()
        d = load(pid)
        p = video(d)
        if name=="plan":
            d["plan"]=e.normalize_plan(body.get("clips"),d["info"]["duration"])
            ratio,fit=body.get("ratio"),body.get("fit")
            if ratio not in e.RATIOS or fit not in e.FITS:
                raise ValueError("Khung hình không hợp lệ.")
            d.update(ratio=ratio,fit=fit,plan_source="manual")
            save(d)
        elif name=="suggest":
            kind=body.get("kind")
            local=d.get("hooks") or []
            if not d["scenes"] and not d["reviews"] and not local:
                raise ValueError("Hãy quét cảnh, tìm hook hoặc phân tích AI trước.")
            ranked=d["reviews"] or (local if kind=="short" else [])
            d["plan"]=e.suggest(d["info"]["duration"],d["scenes"],ranked,body.get("target"),kind)
            d["plan_source"]="ai" if d["reviews"] else "hooks" if ranked else "heuristic"
            d["ratio"]="9:16" if kind=="short" else "16:9"
            save(d)
        elif name=="scan":
            sensitivity=e.number(body.get("sensitivity",10),3,40)
            def task(progress):
                d["scenes"]=e.scene_scan(p,d["info"]["duration"],progress,sensitivity)
                video(d)
                save(d)
            begin(pid,"Đang quét cảnh",task)
        elif name=="review":
            key,provider=remote_settings(body)
            count=int(e.number(body.get("count",8),1,480))
            model=model_name(body)
            goal=textval(body.get("goal","Tìm hook và nội dung đáng giữ lại"),800)
            media=body.get("media","auto")
            if media not in ("auto","video","frames"):
                raise ValueError("Chế độ gửi không hợp lệ.")
            sampling=body.get("sampling","uniform")
            duration=d["info"]["duration"]
            if sampling=="hooks":
                if not d.get("hooks"):
                    raise ValueError("Hãy bấm Tìm hook trên máy trước khi chọn chế độ ưu tiên hook.")
                windows=hk.windows_from_hooks(d["hooks"],duration,count)
            elif sampling=="uniform":
                windows=e.sample_windows(duration,count)
            else:
                raise ValueError("Cách chọn đoạn không hợp lệ.")
            transcript=d.get("transcript")
            def task(progress):
                def checkpoint(reviews):
                    video(d)
                    d.update(reviews=reviews,review_count=len(reviews),review_state="partial")
                    save(d)
                d["reviews"]=e.ai_review(p,windows,key,model,goal,provider,media,transcript,progress,checkpoint)
                d["review_count"]=len(d["reviews"])
                d["review_state"]="complete"
                video(d)
                save(d)
            begin(pid,"Đang phân tích bằng AI",task)
        elif name=="transcript":
            language=body.get("language","auto")
            if language not in speech.LANGUAGES:
                raise ValueError("Ngôn ngữ không hợp lệ.")
            use=body.get("use","local")
            if use=="local":
                if not speech.whisper_setup():
                    raise ValueError("Máy này chưa có Whisper.cpp. Dùng bản chạy trực tiếp trên Mac hoặc chọn phiên âm qua API.")
                key=provider=None
            elif use=="api":
                key,provider=remote_settings(body)
            else:
                raise ValueError("Cách phiên âm không hợp lệ.")
            if not d["info"]["audio"]:
                raise ValueError("Video không có âm thanh.")
            filename="transcript-"+uuid.uuid4().hex[:12]+".srt"
            partial=d.get("transcript_partial") or {}
            resume=partial if use=="local" and partial.get("language")==language and partial.get("signature")==d["signature"] else {}
            def task(progress):
                start=float(resume.get("until",0))
                before=list(resume.get("segments",[]))
                ranges=[(start,d["info"]["duration"])]
                def checkpoint(segs,until):
                    video(d)
                    d["transcript_partial"]={"segments":before+segs,"until":until,"language":language,"signature":d["signature"]}
                    save(d)
                note=""
                if use=="local" and not start:
                    progress(0,"Đang nhận diện ngôn ngữ")
                    found=speech.detect_language(p,d["info"],*speech.whisper_setup())
                    names={"vi":"tiếng Việt","en":"tiếng Anh","zh":"tiếng Trung","ja":"tiếng Nhật","ko":"tiếng Hàn","th":"tiếng Thái"}
                    if found and language!="auto" and found!=language:
                        note=f"Cảnh báo: video có vẻ nói {names.get(found,found)}, nhưng bạn chọn {names.get(language,language)}. Nếu lời thoại sai, chọn lại ngôn ngữ hoặc Tự nhận diện."
                    elif found:
                        note=f"Ngôn ngữ nhận diện: {names.get(found,found)}."
                if start:
                    progress(start/d["info"]["duration"],f"Tiếp tục lời thoại từ {e.clock(start)}")
                segs=(before+speech.local(p,d["info"],ranges,language,
                        lambda f,m:progress((start+f*(d["info"]["duration"]-start))/d["info"]["duration"],m),checkpoint) if use=="local"
                      else speech.remote(p,d["info"],ranges,provider,key,progress=progress))
                d.pop("transcript_partial",None)
                segs,_=speech.clean(segs)
                d["transcript_note"]=note
                (project_dir(pid)/filename).write_text(speech.srt(segs),encoding="utf-8")
                video(d)
                d.update(transcript=segs,transcript_file=filename,transcript_lang=language if language!="auto" else "vi",
                         transcript_engine=("Whisper.cpp · "+speech.capabilities()["whisper_model"]) if use=="local" else e.PROVIDERS[provider]["name"]+" API")
                save(d)
            begin(pid,"Đang tạo lời thoại",task)
        elif name=="cleantranscript":
            if not d.get("transcript"):
                raise ValueError("Chưa có lời thoại để lọc.")
            segs,removed=speech.clean(d["transcript"])
            d["transcript"]=segs
            if d.get("transcript_file"):
                (project_dir(pid)/d["transcript_file"]).write_text(speech.srt(segs),encoding="utf-8")
            d["transcript_note"]=f"Đã lọc {removed} câu bịa hoặc lặp lại. Còn {len(segs)} câu."
            save(d)
        elif name=="hooks":
            def task(progress):
                cache=side_file(pid,"loudness.json")
                levels=None
                if cache.is_file():
                    try:
                        c=json.loads(cache.read_text())
                        if c.get("signature")==d["signature"]: levels=c["levels"]
                    except (ValueError,KeyError): levels=None
                if levels is None:
                    levels=hk.loudness(p,d["info"],lambda f,m:progress(f*.9,m))
                    cache.write_text(json.dumps({"signature":d["signature"],"levels":levels}))
                progress(.95,"Đang chấm điểm hook")
                video(d)
                d["hooks"]=hk.find(d["info"],d["scenes"],d.get("transcript"),levels)
                save(d)
            begin(pid,"Đang tìm hook trên máy",task)
        elif name=="aiplan":
            key,provider=remote_settings(body)
            kind=body.get("kind")
            target=e.number(body.get("target"),1,e.MAX_DURATION)
            model=model_name(body)
            goal=textval(body.get("goal","Dựng theo mạch nội dung"),800)
            if not d["reviews"]:
                raise ValueError("Hãy phân tích video bằng AI trước.")
            def task(progress):
                progress(.15,"Đang lập timeline theo nội dung")
                clips,note=e.ai_plan(d["info"]["duration"],d["reviews"],target,kind,key,model,goal,provider)
                video(d)
                d.update(plan=clips,plan_source="ai_story",plan_note=note,ratio="9:16" if kind=="short" else "16:9")
                save(d)
            begin(pid,"AI xây dựng timeline",task)
        elif name=="render":
            filename="edit-"+uuid.uuid4().hex[:12]+".mp4"
            subs=burn_text(d,body,d["plan"])
            def task(progress):
                result=e.render(p,d["info"],d["plan"],d["ratio"],d["fit"],project_dir(pid)/filename,progress,d["scenes"],subs)
                d["exports"].insert(0,{"filename":filename,"info":result,"ratio":d["ratio"],"fit":d["fit"],"burned":bool(subs)})
                save(d)
            begin(pid,"Đang xuất video",task)
        elif name=="batch":
            ratio,fit=body.get("ratio","9:16"),body.get("fit","crop")
            if ratio not in e.RATIOS or fit not in e.FITS:
                raise ValueError("Khung hình không hợp lệ.")
            if fit=="face" and not CAPS["face"]:
                raise ValueError("Máy này chưa có OpenCV/MediaPipe để bám mặt.")
            candidates=[{**r,"source":r.get("source","ai")} for r in d["reviews"]]+(d.get("hooks") or [])
            if not candidates:
                raise ValueError("Hãy bấm Tìm hook trên máy hoặc Phân tích AI trước.")
            shorts=e.plan_shorts(d["info"],candidates,d.get("transcript"),body.get("count",5),body.get("length",45))
            if not shorts:
                raise ValueError("Không tìm được đoạn phù hợp. Giảm độ dài hoặc số lượng Shorts.")
            burn=[burn_text(d,body,s["clips"]) for s in shorts]
            batch=uuid.uuid4().hex[:8]
            def task(progress):
                for i,sh in enumerate(shorts):
                    filename=f"short-{batch}-{i+1:02d}.mp4"
                    scaled=lambda f,m,i=i:progress((i+f)/len(shorts),f"Short {i+1}/{len(shorts)}: {m}")
                    result=e.render(p,d["info"],sh["clips"],ratio,fit,project_dir(pid)/filename,scaled,d["scenes"],burn[i])
                    srt=None
                    if d.get("transcript"):
                        text,n=speech.for_timeline(d["transcript"],sh["clips"])
                        if n:
                            srt=filename[:-4]+".srt"
                            (project_dir(pid)/srt).write_text(text,encoding="utf-8")
                    d["exports"].insert(0,{"filename":filename,"info":result,"ratio":ratio,"fit":fit,"burned":bool(burn[i]),
                        "batch":batch,"label":f"Short {i+1}/{len(shorts)} · {sh['score']:.0f} điểm","hook":sh["hook_text"][:200],
                        "clips":sh["clips"],"srt":srt})
                    video(d)
                    save(d)
            begin(pid,f"Đang tạo {len(shorts)} Shorts",task)
        elif name=="subtitle":
            use=body.get("use","local")
            transcript=d.get("transcript")
            key=provider=None
            language=body.get("language","auto")
            if language not in speech.LANGUAGES:
                raise ValueError("Ngôn ngữ không hợp lệ.")
            if transcript is None:
                if use=="local" and not speech.whisper_setup():
                    raise ValueError("Máy này chưa có Whisper.cpp. Chọn phụ đề qua API hoặc chạy bản cho Mac.")
                if use=="api":
                    key,provider=remote_settings(body)
                elif use!="local":
                    raise ValueError("Cách tạo phụ đề không hợp lệ.")
            filename="subtitle-"+uuid.uuid4().hex[:12]+".srt"
            def task(progress):
                count=e.subtitles(p,d["info"],d["plan"],project_dir(pid)/filename,transcript,use,provider,key,language,progress)
                d["subtitles"]={"filename":filename,"count":count}
                save(d)
            begin(pid,"Đang tạo phụ đề",task)
        elif name=="promptai":
            key,provider=remote_settings(body)
            model=model_name(body)
            variant,ratio=body.get("variant","normal"),body.get("ratio","9:16")
            duration=e.number(body.get("duration",10),2,180)
            if variant not in pr.VARIANTS or ratio not in e.RATIOS:
                raise ValueError("Kiểu hoặc tỷ lệ không hợp lệ.")
            context=pr.context_for(d,body.get("source","hook"))
            goal=textval(body.get("goal",""),600)
            language=textval(body.get("language","tiếng Việt"),40)
            def task(progress):
                progress(.2,"AI đang viết prompt 6 phần")
                fields=pr.ai_fill(provider,key,model,context or "(không có dữ liệu, tự sáng tác theo mục tiêu)",variant,duration,ratio,goal,language)
                video(d)
                d["video_prompt"]={"fields":fields,"variant":variant,"ratio":ratio,"duration":duration,
                                   "segments":pr.build(fields,variant,duration,ratio)}
                save(d)
            begin(pid,"AI viết prompt video",task)
        elif name=="promptsave":
            variant,ratio=body.get("variant","normal"),body.get("ratio","9:16")
            duration=e.number(body.get("duration",10),2,180)
            fields=pr.clean(body.get("fields") if isinstance(body.get("fields"),dict) else {})
            d["video_prompt"]={"fields":fields,"variant":variant,"ratio":ratio,"duration":duration,
                               "segments":pr.build(fields,variant,duration,ratio)}
            save(d)
        elif name=="generate" and body.get("engine")=="muse":
            vp=d.get("video_prompt")
            if not vp or not vp.get("segments"):
                raise ValueError("Hãy tạo prompt trước.")
            if body.get("consent") is not True:
                raise ValueError("Cần xác nhận gửi prompt lên Muse.")
            muse.ready()
            chain=body.get("chain") is True
            job=muse.job_key(vp["segments"],vp["ratio"],chain)
            partial=d.get("muse_partial") or {}
            stem,made="muse-"+uuid.uuid4().hex[:8],[]
            if partial.get("job")==job and all((project_dir(pid)/n).is_file() for n in partial["files"]):
                stem,made=partial["stem"],partial["files"]
            def task(progress):
                folder=project_dir(pid)
                def checkpoint(names):
                    d["muse_partial"]={"job":job,"stem":stem,"files":names}
                    save(d)
                files=muse.generate(vp["segments"],vp["ratio"],chain,folder,stem,made,checkpoint,lambda f,m:progress(f*.9,m))
                filename=stem+".mp4"
                result=pr.stitch(files,vp["ratio"],folder/filename,lambda f,m:progress(.9+f*.1,m))
                d.pop("muse_partial",None)
                d["exports"].insert(0,{"filename":filename,"info":result,"ratio":vp["ratio"],"label":f"Muse web · {len(files)} đoạn",
                                       "hook":vp["fields"].get("scene","")[:200],"segments":[f.name for f in files]})
                save(d)
                try:
                    muse.refresh_quota()
                except ValueError:
                    pass  # the video is done; the old usage figure stays
            begin(pid,"Đang tạo video bằng Muse web",task)
        elif name=="generate":
            key,provider=remote_settings(body)
            model=model_name({"model":body.get("video_model")})
            vp=d.get("video_prompt")
            if not vp or not vp.get("segments"):
                raise ValueError("Hãy tạo prompt trước.")
            seconds=int(e.number(body.get("seconds",8),2,20))
            stem="aivideo-"+uuid.uuid4().hex[:8]
            def task(progress):
                folder=project_dir(pid)
                files=pr.generate(vp["segments"],provider,key,model,seconds,vp["ratio"],folder,stem,
                                  lambda f,m:progress(f*.85,m))
                filename=stem+".mp4"
                result=pr.stitch(files,vp["ratio"],folder/filename,lambda f,m:progress(.85+f*.15,m))
                d["exports"].insert(0,{"filename":filename,"info":result,"ratio":vp["ratio"],"label":f"Video AI · {len(files)} đoạn · {model}",
                                       "hook":vp["fields"].get("scene","")[:200],"segments":[f.name for f in files]})
                save(d)
            begin(pid,"Đang tạo video AI",task)
        elif name=="stitch":
            names=body.get("names")
            allowed={x["filename"] for x in d["exports"]}
            if not isinstance(names,list) or not 2<=len(names)<=50 or any(n not in allowed for n in names):
                raise ValueError("Chọn từ 2 video đã xuất trở lên để nối.")
            ratio=body.get("ratio") or next(x["ratio"] for x in d["exports"] if x["filename"]==names[0])
            if ratio not in e.RATIOS:
                raise ValueError("Tỷ lệ không hợp lệ.")
            filename="joined-"+uuid.uuid4().hex[:10]+".mp4"
            def task(progress):
                result=pr.stitch([project_dir(pid)/n for n in names],ratio,project_dir(pid)/filename,progress)
                d["exports"].insert(0,{"filename":filename,"info":result,"ratio":ratio,"label":f"Video nối · {len(names)} phần"})
                save(d)
            begin(pid,"Đang nối video",task)
        else:
            raise ValueError("Tác vụ không hợp lệ.")
        return d


def muse_action(body):
    do=body.get("do")
    with LOCK:
        available()
        if do=="login":
            muse.login_open()
        elif do=="cancel":
            muse.login_cancel()
        elif do=="logout":
            muse.logout()
        elif do=="finish":
            begin(None,"Đang kiểm tra tài khoản Muse",muse.login_finish)
        elif do=="quota":
            def task(progress):
                progress(.3,"Đang xem lượt dùng Muse")
                muse.refresh_quota()
            begin(None,"Đang xem lượt dùng Muse",task)
        else:
            raise ValueError("Tác vụ không hợp lệ.")
    return muse.status()


def film_view(d):
    return {**d, "seconds": films.seconds(d)}


def finished_videos():
    """Videos made in the Studio that can be added to a film, newest first."""
    out = [{"kind": "film", "id": f["id"], "name": x["filename"], "label": f["name"], "duration": x["info"]["duration"],
            "at": x["made"]} for f in films.listing(FILMS) for x in f["outputs"]]
    for p in projects():
        try:
            for x in load(p["id"])["exports"]:
                f = ROOT / p["id"] / x["filename"]
                if f.is_file():
                    out.append({"kind": "project", "id": p["id"], "name": x["filename"], "at": f.stat().st_mtime,
                                "label": p["name"] + " · " + (x.get("label") or "bản xuất"), "duration": x["info"]["duration"]})
        except (ValueError, OSError, KeyError):
            continue
    return sorted(out, key=lambda x: -x["at"])[:200]


def film_action(fid, name, body):
    with LOCK:
        available()
        d = films.load(FILMS, fid)
        if name == "order":
            films.reorder(FILMS, d, body.get("ids"))
        elif name == "remove":
            films.remove(FILMS, d, body.get("clip"))
        elif name == "settings":
            films.settings(FILMS, d, body)
        elif name == "addvideo":
            x = next((x for x in finished_videos() if (x["kind"], x["id"], x["name"]) ==
                      (body.get("kind"), body.get("id"), body.get("name"))), None)
            if not x:
                raise ValueError("Không tìm thấy video này.")
            src = safe_file((FILMS if x["kind"] == "film" else ROOT) / x["id"] / x["name"])
            films.add_existing(FILMS, d, src, x["label"] + src.suffix)
        elif name == "deloutput":
            films.remove_output(FILMS, d, body.get("name"))
        elif name == "delete":
            shutil.rmtree(films.folder(FILMS, fid))
            return {"deleted": True}
        elif name == "join":
            if len(d["clips"]) < 2:
                raise ValueError("Cần ít nhất 2 clip để ghép.")
            begin(fid, "Đang ghép phim", lambda progress: films.join(FILMS, d, progress))
        else:
            raise ValueError("Tác vụ không hợp lệ.")
        return film_view(d)


class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.0"

    def log_message(self,*args):
        pass  # no access logs, media names, key, or API response dumps

    def setup(self):
        super().setup()
        self.connection.settimeout(90)

    def valid_host(self):
        return self.headers.get("Host","") in {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}

    def headers_base(self):
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Cache-Control","no-store")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Content-Security-Policy","default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

    def send_bytes(self, data, mime, code=200):
        self.send_response(code)
        self.headers_base()
        self.send_header("Content-Type",mime)
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, d, code=200):
        self.send_bytes(json.dumps(d,ensure_ascii=False).encode(), "application/json; charset=utf-8",code)

    def error_json(self, exc):
        self.send_json({"error":str(exc)[:500]},400)

    def json_body(self):
        if self.headers.get_content_type()!="application/json":
            raise ValueError("Cần JSON.")
        n=int(self.headers.get("Content-Length","0"))
        if not 0 < n <= 256*1024:
            raise ValueError("Yêu cầu quá lớn hoặc rỗng.")
        d=json.loads(self.rfile.read(n))
        if not isinstance(d,dict):
            raise ValueError("Yêu cầu không hợp lệ.")
        return d

    def send_file(self,p,mime,download=False,filename=None):
        p=safe_file(p)
        total=p.stat().st_size
        start,end=0,total-1
        code=200
        range_=self.headers.get("Range")
        if range_:
            m=re.fullmatch(r"bytes=(\d*)-(\d*)",range_)
            if not m or not (m[1] or m[2]):
                self.send_response(416); self.send_header("Content-Range",f"bytes */{total}"); self.end_headers(); return
            if m[1]:
                start=int(m[1]); end=min(int(m[2]),end) if m[2] else end
            else:
                start=max(0,total-int(m[2]))
            if start>end or start>=total:
                self.send_response(416); self.send_header("Content-Range",f"bytes */{total}"); self.end_headers(); return
            code=206
        self.send_response(code)
        self.headers_base()
        self.send_header("Content-Type",mime)
        self.send_header("Accept-Ranges","bytes")
        self.send_header("Content-Length",str(max(0,end-start+1)))
        if code==206:
            self.send_header("Content-Range",f"bytes {start}-{end}/{total}")
        if download:
            self.send_header("Content-Disposition","attachment; filename*=UTF-8''"+quote(filename or p.name))
        self.end_headers()
        if self.command=="HEAD":
            return
        with p.open("rb") as f:
            f.seek(start)
            remaining=end-start+1
            while remaining>0:
                b=f.read(min(1024*1024,remaining))
                if not b: break
                self.wfile.write(b)
                remaining-=len(b)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            if not self.valid_host():
                self.send_json({"error":"Chỉ truy cập từ localhost."},403); return
            req=urlsplit(self.path)
            path=req.path
            if path in STATIC:
                name,mime=STATIC[path]
                self.send_bytes((HERE/name).read_bytes(),mime)
            elif path=="/api/session":
                with LOCK:
                    self.send_json({"token":TOKEN,"projects":projects(),"files":workspace_videos(),"job":dict(JOB),
                                    "caps":CAPS,"providers":{k:{"name":v["name"],"default":v["default"]} for k,v in e.PROVIDERS.items()}})
            elif path=="/api/muse":
                self.send_json(muse.status())
            elif path=="/api/films":
                self.send_json({"films":films.listing(FILMS),"videos":finished_videos()})
            elif path.startswith("/api/film/"):
                self.film_get(path,parse_qs(req.query))
            elif path=="/api/status":
                with LOCK: self.send_json(dict(JOB))
            else:
                m=re.fullmatch(r"/api/project/([a-f0-9]{32})(?:/([a-z]+))?",path)
                if not m:
                    self.send_json({"error":"Không tìm thấy."},404); return
                pid,kind=m[1],m[2]
                d=load(pid)
                q=parse_qs(req.query)
                if not kind:
                    self.send_json(d)
                elif kind=="video":
                    p=video(d)
                    mime={".mp4":"video/mp4",".m4v":"video/mp4",".mov":"video/quicktime",".webm":"video/webm",".mkv":"video/x-matroska"}[p.suffix.lower()]
                    self.send_file(p,mime)
                elif kind=="thumb":
                    at=e.number(q.get("t",[0])[0],0,max(0,d["info"]["duration"]-.05))
                    with THUMB_LOCK:
                        self.send_bytes(e.thumb(video(d),at),"image/jpeg")
                elif kind=="captions":
                    segs=d.get("transcript") or []
                    vtt="WEBVTT\n\n"+"".join(f"{e.srt_time(s['start']).replace(',','.')} --> {e.srt_time(s['end']).replace(',','.')}\n{s['text']}\n\n" for s in segs)
                    self.send_bytes(vtt.encode("utf-8"),"text/vtt; charset=utf-8")
                elif kind=="outframe":
                    filename=q.get("name",[""])[0]
                    x=next((x for x in d["exports"] if x["filename"]==filename),None)
                    if not x:
                        raise ValueError("Tệp xuất không hợp lệ.")
                    at=e.number(q.get("t",[0])[0],0,max(0,x["info"]["duration"]-.05))
                    with THUMB_LOCK:
                        self.send_bytes(pr.frame(safe_file(project_dir(pid)/filename),at),"image/jpeg")
                elif kind=="output":
                    filename=q.get("name",[""])[0]
                    allowed=[x["filename"] for x in d["exports"]]
                    if d["subtitles"]: allowed.append(d["subtitles"]["filename"])
                    if d.get("transcript_file"): allowed.append(d["transcript_file"])
                    allowed+=[x["srt"] for x in d["exports"] if x.get("srt")]
                    allowed+=[s for x in d["exports"] for s in x.get("segments",[])]
                    if filename not in allowed:
                        raise ValueError("Tệp xuất không hợp lệ.")
                    self.send_file(project_dir(pid)/filename,"video/mp4" if filename.endswith(".mp4") else "application/x-subrip",q.get("download")==["1"])
                else:
                    self.send_json({"error":"Không tìm thấy."},404)
        except (BrokenPipeError,ConnectionResetError):
            pass
        except (ValueError,OSError,KeyError) as exc:
            try: self.error_json(exc)
            except (BrokenPipeError,ConnectionResetError): pass

    def film_get(self,path,q):
        m=re.fullmatch(r"/api/film/([a-f0-9]{32})(?:/(thumb|clip|output))?",path)
        if not m:
            self.send_json({"error":"Không tìm thấy."},404); return
        d=films.load(FILMS,m[1])
        base=films.folder(FILMS,m[1])
        name=q.get("name",[""])[0]
        if not m[2]:
            self.send_json(film_view(d))
        elif m[2]=="output":
            films.output(d,name)
            title=re.sub(r'[\\/:*?"<>|]+'," ",d["name"]).strip(" .") or "phim"
            self.send_file(base/name,"video/mp4",q.get("download")==["1"],title+".mp4")
        else:
            p=base/"clips"/films.clip(d,name)["file"]
            if m[2]=="thumb":
                self.send_file(p.with_suffix(".jpg"),"image/jpeg")
            else:
                self.send_file(p,{".webm":"video/webm",".mkv":"video/x-matroska",".mov":"video/quicktime"}.get(p.suffix,"video/mp4"))

    def do_POST(self):
        try:
            if not self.valid_host() or self.headers.get("X-Studio-Token")!=TOKEN:
                self.send_json({"error":"Phiên truy cập không hợp lệ. Tải lại trang."},403); return
            origin=self.headers.get("Origin")
            if origin and origin!="http://"+self.headers["Host"]:
                self.send_json({"error":"Không cho phép truy cập chéo nguồn."},403); return
            req=urlsplit(self.path)
            if req.path=="/api/upload":
                self.upload(req)
            elif req.path=="/api/films":
                self.send_json(film_view(films.create(FILMS,self.json_body().get("name"))))
            elif req.path.startswith("/api/film/"):
                m=re.fullmatch(r"/api/film/([a-f0-9]{32})/([a-z]+)",req.path)
                if not m:
                    self.send_json({"error":"Không tìm thấy."},404); return
                if m[2]=="upload":
                    self.film_upload(m[1],req)
                else:
                    self.send_json(film_action(m[1],m[2],self.json_body()))
            elif req.path=="/api/muse":
                self.send_json(muse_action(self.json_body()))
            elif req.path=="/api/models":
                body=self.json_body()
                provider=e.provider_of(body.get("provider","openrouter"))
                self.send_json({"models":e.list_models(provider,api_key(body))})
            elif req.path=="/api/register":
                body=self.json_body()
                name=body.get("name")
                if not isinstance(name,str) or name not in {x["name"] for x in workspace_videos()}:
                    raise ValueError("Chọn video có trong workspace.")
                with LOCK:
                    available()
                    pid=uuid.uuid4().hex
                    folder=ROOT/pid
                    folder.mkdir(mode=0o700)
                    try:
                        d=make_project(pid,safe_file(WORK/name),name)
                    except Exception:
                        shutil.rmtree(folder)
                        raise
                self.send_json(d)
            else:
                m=re.fullmatch(r"/api/project/([a-f0-9]{32})/([a-z]+)",req.path)
                if not m:
                    self.send_json({"error":"Không tìm thấy."},404); return
                self.send_json(action(m[1],m[2],self.json_body()))
        except (BrokenPipeError,ConnectionResetError):
            pass
        except (ValueError,OSError,KeyError,TypeError) as exc:
            try: self.error_json(exc)
            except (BrokenPipeError,ConnectionResetError): pass

    def upload_info(self, name):
        suffix=Path(name).suffix.lower()
        if suffix not in e.VIDEO_EXTS or len(name)>250:
            raise ValueError("Chọn MP4, MOV, M4V, MKV hoặc WebM.")
        size=int(self.headers.get("Content-Length","0"))
        if not 0<size<=MAX_UPLOAD:
            raise ValueError("Video rỗng hoặc vượt 20 GiB. Với tệp lớn hãy chép vào workspace.")
        return suffix,size

    def receive(self, p, size):
        remaining=size
        with p.open("xb") as f:
            while remaining:
                b=self.rfile.read(min(1024*1024,remaining))
                if not b: raise ValueError("Tải video chưa hoàn tất.")
                f.write(b)
                remaining-=len(b)
                with LOCK: JOB["progress"]=(size-remaining)/size

    def film_upload(self, fid, req):
        q=parse_qs(req.query)
        name=q.get("name",[""])[0]
        suffix,size=self.upload_info(name)
        modified=e.number(q.get("modified",["0"])[0],0,1e15)
        with LOCK:
            available()
            d=films.load(FILMS,fid)
            films.check_room(d)
            if shutil.disk_usage(FILMS).free < size+1024**3:
                raise ValueError("Không đủ dung lượng trống (cần thêm ít nhất 1 GiB).")
            JOB.update(running=True,progress=0,message="Đang thêm clip",project=fid,error="")
        p=films.new_clip_path(FILMS,d,suffix)
        try:
            self.receive(p,size)
            films.add(FILMS,d,p,name,modified)
        except Exception:
            p.unlink(missing_ok=True)
            raise
        finally:
            with LOCK: JOB.update(running=False,message="Thêm clip kết thúc",progress=1)
        self.send_json(film_view(d))

    def upload(self, req):
        name=unquote(req.query[5:]) if req.query.startswith("name=") else ""
        suffix,size=self.upload_info(name)
        with LOCK:
            available()
            if shutil.disk_usage(ROOT).free < size+1024**3:
                raise ValueError("Không đủ dung lượng trống (cần thêm ít nhất 1 GiB).")
            pid=uuid.uuid4().hex
            folder=ROOT/pid
            folder.mkdir(mode=0o700)
            JOB.update(running=True,progress=0,message="Đang nhập video",project=pid,error="")
        try:
            p=folder/("source"+suffix)
            self.receive(p,size)
            d=make_project(pid,p,Path(name).name)
        except Exception:
            shutil.rmtree(folder)
            raise
        finally:
            with LOCK: JOB.update(running=False,message="Nhập video kết thúc",progress=1)
        self.send_json(d)


def main():
    if not WORK.is_dir() or ROOT.is_symlink() or FILMS.is_symlink():
        raise SystemExit("Workspace không hợp lệ.")
    ROOT.mkdir(mode=0o700,exist_ok=True)
    safe_dir(ROOT)
    FILMS.mkdir(mode=0o700,exist_ok=True)
    safe_dir(FILMS)
    for sig in (signal.SIGTERM,signal.SIGHUP):  # closing Terminal must also stop the Muse web process
        signal.signal(sig,lambda *_:sys.exit(0))
    print(f"VideoAgent Studio đang chạy: http://localhost:{PORT}",flush=True)
    try:
        ThreadingHTTPServer((os.environ.get("STUDIO_BIND","0.0.0.0"),PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        pass


if __name__=="__main__":
    main()
