#!/usr/bin/python3
# -*- coding: utf-8 -*-
# @tuna.name Cevtuo-CWC 近期复制
# @tuna.subtitle 复制“上次复制之后”的新文章链接（一行一个）
# @tuna.icon symbol:link.circle
# @tuna.mode inline
# @tuna.input none
# @tuna.output text
#
# Tuna 用法：Fuzzy Mode 输入 Cevtuo-CWC 近期复制 → 回车
# 命令行：  ~/Library/Scripts/cevtuo-cwc-recent.py
#           ~/Library/Scripts/cevtuo-cwc-recent.py --dry-run
#
# 游标与网页共用：state/copied.json，网页复制后会 POST 到 /api/marker。
# 服务没起时退回直接读 public/links.json + state/copied.json。

import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.expanduser(os.environ.get("CEVTUO_CWC_ROOT", "~/Cevtuo-CWC"))
API = "http://127.0.0.1:8132"
MARKER = os.path.join(ROOT, "state", "copied.json")
LINKS = os.path.join(ROOT, "public", "links.json")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LOG = os.path.join(ROOT, "logs", "tuna.log")


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def api_get(path, timeout=4):
    with OPENER.open(API + path, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_post_marker(seq, timeout=4):
    body = json.dumps({"seq": int(seq)}).encode("utf-8")
    req = urllib.request.Request(
        API + "/api/marker",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def marker_from_file():
    try:
        with open(MARKER, "r", encoding="utf-8") as fh:
            return int(json.load(fh).get("last_seq", 0) or 0)
    except (OSError, ValueError, TypeError):
        return 0


def save_marker_file(seq):
    os.makedirs(os.path.dirname(MARKER), exist_ok=True)
    tmp = MARKER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"last_seq": int(seq), "at": time.strftime("%Y-%m-%dT%H:%M:%S")}, fh)
    os.replace(tmp, MARKER)


def recent_from_api():
    data = api_get("/api/recent?t=%s" % time.time())
    return data["urls"], int(data.get("max_seq", 0)), int(data.get("marker", 0)), data.get("latest")


def recent_from_file():
    with open(LINKS, "r", encoding="utf-8") as fh:
        items = [it for it in json.load(fh).get("items", []) if not it.get("stale")]
    items.sort(key=lambda it: int(it.get("seq", 0)), reverse=True)
    marker = marker_from_file()
    if marker > 0:
        newer = [it for it in items if int(it.get("seq", 0)) > marker]
    else:
        newer = [it for it in items if it.get("first_seen")]
        if not newer:
            newer = items[:20]
    latest = newer[0] if newer else None
    return (
        [it["url"] for it in newer],
        int(latest.get("seq", 0)) if latest else marker,
        marker,
        latest,
    )


def main():
    args = sys.argv[1:]
    dry = "--dry-run" in args
    limit = 0
    if "--limit" in args:
        try:
            limit = max(0, int(args[args.index("--limit") + 1]))
        except (IndexError, ValueError):
            limit = 0

    latest = None
    try:
        urls, max_seq, marker, latest = recent_from_api()
    except Exception:
        try:
            urls, max_seq, marker, latest = recent_from_file()
        except Exception as exc:
            print("读不到 CWC 数据：%s" % exc)
            return 1

    if limit:
        urls = urls[:limit]
        if not urls:
            max_seq = marker

    if not urls:
        log("recent: none marker=%d" % marker)
        print("上次复制之后没有新文章。")
        return 0

    if dry:
        print("DRY %d 条 · marker=%d · max=%d" % (len(urls), marker, max_seq))
        print(urls[0])
        return 0

    subprocess.run(["/usr/bin/pbcopy"], input="\n".join(urls).encode("utf-8"), check=True)
    try:
        api_post_marker(max_seq)
    except Exception:
        save_marker_file(max_seq)

    title = (latest or {}).get("title") or "（无标题）"
    log("recent: copied=%d marker=%d" % (len(urls), max_seq))
    print("已复制 %d 条 · 最新：%s" % (len(urls), title[:60]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
