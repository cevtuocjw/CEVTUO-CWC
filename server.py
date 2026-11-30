#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cevtuo-CWC 本地服务：静态页 + 共享复制游标 + 近期链接 API。

为什么不用 `python3 -m http.server`：
浏览器和 Tuna 脚本必须共用同一个「上次复制到哪一篇」的游标，而网页不能直接写文件。
游标存在 state/copied.json，页面通过 /api/marker 读写，Tuna 脚本通过 /api/recent 取数。

只绑 127.0.0.1；不对外。
"""

import json
import os
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
PUBLIC = os.path.join(ROOT, "public")
LINKS = os.path.join(PUBLIC, "links.json")
MARKER = os.path.join(ROOT, "state", "copied.json")
STATE = os.path.join(ROOT, "state.json")

_lock = threading.Lock()
_cache = {"mtime": None, "items": []}


def load_items():
    try:
        mtime = os.stat(LINKS).st_mtime_ns
    except OSError:
        return []
    if _cache["mtime"] != mtime:
        try:
            with open(LINKS, "r", encoding="utf-8") as fh:
                _cache["items"] = json.load(fh).get("items", [])
            _cache["mtime"] = mtime
        except (OSError, ValueError):
            return _cache["items"]
    return _cache["items"]


def load_marker():
    try:
        with open(MARKER, "r", encoding="utf-8") as fh:
            return int(json.load(fh).get("last_seq", 0) or 0)
    except (OSError, ValueError, TypeError):
        return 0


def save_marker(seq):
    os.makedirs(os.path.dirname(MARKER), exist_ok=True)
    tmp = MARKER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"last_seq": int(seq), "at": time.strftime("%Y-%m-%dT%H:%M:%S")}, fh)
    os.replace(tmp, MARKER)


def read_state():
    try:
        with open(STATE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def recent_payload(limit=0):
    items = [it for it in load_items() if not it.get("stale")]
    items.sort(key=lambda it: int(it.get("seq", 0)), reverse=True)
    marker = load_marker()
    if marker > 0:
        newer = [it for it in items if int(it.get("seq", 0)) > marker]
    else:
        # 还没有复制记录：跟页面一致，先给“新发现”的；再退最新 20 条
        newer = [it for it in items if it.get("first_seen")]
        if not newer:
            newer = items[:20]
    if limit:
        newer = newer[:limit]
    urls = [it["url"] for it in newer]
    max_seq = max([int(it.get("seq", 0)) for it in newer], default=marker)
    latest = newer[0] if newer else None
    return {
        "urls": urls,
        "count": len(urls),
        "marker": marker,
        "max_seq": max_seq,
        "latest": {"title": latest.get("title", ""), "url": latest["url"]} if latest else None,
    }


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=PUBLIC, **kwargs)

    def log_message(self, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/status":
            st = read_state()
            items = load_items()
            self._json({
                "count": len(items),
                "stale": sum(1 for it in items if it.get("stale")),
                "marker": load_marker(),
                "bg_ok": st.get("bg_ok"),
                "bg_at": st.get("bg_at", ""),
                "bg_error": st.get("bg_error", ""),
            })
            return
        if path == "/api/recent":
            q = parse_qs(urlparse(self.path).query)
            try:
                limit = max(0, int(q.get("limit", ["0"])[0] or 0))
            except ValueError:
                limit = 0
            self._json(recent_payload(limit))
            return
        if path == "/api/marker":
            self._json({"marker": load_marker()})
            return
        return super().do_GET()

    def do_POST(self):
        if urlparse(self.path).path != "/api/marker":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(min(length, 4096)) if length else b"{}"
            data = json.loads(body or b"{}")
            seq = int(data.get("seq", 0) or 0)
        except (ValueError, TypeError):
            self._json({"error": "bad json"}, 400)
            return
        with _lock:
            current = load_marker()
            if seq > current:
                save_marker(seq)
                current = seq
        self._json({"marker": current})


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 8132), Handler)
    server.daemon_threads = True
    print("Cevtuo-CWC on http://127.0.0.1:8132/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
