"""Live viewer: watch the agent work in real time, see every action, pause or stop it.

Served on 127.0.0.1 only. It never shows anything from desktops the agent is
not bound to: when the user is elsewhere it shows a picture rebuilt from the
agent's own windows.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import socket
import threading
import time

import uvicorn
from PIL import ImageDraw
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from . import capture, vdesktop, win32

log = logging.getLogger("ycomputer_use.viewer")


class Viewer:
    def __init__(self, engine, port: int) -> None:
        self.engine = engine
        self.first_port = port
        self.port = 0
        self.key = secrets.token_urlsafe(18)
        self.url = ""
        self.clients = 0
        self._thread: threading.Thread | None = None
        self._frame_lock = threading.Lock()
        self._last_frame: tuple[float, bytes] = (0.0, b"")

    # ------------------------------------------------------------------ frames
    def _render_frame(self) -> bytes:
        eng = self.engine
        view = eng.view()
        mon = view.monitor
        try:
            img, active = eng.capture_view(view)
        except Exception:
            img, active = capture.placeholder(mon, "Agent desktop is not on screen"), False
        scale = min(1.0, 1280 / img.width)
        if scale < 1:
            img = img.resize((int(img.width * scale), int(img.height * scale)))
        now = time.monotonic()
        for t, sx, sy, _tool in list(eng.activity.markers):
            age = now - t
            if age < 2.5:
                x, y = (sx - mon.left) * scale, (sy - mon.top) * scale
                capture.draw_click_marker(img, int(x), int(y), alpha=int(255 * (1 - age / 2.5)))
        if active:
            cx, cy = win32.cursor_pos()
            capture.draw_cursor(img, int((cx - mon.left) * scale), int((cy - mon.top) * scale))
        else:
            d = ImageDraw.Draw(img, "RGBA")
            d.rectangle([0, 0, img.width, 30], fill=(20, 24, 32, 210))
            d.text((10, 7), "Agent desktop not on screen - rebuilt from its windows; agent input is paused",
                   fill=(255, 200, 80), font=capture.font(14))
        data, _ = capture.encode(img, "jpeg", quality=72)
        return data

    def frame(self) -> bytes:
        with self._frame_lock:
            t, data = self._last_frame
            if time.monotonic() - t < 0.12 and data:
                return data
            data = self._render_frame()
            self._last_frame = (time.monotonic(), data)
            return data

    # ------------------------------------------------------------------ http
    def _host_ok(self, request: Request) -> bool:
        host = (request.headers.get("host") or "").lower()
        return host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[::1]:{self.port}")

    def _key_ok(self, request: Request) -> bool:
        k = request.query_params.get("k") or request.headers.get("x-ycu-key") or ""
        return secrets.compare_digest(k, self.key)

    def _status(self) -> dict:
        g = self.engine.guard
        act = self.engine.activity
        age = g.user_active_age()
        return {
            "agent_desktop": g.agent_name,
            "desktop_active": g.desktop_active(),
            "desktops": len(vdesktop.desktop_ids()) or 1,
            "paused": g.user_paused,
            "pause_source": g.pause_source,
            "user_active": age is not None and g.desktop_active(),
            "acting": bool(g.acting),
            "watching": bool(g.watching),
            "current": act.current["tool"] if act.current else None,
            "counts": act.counts,
            "hotkey": self.engine.cfg.pause_hotkey,
            "background_actions": self.engine.cfg.background_actions,
            "transport": self.engine.transport_note or self.engine.cfg.transport,
            "uptime": int(time.time() - self.engine.started),
        }

    def build_app(self) -> Starlette:
        viewer = self

        async def index(request: Request) -> Response:
            if not viewer._host_ok(request):
                return PlainTextResponse("forbidden", status_code=403)
            html = _PAGE.replace("__KEY__", viewer.key)
            return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

        async def stream(request: Request) -> Response:
            if not (viewer._host_ok(request) and viewer._key_ok(request)):
                return PlainTextResponse("forbidden", status_code=403)
            fps = max(1.0, min(15.0, float(request.query_params.get("fps", "6"))))
            loop = asyncio.get_running_loop()

            async def gen():
                viewer.clients += 1
                try:
                    while True:
                        if await request.is_disconnected():
                            break
                        start = time.monotonic()
                        try:
                            data = await loop.run_in_executor(None, viewer.frame)
                        except Exception:
                            log.debug("frame failed", exc_info=True)
                            await asyncio.sleep(1)
                            continue
                        yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                               + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")
                        await asyncio.sleep(max(0.0, 1.0 / fps - (time.monotonic() - start)))
                finally:
                    viewer.clients -= 1

            return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame",
                                     headers={"Cache-Control": "no-store"})

        async def events(request: Request) -> Response:
            if not (viewer._host_ok(request) and viewer._key_ok(request)):
                return PlainTextResponse("forbidden", status_code=403)
            loop = asyncio.get_running_loop()
            q = viewer.engine.activity.subscribe(loop)

            async def gen():
                try:
                    for item in viewer.engine.activity.recent(150):
                        yield f"data: {json.dumps(item)}\n\n"
                    while True:
                        if await request.is_disconnected():
                            break
                        try:
                            item = await asyncio.wait_for(q.get(), timeout=10)
                            yield f"data: {json.dumps(item)}\n\n"
                        except asyncio.TimeoutError:
                            yield ": keep-alive\n\n"
                finally:
                    viewer.engine.activity.unsubscribe(q)

            return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

        async def status(request: Request) -> Response:
            if not (viewer._host_ok(request) and viewer._key_ok(request)):
                return PlainTextResponse("forbidden", status_code=403)
            return JSONResponse(viewer._status())

        async def control(request: Request) -> Response:
            if not (viewer._host_ok(request) and viewer._key_ok(request)):
                return PlainTextResponse("forbidden", status_code=403)
            try:
                body = await request.json()
            except Exception:
                body = {}
            action = str(body.get("action", ""))
            g = viewer.engine.guard
            if action == "pause":
                g.set_paused(True, "live viewer")
            elif action == "resume":
                g.set_paused(False, "live viewer")
            elif action == "stop":
                g.set_paused(True, "live viewer STOP")
                g.interrupt.set()
            elif action == "bind_here":
                cur = vdesktop.current_desktop()
                if cur is None:
                    return JSONResponse({"error": "virtual desktops unavailable"}, status_code=400)
                g.rebind(cur)
            else:
                return JSONResponse({"error": "unknown action"}, status_code=400)
            return JSONResponse(viewer._status())

        return Starlette(routes=[
            Route("/", index),
            Route("/stream.mjpg", stream),
            Route("/events", events),
            Route("/api/status", status),
            Route("/api/control", control, methods=["POST"]),
        ])

    # ------------------------------------------------------------------ server thread
    def _bind(self) -> socket.socket:
        for port in range(self.first_port, self.first_port + 20):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.bind(("127.0.0.1", port))
                s.listen(64)
                s.setblocking(False)
                return s
            except OSError:
                s.close()
        raise OSError("no free port for the live viewer")

    def start(self) -> str:
        sock = self._bind()
        self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        app = self.build_app()

        def run() -> None:
            config = uvicorn.Config(app, log_config=None, access_log=False, lifespan="off", log_level="warning")
            server = uvicorn.Server(config)
            try:
                asyncio.run(server.serve(sockets=[sock]))
            except Exception:
                log.exception("viewer stopped")

        self._thread = threading.Thread(target=run, daemon=True, name="ycu-viewer")
        self._thread.start()
        return self.url


_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ycomputer use - viewer</title>
<style>
:root{--bg:#0f1218;--panel:#171b23;--line:#262c38;--text:#e6e9ef;--muted:#8b93a5;--ok:#3ccf8e;--warn:#ffb020;--bad:#ff5d5d;--acc:#5b8cff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 "Segoe UI",system-ui,sans-serif;height:100vh;display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:10px;padding:10px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap}
h1{font-size:15px;margin:0 10px 0 0;font-weight:650;letter-spacing:.2px}
.pill{padding:3px 10px;border-radius:999px;background:var(--panel);border:1px solid var(--line);font-size:12.5px;color:var(--muted);white-space:nowrap}
.pill b{color:var(--text);font-weight:600}.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;vertical-align:1px;background:var(--muted)}
.spacer{flex:1}button{font:inherit;border-radius:8px;border:1px solid var(--line);background:var(--panel);color:var(--text);padding:6px 14px;cursor:pointer}
button:hover{border-color:#3a4252}button.stop{background:#3a1518;border-color:#6b2328;color:#ffd7d7;font-weight:600}button.stop:hover{background:#4d1a1f}
main{flex:1;display:flex;min-height:0}#screenwrap{flex:3;display:flex;align-items:center;justify-content:center;padding:14px;min-width:0;position:relative}
#screen{max-width:100%;max-height:100%;border-radius:8px;border:1px solid var(--line);box-shadow:0 10px 40px rgba(0,0,0,.45);background:#000}
#banner{position:absolute;top:22px;left:50%;transform:translateX(-50%);background:rgba(255,176,32,.14);border:1px solid rgba(255,176,32,.5);color:#ffd48a;padding:6px 14px;border-radius:8px;display:none;font-size:13px}
aside{flex:1.15;min-width:320px;max-width:520px;border-left:1px solid var(--line);display:flex;flex-direction:column;min-height:0}
aside h2{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:12px 14px 6px;font-weight:600}
#feed{overflow:auto;flex:1;padding:0 10px 12px}.item{border:1px solid var(--line);background:var(--panel);border-radius:9px;padding:8px 10px;margin:6px 4px}
.item .top{display:flex;gap:8px;align-items:baseline}.tool{font-weight:600}.args{color:var(--muted);font-family:Consolas,monospace;font-size:12px;word-break:break-word;margin-top:2px}
.time{color:var(--muted);font-size:11.5px;margin-left:auto;white-space:nowrap}.sum{margin-top:4px;font-size:12.5px;color:#c9cfdb;white-space:pre-wrap;word-break:break-word}
.badge{font-size:11px;border-radius:6px;padding:1px 7px;border:1px solid var(--line)}.b-running{color:var(--acc);border-color:#2b3f70}.b-ok{color:var(--ok);border-color:#1f5a41}
.b-blocked{color:var(--warn);border-color:#6a4b10}.b-error{color:var(--bad);border-color:#6b2328}.note{color:var(--muted);font-size:12.5px;padding:4px 8px;margin:4px}
.note.warn{color:#ffd48a}details{margin:0 14px 12px;color:var(--muted);font-size:12.5px}details button{margin-top:8px}
@media (max-width:900px){main{flex-direction:column}aside{max-width:none;border-left:0;border-top:1px solid var(--line);height:45vh}}
</style></head><body>
<header>
  <h1>Ycomputer use</h1>
  <span class="pill" id="p-desk"><span class="dot"></span>Agent desktop: <b>...</b></span>
  <span class="pill" id="p-mode"><span class="dot"></span><b>...</b></span>
  <span class="pill" id="p-user"><span class="dot"></span>You: <b>...</b></span>
  <span class="pill" id="p-count">Actions: <b>0</b></span>
  <span class="spacer"></span>
  <button id="pausebtn">Pause</button>
  <button class="stop" id="stopbtn" title="Stop the current action and pause the agent">Stop now</button>
</header>
<main>
  <div id="screenwrap"><img id="screen" alt="Live view of the agent desktop"><div id="banner"></div></div>
  <aside>
    <h2>Live activity</h2>
    <div id="feed"></div>
    <details><summary>Advanced</summary>
      <div>The agent only ever controls its own virtual desktop. Opening this page on another desktop is safe.</div>
      <button id="bindbtn">Bind the agent to the desktop that is on screen now</button>
    </details>
  </aside>
</main>
<script>
const KEY="__KEY__";const q=s=>document.querySelector(s);
q("#screen").src="/stream.mjpg?fps=6&k="+encodeURIComponent(KEY);
async function control(action){const r=await fetch("/api/control",{method:"POST",headers:{"Content-Type":"application/json","X-YCU-Key":KEY},body:JSON.stringify({action})});if(r.ok)paint(await r.json());}
q("#pausebtn").onclick=()=>control(window._paused?"resume":"pause");q("#stopbtn").onclick=()=>control("stop");
q("#bindbtn").onclick=()=>{if(confirm("Give the agent control of the virtual desktop that is on screen right now?"))control("bind_here");};
function pill(id,color,html){const el=q(id);el.querySelector(".dot")&&(el.querySelector(".dot").style.background=color);el.querySelector("b").innerHTML=html;}
function paint(s){window._paused=s.paused;
 pill("#p-desk",s.desktop_active?"var(--ok)":"var(--warn)",esc(s.agent_desktop)+(s.desktop_active?" (on screen)":" (hidden)"));
 pill("#p-mode",s.paused?"var(--warn)":(s.acting?"var(--acc)":(s.watching?"var(--bad)":"var(--ok)")),s.paused?"Paused":(s.acting?"Acting: "+esc(s.current||""):(s.watching?"Watching live":"Ready")));
 pill("#p-user",s.user_active?"var(--acc)":"var(--muted)",s.user_active?"in control (agent yields)":"idle");
 q("#p-count b").textContent=`${s.counts.ok} ok · ${s.counts.blocked} blocked · ${s.counts.error} failed`;
 q("#pausebtn").textContent=s.paused?"Resume":"Pause";
 const b=q("#banner");let msg="";if(s.paused)msg="Agent paused"+(s.pause_source?" ("+esc(s.pause_source)+")":"")+(s.hotkey?" - "+esc(s.hotkey)+" or Resume to continue":"");
 else if(!s.desktop_active)msg="You are on another desktop - the agent's mouse/keyboard input is paused";b.innerHTML=msg;b.style.display=msg?"block":"none";}
function esc(t){return String(t).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));}
const feed=q("#feed");const nodes={};
function fmtTime(t){return new Date(t*1000).toLocaleTimeString();}
function render(it){if(it.type==="note"){const d=document.createElement("div");d.className="note "+(it.level||"");d.textContent=fmtTime(it.t)+"  "+it.text;feed.prepend(d);return;}
 let el=nodes[it.id];if(!el){el=document.createElement("div");el.className="item";nodes[it.id]=el;feed.prepend(el);}
 el.innerHTML=`<div class="top"><span class="tool">${esc(it.tool)}</span><span class="badge b-${it.status}">${it.status}${it.ms?" · "+it.ms+" ms":""}</span><span class="time">${fmtTime(it.t)}</span></div>`+
 (it.args?`<div class="args">${esc(it.args)}</div>`:"")+(it.summary?`<div class="sum">${esc(it.summary)}</div>`:"");
 while(feed.children.length>300)feed.lastChild.remove();}
const es=new EventSource("/events?k="+encodeURIComponent(KEY));es.onmessage=e=>render(JSON.parse(e.data));
async function poll(){try{const r=await fetch("/api/status?k="+encodeURIComponent(KEY));if(r.ok)paint(await r.json());}catch(e){}setTimeout(poll,800);}poll();
</script></body></html>"""
