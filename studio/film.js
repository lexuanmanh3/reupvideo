"use strict";
// Màn hình "Ghép nhiều clip thành phim". Dùng chung $, api, notice, setJob... với app.js.
FILM_BUTTONS=["filmNew","filmPick","filmChoose","filmAddVideo","filmByName","filmByTime","filmDelete","filmName","filmRatio","filmQuality","filmFit"];
const VIDEO_FILE=/\.(mp4|mov|m4v|mkv|webm)$/i;
const byName=new Intl.Collator("vi",{numeric:true,sensitivity:"base"}).compare;
let film=null, filmVideos=[], filmRows=new Map(), dragId=null;
const filmBase=()=>"/api/film/"+film.id;
const filmLocked=()=>busy||uploadBusy;
filmButtons=()=>{$("filmJoin").disabled=filmLocked()||!film||film.clips.length<2;for(const el of $("filmClips").querySelectorAll("input,button.del"))el.disabled=filmLocked()};
async function filmList(){
 const r=await api("/api/films");filmVideos=r.videos;
 const pick=$("filmPick");pick.replaceChildren(...r.films.map(f=>new Option(f.name+" · "+f.count+" clip",f.id)));pick.hidden=!r.films.length;if(film)pick.value=film.id;
 const own=filmVideos.filter(v=>!(film&&v.kind==="film"&&v.id===film.id));
 $("filmVideos").replaceChildren(new Option(own.length?"Hoặc thêm video đã làm trong Studio (ví dụ các tập đã ghép)":"Chưa có video nào làm trong Studio",""),...own.map(v=>new Option(v.label+" · "+sec(v.duration),filmVideos.indexOf(v))));
 return r.films;
}
async function openFilmView(id){
 $("welcome").hidden=$("editor").hidden=true;$("film").hidden=false;$("openFilm").classList.add("active");$("player").pause();
 const all=await filmList();id=id||(film&&film.id)||(all[0]&&all[0].id);
 if(!id){film=await api("/api/films",{name:"Phim 1"});await filmList();renderFilm();return}
 await loadFilm(id);
}
async function loadFilm(id){film=await api("/api/film/"+id);await filmList();renderFilm()}
openFilmJob=async id=>{const r=await api("/api/films");if(!r.films.some(f=>f.id===id))return false;await openFilmView(id);return true};
filmJobDone=async j=>{if(film&&j.project===film.id&&!$("film").hidden)await loadFilm(film.id)};
function filmRow(c){
 const row=element("div",undefined,"film-clip");row.draggable=true;row.dataset.id=c.id;
 const num=element("input");num.type="number";num.min="1";num.setAttribute("aria-label","Số thứ tự của "+c.name);
 num.onchange=perform(async()=>{const to=Math.min(film.clips.length,Math.max(1,Math.round(Number(num.value)||1)))-1;const ids=film.clips.map(x=>x.id),from=ids.indexOf(c.id);ids.splice(from,1);ids.splice(to,0,c.id);await setOrder(ids)});
 const img=element("img");img.loading="lazy";img.alt="";img.src=filmBase()+"/thumb?name="+c.id;img.draggable=false;
 const text=element("div",undefined,"film-text");text.append(element("strong",c.name),element("small",c.info.duration.toFixed(1)+" giây · "+c.info.width+" × "+c.info.height+(c.info.audio?"":" · không có tiếng")));
 const view=btn("Xem",()=>{const old=row.querySelector("video");if(old){old.remove();view.textContent="Xem";return}const v=element("video");v.controls=v.autoplay=true;v.src=filmBase()+"/clip?name="+c.id;row.append(v);view.textContent="Đóng"});
 const del=btn("Bỏ clip",perform(async()=>{film=await api(filmBase()+"/remove",{clip:c.id});renderFilm()}),"del");
 row.append(num,img,text,view,del);
 row.ondragstart=e=>{if(filmLocked()){e.preventDefault();return}dragId=c.id;e.dataTransfer.effectAllowed="move";e.dataTransfer.setData("text/plain",c.id);row.classList.add("dragging")};
 row.ondragend=()=>{dragId=null;row.classList.remove("dragging");clearDropMark()};
 row.ondragover=e=>{if(!dragId||dragId===c.id)return;e.preventDefault();clearDropMark();row.classList.add(dropAfter(row,e)?"drop-after":"drop-before")};
 row.ondrop=e=>{if(!dragId||dragId===c.id)return;e.preventDefault();e.stopPropagation();const ids=film.clips.map(x=>x.id).filter(x=>x!==dragId);ids.splice(ids.indexOf(c.id)+(dropAfter(row,e)?1:0),0,dragId);clearDropMark();setOrder(ids).catch(err)};
 return row;
}
function dropAfter(row,e){const r=row.getBoundingClientRect();return e.clientY>r.top+r.height/2}
function clearDropMark(){for(const x of $("filmClips").querySelectorAll(".drop-before,.drop-after"))x.classList.remove("drop-before","drop-after")}
async function setOrder(ids){try{film=await api(filmBase()+"/order",{ids})}finally{renderFilm()}}
function renderFilm(){
 $("filmBody").hidden=!film;if(!film)return;
 $("filmPick").value=film.id;$("filmName").value=film.name;$("filmRatio").value=film.ratio;$("filmQuality").value=film.quality;$("filmFit").value=film.fit;
 $("filmTotal").textContent=film.clips.length+" clip · phim dài "+sec(film.seconds);
 // Giữ lại các dòng cũ khi đổi thứ tự để không tải lại hàng trăm ảnh.
 const rows=new Map();film.clips.forEach((c,i)=>{const row=filmRows.get(c.id)||filmRow(c);row.querySelector("input").value=i+1;rows.set(c.id,row)});filmRows=rows;
 const list=$("filmClips"),top=list.scrollTop;list.replaceChildren(...rows.values());list.scrollTop=top;
 if(!rows.size)list.append(element("div","Chưa có clip. Bấm Chọn các clip ở trên.","empty"));
 const out=$("filmOutputs");out.replaceChildren();if(!film.outputs.length)out.append(element("div","Chưa ghép lần nào.","empty"));
 for(const x of film.outputs){const row=element("div",undefined,"output-row"),desc=element("div"),src=filmBase()+"/output?name="+encodeURIComponent(x.filename);
  desc.append(element("strong",sec(x.info.duration)+" · "+x.clips+" clip"),element("p",x.info.width+" × "+x.info.height+" · "+size(x.info.bytes)+" · ghép lúc "+new Date(x.made*1000).toLocaleString("vi-VN")));
  const v=element("video");v.controls=true;v.preload="none";v.src=src;const a=element("a","Tải phim MP4");a.href=src+"&download=1";
  row.append(desc,v,a,btn("Xóa",perform(async()=>{if(!confirm("Xóa bản phim đã ghép này? Các clip vẫn còn để ghép lại."))return;film=await api(filmBase()+"/deloutput",{name:x.filename});await filmList();renderFilm()})));out.append(row)}
 filmButtons();
}
function sendClip(f,done){return new Promise((ok,fail)=>{const x=new XMLHttpRequest();x.open("POST",filmBase()+"/upload?name="+encodeURIComponent(f.name)+"&modified="+f.lastModified);x.setRequestHeader("X-Studio-Token",token);
 x.upload.onprogress=e=>{if(e.lengthComputable)done(e.loaded)};x.onerror=()=>fail(Error("Mất kết nối với Studio."));
 x.onload=()=>{let d={};try{d=JSON.parse(x.responseText)}catch(e){}if(x.status===200)ok(d);else fail(Error(d.error||"Không thêm được clip."))};x.send(f)})}
async function addFilmFiles(list){
 if(!film||filmLocked())return;
 const have=new Set(film.clips.map(c=>c.name+"|"+c.info.bytes)),files=[];let skipped=0;const bad=[];
 for(const f of [...list].sort((a,b)=>byName(a.name,b.name))){if(!VIDEO_FILE.test(f.name)){bad.push(f.name+": không phải video");continue}const k=f.name+"|"+f.size;if(have.has(k)){skipped++;continue}have.add(k);files.push(f)}
 const total=files.reduce((n,f)=>n+f.size,0)||1;let sent=0,added=0,lost=false;notice("");uploadBusy=true;buttons();
 const show=(i,extra)=>{const p=(sent+extra)/total;$("progress").hidden=false;$("jobText").textContent="Đang thêm clip "+(i+1)+"/"+files.length;$("jobPct").textContent=Math.round(p*100)+"%";$("jobBar").value=p};
 try{for(let i=0;i<files.length;i++){const f=files[i];show(i,0);try{film=await sendClip(f,n=>show(i,n));added++}catch(e){bad.push(f.name+": "+e.message);if(e.message.startsWith("Mất kết nối")){lost=true;break}}sent+=f.size}}
 finally{uploadBusy=false;busy=false;jobSeen=false;$("progress").hidden=true;buttons();renderFilm()}
 if(!lost)await filmList();
 let msg="Đã thêm "+added+" clip."+(skipped?" Bỏ qua "+skipped+" clip đã có.":"");if(lost)msg+=" Studio bị ngắt, hãy mở lại rồi chọn lại các clip, clip đã thêm sẽ được bỏ qua.";
 if(bad.length)msg+="\nKhông thêm được "+bad.length+" tệp:\n"+bad.slice(0,5).join("\n")+(bad.length>5?"\n…":"");notice(msg,!bad.length);
}
async function saveFilm(){film=await api(filmBase()+"/settings",{name:$("filmName").value.trim()||film.name,ratio:$("filmRatio").value,quality:$("filmQuality").value,fit:$("filmFit").value});await filmList();renderFilm()}
$("openFilm").onclick=perform(()=>openFilmView());
$("filmPick").onchange=perform(()=>loadFilm($("filmPick").value));
$("filmNew").onclick=perform(async()=>{film=await api("/api/films",{name:"Phim "+($("filmPick").options.length+1)});await filmList();renderFilm();$("filmName").select()});
for(const id of ["filmName","filmRatio","filmQuality","filmFit"])$(id).onchange=perform(saveFilm);
$("filmChoose").onclick=()=>$("filmFiles").click();
$("filmFiles").onchange=e=>{const files=[...e.target.files];e.target.value="";addFilmFiles(files).catch(err)};
$("filmDrop").ondragover=e=>{e.preventDefault();$("filmDrop").classList.add("drag")};$("filmDrop").ondragleave=()=>$("filmDrop").classList.remove("drag");
$("filmDrop").ondrop=e=>{e.preventDefault();$("filmDrop").classList.remove("drag");addFilmFiles(e.dataTransfer.files).catch(err)};
$("filmAddVideo").onclick=perform(async()=>{const v=filmVideos[$("filmVideos").value];if(!$("filmVideos").value||!v)throw Error("Chọn một video trong danh sách trước.");film=await api(filmBase()+"/addvideo",{kind:v.kind,id:v.id,name:v.name});await filmList();renderFilm();notice("Đã thêm video vào cuối phim.",true)});
$("filmByName").onclick=perform(()=>setOrder([...film.clips].sort((a,b)=>byName(a.name,b.name)).map(c=>c.id)));
$("filmByTime").onclick=perform(()=>setOrder([...film.clips].sort((a,b)=>a.modified-b.modified||byName(a.name,b.name)).map(c=>c.id)));
$("filmJoin").onclick=perform(async()=>{lastTask="film";notice("");film=await api(filmBase()+"/join",{});jobSeen=true;setJob(await api("/api/status"))});
$("filmDelete").onclick=perform(async()=>{if(!confirm("Xóa phim “"+film.name+"”, "+film.clips.length+" clip và "+film.outputs.length+" bản đã ghép khỏi Studio? Clip gốc bạn đã tải về máy không bị xóa."))return;await api(filmBase()+"/delete",{});film=null;filmRows=new Map();await openFilmView()});
