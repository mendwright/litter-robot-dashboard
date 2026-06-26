#!/usr/bin/env python3
"""
Litter-Robot dashboard server.

Serves the generated dashboard.html and re-runs the collector on a timer, PLUS a
small "check the video & confirm" API:

  GET  /api/clip?event_id=...   -> nearest camera clip for a visit (fresh signed
                                   thumbnail + HLS url + what PawPrint called it)
  POST /api/confirm  {event_id, cat}
                                -> write a manual attribution override (cat name,
                                   '' = unidentified, or action 'clear') and rebuild

All Whisker work runs on one persistent asyncio loop in a background thread, with a
reused Account, so clicking "check video" is fast and signed URLs are always fresh.
"""
import asyncio
import json
import os
import shutil
import threading
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import collector

HERE = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", HERE / "data"))
PORT = int(os.environ.get("PORT", "8847"))
INTERVAL = int(os.environ.get("COLLECT_INTERVAL_SEC", "3600"))
STATIC = {"chart.umd.min.js": "application/javascript",
          "hls.min.js": "application/javascript"}

# ── background asyncio loop (all Whisker calls run here) ──────────────────────
LOOP = asyncio.new_event_loop()
_account = None
_acc_lock = asyncio.Lock()
_collect_lock = asyncio.Lock()


def _run_loop():
    asyncio.set_event_loop(LOOP)
    LOOP.run_forever()


def run_coro(coro, timeout=45):
    return asyncio.run_coroutine_threadsafe(coro, LOOP).result(timeout=timeout)


async def get_account(force=False):
    global _account
    async with _acc_lock:
        if _account is not None and not force:
            return _account
        from pylitterbot import Account
        a = Account()
        await a.connect(username=os.environ["WHISKER_USERNAME"],
                        password=os.environ["WHISKER_PASSWORD"],
                        load_robots=True, load_pets=True)
        _account = a
        return _account


async def fetch_clip(event_id: str) -> dict:
    """Find the camera clip nearest a visit and return fresh signed URLs."""
    row = collector.find_event(event_id)
    if not row:
        return {"ok": False, "err": "unknown visit"}
    # stored timestamp is local naive (container TZ); make it UTC for date buckets
    vt = datetime.strptime(row["timestamp"], "%Y-%m-%d %H:%M:%S").astimezone().astimezone(timezone.utc)

    async def _pull():
        acc = await get_account()
        r = acc.robots[0]
        clips = {}
        for off in (-1, 0, 1):
            d = (vt.date() + timedelta(days=off)).strftime("%Y-%m-%d")
            for c in await r.get_camera_videos(date=d):
                clips[getattr(c, "id", None) or id(c)] = c
        return clips

    try:
        clips = await _pull()
    except Exception:
        await get_account(force=True)        # session went stale — reconnect once
        clips = await _pull()

    best, gap = None, 1e9
    for c in clips.values():
        ct = getattr(c, "created_at", None)
        if ct is None:
            continue
        if ct.tzinfo is None:
            ct = ct.replace(tzinfo=timezone.utc)
        g = abs((ct - vt).total_seconds())
        if g < gap:
            gap, best = g, c
    if best is None or gap > 300:
        return {"ok": False, "err": "no camera clip within 5 min of this visit"}
    raw = getattr(best, "raw", {}) or {}
    names = [p.get("petName", "").strip() for p in raw.get("petDetections", []) if p.get("petName")]
    ct = getattr(best, "created_at")
    if ct.tzinfo is None:
        ct = ct.replace(tzinfo=timezone.utc)
    return {"ok": True, "gap": int(gap),
            "camName": ", ".join(names) or "(camera saw no cat)",
            "time": ct.astimezone().strftime("%a %b %-d, %-I:%M:%S %p"),
            "thumb": getattr(best, "thumbnail_url", None),
            "hls": raw.get("hlsUrl")}


async def confirm(event_id: str, cat: str) -> dict:
    if not collector.find_event(event_id):
        return {"ok": False, "err": "unknown visit"}
    if cat == "clear":
        collector.clear_override(event_id)
    elif cat == "ignore":
        collector.set_override(event_id, "", ignore=True, note="not a real visit (dashboard)")
    else:
        collector.set_override(event_id, "" if cat in ("", "none", "unknown") else cat,
                               note="confirmed from dashboard video")
    async with _collect_lock:                # rebuild with full pet profiles
        await collector.run_once()
    return {"ok": True}


# ── HTTP ─────────────────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._file("dashboard.html", "text/html; charset=utf-8")
        if u.path.lstrip("/") in STATIC:
            return self._file(u.path.lstrip("/"), STATIC[u.path.lstrip("/")])
        if u.path == "/api/clip":
            eid = (parse_qs(u.query).get("event_id") or [""])[0]
            try:
                return self._send(200, run_coro(fetch_clip(eid)))
            except Exception as e:
                return self._send(200, {"ok": False, "err": str(e)})
        self._send(404, {"err": "not found"})

    def do_POST(self):
        from urllib.parse import urlparse
        if urlparse(self.path).path != "/api/confirm":
            return self._send(404, {"err": "not found"})
        n = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(n) or "{}")
            res = run_coro(confirm(body.get("event_id", ""), body.get("cat", "")), timeout=60)
            self._send(200, res)
        except Exception as e:
            self._send(200, {"ok": False, "err": str(e)})

    def _file(self, name, ctype):
        p = DATA_DIR / name
        if not p.exists():
            return self._send(404, b"not found", "text/plain")
        self._send(200, p.read_bytes(), ctype)

    def log_message(self, *a):
        pass


async def _collect_periodic():
    while True:
        try:
            async with _collect_lock:
                await collector.run_once()
        except Exception as exc:
            print(f"[collect] {type(exc).__name__}: {exc}", flush=True)
        await asyncio.sleep(INTERVAL)


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for name in ("chart.umd.min.js", "hls.min.js"):
        src = HERE / name
        if src.exists():
            shutil.copy2(src, DATA_DIR / name)
    ov_src, ov_dst = HERE / "overrides.json", DATA_DIR / "overrides.json"
    if ov_src.exists() and not ov_dst.exists():
        shutil.copy2(ov_src, ov_dst)
    out = DATA_DIR / "dashboard.html"
    if not out.exists():
        out.write_text("<!doctype html><meta http-equiv=refresh content=10>"
                       "<body style='font-family:sans-serif;padding:3em'>Collecting…",
                       encoding="utf-8")

    threading.Thread(target=_run_loop, daemon=True).start()
    asyncio.run_coroutine_threadsafe(_collect_periodic(), LOOP)
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"litter-robot-dashboard serving on :{PORT} (collect every {INTERVAL}s)", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
