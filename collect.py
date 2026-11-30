#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收集微信内置浏览器打开过的公众号文章链接。

数据源（全部本地、明文）：
  1. Favicons  SQLite  -> icon_mapping.page_url，微信渲染过的每个页面都在这，
     按 rowid 递增写入，因此 rowid 顺序 ≈ 打开顺序。
  2. Sessions/Tabs_*   -> 当前打开（以及最近打开）的标签页 URL。

不用 History：multitab_<uid>/History 是 SQLCipher 加密的，没有密钥。

隐私：微信抓下来的原始 URL 带 key / pass_ticket / exportkey / uin 等登录凭证。
这里只保留 __biz / mid / idx / sn / chksm —— 少了 chksm 会被 302 到“未知错误”，
多了就是在磁盘上留一份你的会话凭证。
"""

import argparse
import html
import json
import os
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(ROOT, "cache")
LOG_DIR = os.path.join(ROOT, "logs")
PUBLIC_DIR = os.path.join(ROOT, "public")
LINKS_PATH = os.path.join(ROOT, "links.json")
STATE_PATH = os.path.join(ROOT, "state.json")
INDEX_PATH = os.path.join(PUBLIC_DIR, "index.html")
TXT_PATH = os.path.join(PUBLIC_DIR, "links.txt")
LATEST_PATH = os.path.join(PUBLIC_DIR, "latest.txt")
PUBLIC_JSON = os.path.join(PUBLIC_DIR, "links.json")
LOG_PATH = os.path.join(LOG_DIR, "collect.log")

PROFILE_BASE = os.path.expanduser(
    "~/Library/Containers/com.tencent.xinWeChat/Data/Documents/app_data/radium/web/profiles"
)

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)

OG_TITLE_PATTERNS = [
    re.compile(rb'<meta[^>]+property="og:title"[^>]+content="([^"]*)"'),
    re.compile(rb'<meta[^>]+content="([^"]*)"[^>]+property="og:title"'),
]
TITLE_PATTERN = re.compile(rb"<title>([^<]{1,300})</title>")
SHORT_TOKEN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
ARTICLE_QUERY = ("__biz", "mid", "idx", "sn", "chksm")


def log(msg, quiet=False):
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    if not quiet:
        print(line, flush=True)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def now_iso():
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def find_profile():
    best = None
    if not os.path.isdir(PROFILE_BASE):
        msg = "微信目录不存在: %s" % PROFILE_BASE
        log(msg)
        return None, msg
    try:
        names = os.listdir(PROFILE_BASE)
    except OSError as exc:
        # launchd 里常见 TCC 拒绝：Operation not permitted
        msg = "读不到微信目录: %s" % exc
        log(msg)
        return None, msg
    for name in names:
        fav = os.path.join(PROFILE_BASE, name, "Favicons")
        if not os.path.isfile(fav):
            continue
        try:
            size = os.path.getsize(fav)
        except OSError:
            continue
        # 微信实际在用的是最大的那份（multitab_<uid>），非 uid 的那份是空壳
        if best is None or size > best[0]:
            best = (size, os.path.join(PROFILE_BASE, name))
    return (best[1], "") if best else (None, "没有找到带 Favicons 的 profile")


def io_signature(profile):
    """只 stat，不读库：Favicons 与 Sessions 的 (mtime_ns, size)。

    10 秒轮询时，绝大多数 run 什么都没变；用这个签名直接退出，
    避免每 10 秒解析 1.3 MB 的 links.json。
    """
    try:
        st = os.stat(os.path.join(profile, "Favicons"))
    except OSError:
        return None
    sessions = []
    ses_dir = os.path.join(profile, "Sessions")
    try:
        names = os.listdir(ses_dir)
    except OSError:
        names = []
    for name in names:
        try:
            s = os.stat(os.path.join(ses_dir, name))
        except OSError:
            continue
        sessions.append([name, s.st_mtime_ns, s.st_size])
    sessions.sort()
    return {"fav": [st.st_mtime_ns, st.st_size], "sessions": sessions}


def sync_favicons(profile, quiet=False):
    """把 Favicons 复制一份再读。微信运行时会锁库，直接读会 SQLITE_BUSY。"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    src = os.path.join(profile, "Favicons")
    dst = os.path.join(CACHE_DIR, "Favicons.db")
    sig_path = os.path.join(CACHE_DIR, "Favicons.sig")
    try:
        st = os.stat(src)
        sig = "%d:%d" % (st.st_mtime_ns, st.st_size)
    except OSError as exc:
        log("读不到 Favicons: %s" % exc, quiet)
        return dst if os.path.isfile(dst) else None

    old_sig = ""
    try:
        with open(sig_path, "r", encoding="utf-8") as fh:
            old_sig = fh.read().strip()
    except OSError:
        pass
    if old_sig == sig and os.path.isfile(dst):
        return dst

    tmp = dst + ".tmp"
    for attempt in range(3):
        try:
            # APFS 上用 clonefile（cp -c）做写时复制：24MB 的库约 0.02 秒，
            # 不产生真实的数据拷贝；不支持时退回 shutil.copy2。
            cloned = False
            try:
                result = subprocess.run(
                    ["cp", "-c", src, tmp],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                cloned = result.returncode == 0
            except OSError:
                cloned = False
            if not cloned:
                shutil.copy2(src, tmp)
            con = sqlite3.connect(tmp, timeout=5)
            ok = con.execute("PRAGMA quick_check").fetchone()
            con.close()
            if ok and ok[0] == "ok":
                os.replace(tmp, dst)
                with open(sig_path, "w", encoding="utf-8") as fh:
                    fh.write(sig)
                return dst
            log("Favicons 副本 quick_check=%r，重试" % (ok,), quiet)
        except (OSError, sqlite3.Error) as exc:
            log("复制 Favicons 失败(%d/3): %s" % (attempt + 1, exc), quiet)
        try:
            os.remove(tmp)
        except OSError:
            pass
        time.sleep(0.6)

    log("沿用上一次的 Favicons 副本（本次没复制成功）", quiet)
    return dst if os.path.isfile(dst) else None


def read_favicons(db_path):
    con = sqlite3.connect(db_path, timeout=5)
    try:
        rows = con.execute(
            "SELECT id, page_url FROM icon_mapping "
            "WHERE page_url GLOB 'https://mp.weixin.qq.com/*' "
            "   OR page_url GLOB 'http://mp.weixin.qq.com/*' "
            "ORDER BY id"
        ).fetchall()
    finally:
        con.close()
    return rows


def canonical(url):
    """返回 (kind, key, clean_url)；不是文章页则 None。"""
    try:
        p = urlparse(url)
    except ValueError:
        return None
    if p.netloc != "mp.weixin.qq.com":
        return None

    # 现代分享短链：/s/<token>
    if p.path.startswith("/s/"):
        token = p.path[3:].strip("/")
        if SHORT_TOKEN.match(token):
            return ("short", token, "https://mp.weixin.qq.com/s/" + token)
        return None

    # 传统文章页：/s?__biz=...&mid=...&idx=...&sn=...&chksm=...
    if p.path == "/s":
        q = parse_qs(p.query)
        biz = q.get("__biz", [""])[0]
        mid = q.get("mid", [""])[0]
        idx = q.get("idx", [""])[0]
        if not (biz and mid and idx):
            return None
        params = [("__biz", biz), ("mid", mid), ("idx", idx)]
        for name in ("sn", "chksm"):
            val = q.get(name, [""])[0]
            if val:
                params.append((name, val))
        clean = "https://mp.weixin.qq.com/s?" + urlencode(params)
        return ("long", "%s:%s:%s" % (biz, mid, idx), clean)
    return None


def session_urls(profile):
    """Sessions/Tabs_* 是 Chromium 的会话序列化文件，明文，含当前标签页 URL。"""
    ses_dir = os.path.join(profile, "Sessions")
    found = []
    try:
        names = sorted(os.listdir(ses_dir), key=lambda n: os.path.getmtime(os.path.join(ses_dir, n)))
    except OSError:
        return found
    pat = re.compile(rb"https?://mp\.weixin\.qq\.com/(?:s/[A-Za-z0-9_-]{8,64}|s\?[^\x00\s\"'<>\\]{8,500})")
    for name in names:
        path = os.path.join(ses_dir, name)
        try:
            with open(path, "rb") as fh:
                blob = fh.read()
        except OSError:
            continue
        for match in pat.finditer(blob):
            found.append(match.group(0).decode("utf-8", "ignore"))
    return found


def _ssl_context():
    """框架版 Python 不自带 CA；优先 certifi，其次系统 bundle。"""
    candidates = []
    try:
        import certifi  # type: ignore
        candidates.append(certifi.where())
    except ImportError:
        pass
    candidates += ["/etc/ssl/cert.pem", "/opt/homebrew/etc/openssl@3/cert.pem"]
    for cafile in candidates:
        if cafile and os.path.isfile(cafile):
            try:
                return ssl.create_default_context(cafile=cafile)
            except (OSError, ssl.SSLError):
                continue
    return ssl.create_default_context()


def fetch_title(url, timeout=20, read_limit=512 * 1024):
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=_ssl_context()),
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            buf = b""
            while len(buf) < read_limit:
                chunk = resp.read(16384)
                if not chunk:
                    break
                buf += chunk
                for pat in OG_TITLE_PATTERNS:
                    match = pat.search(buf)
                    if match:
                        title = html.unescape(match.group(1).decode("utf-8", "ignore")).strip()
                        if title and title != "未知错误":
                            return title
            match = TITLE_PATTERN.search(buf)
            if match:
                title = html.unescape(match.group(1).decode("utf-8", "ignore")).strip()
                if title and title != "未知错误":
                    return title
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return None


def enrich_titles(items, limit, quiet=False, retry=False):
    targets = [it for it in items if not it.get("title") and (retry or not it.get("title_error"))]
    targets.sort(key=lambda it: it.get("seq", 0), reverse=True)
    ok = 0
    for i, item in enumerate(targets[:limit], 1):
        title = fetch_title(item["url"])
        if title:
            item["title"] = title
            item.pop("title_error", None)
            ok += 1
        else:
            item["title_error"] = now_iso()
        if i % 10 == 0:
            log("标题 %d/%d" % (i, min(limit, len(targets))), quiet)
        time.sleep(1.2)
    return ok


def build_index(items, state=None):
    state = state or {}
    os.makedirs(PUBLIC_DIR, exist_ok=True)
    ordered = sorted(items, key=lambda it: it.get("seq", 0), reverse=True)
    data = json.dumps(ordered, ensure_ascii=False).replace("</", "<\\/")
    with_title = sum(1 for it in ordered if it.get("title"))
    stale = sum(1 for it in ordered if it.get("stale"))
    fresh = [it for it in ordered if not it.get("stale")]
    today = datetime.now().strftime("%Y-%m-%d")
    new_today = sum(1 for it in ordered if it.get("first_seen", "").startswith(today))
    bg_ok = state.get("bg_ok")
    if bg_ok is True:
        bg_html = '<div class="bgstatus ok">后台采集正常 · 最后运行 %s</div>' % html.escape(
            str(state.get("bg_at", ""))
        )
    elif bg_ok is False:
        bg_html = (
            '<div class="bgstatus bad"><b>后台采集没有权限</b>：%s<br>'
            '去 系统设置 → 隐私与安全性 → 完全磁盘访问，添加 '
            '<code>%s</code>，等 2 分钟自动恢复。</div>'
        ) % (html.escape(str(state.get("bg_error", ""))), html.escape(os.path.realpath(sys.executable)))
    else:
        bg_html = ""

    page = INDEX_TEMPLATE
    page = page.replace("__BG__", bg_html)
    page = page.replace("__COUNT__", str(len(ordered)))
    page = page.replace("__WITH_TITLE__", str(with_title))
    page = page.replace("__STALE__", str(stale))
    page = page.replace("__NEW_TODAY__", str(new_today))
    page = page.replace("__GENERATED__", now_iso())
    page = page.replace("__DATA__", data)
    with open(INDEX_PATH, "w", encoding="utf-8") as fh:
        fh.write(page)

    with open(TXT_PATH, "w", encoding="utf-8") as fh:
        for it in fresh:
            fh.write(it["url"] + "\n")
    with open(LATEST_PATH, "w", encoding="utf-8") as fh:
        for it in fresh[:60]:
            fh.write(it["url"] + "\n")
    save_json(PUBLIC_JSON, {"version": 1, "generated_at": now_iso(), "items": ordered})


INDEX_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cevtuo-CWC · __COUNT__</title>
<link rel="icon" type="image/svg+xml" href="icon/CWC.svg">
<link rel="icon" type="image/png" sizes="64x64" href="icon/CWC-64.png">
<link rel="apple-touch-icon" href="icon/CWC-180.png">
<style>
:root{
  --bg:#faf9f6; --fg:#1c1b18; --muted:#6f6d66; --line:#e4e1da;
  --card:#ffffff; --soft:#f2f0ea; --accent:#166b4f; --accent-fg:#ffffff;
  --warn:#8a5a00;
}
@media (prefers-color-scheme:dark){
  :root{--bg:#131312; --fg:#efece4; --muted:#a5a29a; --line:#2e2c28;
        --card:#1b1a18; --soft:#23221f; --accent:#49c295; --accent-fg:#0c1712;
        --warn:#e0b062;}
}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--fg)}
body{font:15px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Noto Sans CJK SC",sans-serif}
header{position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--bg) 88%,transparent);
  backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
.wrap{max-width:1120px;margin:0 auto;padding:16px 20px}
.brand{display:flex;align-items:center;gap:11px;margin-bottom:7px}
.logo{width:36px;height:36px;border-radius:9px;display:block;box-shadow:0 1px 3px rgba(0,0,0,.16)}
.brandtext{min-width:0}
h1{margin:0;font-size:19px;font-weight:650;letter-spacing:.01em;line-height:1.15}
.sub{font-size:11.5px;color:var(--muted);letter-spacing:.03em;margin-top:1px}
.meta{color:var(--muted);font-size:13px}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:12px}
input[type=search]{flex:1 1 240px;min-width:200px;padding:8px 11px;border:1px solid var(--line);
  border-radius:8px;background:var(--card);color:var(--fg);font-size:14px}
button{font:inherit;font-size:13px;padding:7px 11px;border:1px solid var(--line);
  border-radius:8px;background:var(--card);color:var(--fg);cursor:pointer}
button:hover{background:var(--soft)}
button.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-fg)}
button:disabled{opacity:.45;cursor:default}
label.chk{display:flex;gap:6px;align-items:center;font-size:13px;color:var(--muted);cursor:pointer}
main{max-width:1120px;margin:0 auto;padding:14px 20px 60px}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;vertical-align:top;padding:9px 8px;border-bottom:1px solid var(--line)}
th{font-size:12px;color:var(--muted);font-weight:600;background:var(--bg)}
td.c{width:26px}
td.t{max-width:640px}
.title{font-weight:550;color:var(--fg);text-decoration:none;display:block}
.title:hover{color:var(--accent)}
.untitled{color:var(--muted);font-weight:400}
.url{font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--muted);
  word-break:break-all;margin-top:2px}
.biz{font:11px ui-monospace,Menlo,monospace;color:var(--muted)}
.date{font-size:12px;color:var(--muted);white-space:nowrap}
.mini{font-size:12px;padding:4px 7px;border-radius:6px}
.badge{display:inline-block;margin-left:6px;padding:1px 5px;border-radius:4px;
  background:var(--soft);color:var(--warn);font-size:11px;border:1px solid var(--line);vertical-align:1px}
.empty{padding:48px 0;text-align:center;color:var(--muted)}
.banner{margin-top:12px;font-size:12px;color:var(--muted);line-height:1.55}
.banner b{color:var(--warn);font-weight:600}
.bgstatus{margin-top:10px;padding:8px 11px;border-radius:8px;font-size:12.5px;line-height:1.6;border:1px solid var(--line)}
.bgstatus.ok{color:var(--muted);background:var(--soft)}
.bgstatus.bad{color:var(--fg);background:color-mix(in srgb,var(--warn) 15%,var(--bg));border-color:var(--warn)}
.bgstatus code{font-family:ui-monospace,Menlo,monospace;font-size:11.5px;word-break:break-all}
.selinfo{font-size:13px;color:var(--accent);font-weight:600;margin-left:auto}
.live{margin-top:8px;padding:5px 11px;border:1px solid var(--accent);border-radius:999px;
  background:color-mix(in srgb,var(--accent) 12%,transparent);color:var(--accent);
  font-size:12.5px;font-weight:600;cursor:pointer}
tr.row{transition:background .12s}
tr.row:hover{background:color-mix(in srgb,var(--soft) 65%,transparent)}
tr.sel{background:color-mix(in srgb,var(--accent) 13%,transparent)}
tr.sel:hover{background:color-mix(in srgb,var(--accent) 19%,transparent)}
.pager{display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:center;
  padding:20px 0 8px;font-size:13px;color:var(--muted)}
.pager .jump{display:flex;gap:6px;align-items:center}
.pager input[type=number]{width:66px;padding:5px 7px;border:1px solid var(--line);
  border-radius:6px;background:var(--card);color:var(--fg);font:inherit}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:var(--fg);
  color:var(--bg);padding:9px 14px;border-radius:8px;font-size:13px;opacity:0;
  transition:opacity .18s;pointer-events:none}
.toast.on{opacity:1}
@media (max-width:680px){th:nth-child(3),td:nth-child(3),th:nth-child(4),td:nth-child(4){display:none}}
</style>
</head>
<body>
<header>
  <div class="wrap">
    <div class="brand">
      <img class="logo" src="icon/CWC-64.png" alt="">
      <div class="brandtext">
        <h1>Cevtuo-CWC</h1>
        <div class="sub">微信公众号文章链接</div>
      </div>
    </div>
    <div class="meta">共 <b id="count">__COUNT__</b> 篇 · 有标题 __WITH_TITLE__ · 可能失效 __STALE__ · 今日发现 __NEW_TODAY__ · 生成于 __GENERATED__</div>
    <button id="live" class="live" hidden></button>
    <div class="bar">
      <input id="q" type="search" placeholder="搜标题、链接或 __biz…">
      <label class="chk"><input id="onlyTitle" type="checkbox"> 只看有标题</label>
      <label class="chk"><input id="onlyNew" type="checkbox"> 只看新发现</label>
      <label class="chk"><input id="showStale" type="checkbox"> 含可能失效</label>
      <span id="selInfo" class="selinfo"></span>
    </div>
    <div class="bar">
      <button id="recent" class="primary" title="选中上次复制之后的新文章（不会直接复制）">近期复制</button>
      <button id="selPage">全选本页</button>
      <button id="selAll">全选筛选结果</button>
      <button id="clear">清空</button>
      <button id="copySel" class="primary" disabled>复制选中 (0)</button>
      <button id="reload">刷新</button>
    </div>
    <div class="banner">
      来源：微信内置浏览器（Chromium）的 Favicons 记录 + 当前标签页会话文件。
      链接已剥掉 <b>key / pass_ticket / exportkey</b> 等登录凭证，只保留文章标识与 <b>chksm</b>。
      回填条目只标“历史”（顺序按微信写入 favicon 记录的先后）；新条目记录首次发现时间。
    </div>
    <div id="bg">__BG__</div>
  </div>
</header>
<main>
  <table>
    <thead><tr><th class="c"></th><th class="t">标题 / 链接</th><th>公众号</th><th>收录</th><th></th></tr></thead>
    <tbody id="rows"></tbody>
  </table>
  <div class="pager">
    <button id="first">« 首页</button>
    <button id="prev">‹ 上一页</button>
    <span id="pinfo"></span>
    <button id="next">下一页 ›</button>
    <button id="last">末页 »</button>
    <span class="jump">跳至 <input id="jump" type="number" min="1" value="1"> 页</span>
  </div>
  <div id="empty" class="empty" hidden>没有匹配的文章</div>
</main>
<div id="toast" class="toast"></div>
<script>
const DATA = __DATA__;
const PAGE_SIZE = 100;
const $ = id => document.getElementById(id);
const rowsEl = $("rows"), emptyEl = $("empty");
const copyBtn = $("copySel"), qEl = $("q");
const onlyTitleEl = $("onlyTitle"), onlyNewEl = $("onlyNew"), showStaleEl = $("showStale");

let page = Number(sessionStorage.getItem("wx.page") || 1) || 1;
let anchorKey = sessionStorage.getItem("wx.anchor") || null;
let selected = new Set();
try { selected = new Set(JSON.parse(sessionStorage.getItem("wx.sel") || "[]")); } catch (e) {}
let lastCopiedSeq = Number(localStorage.getItem("wx.lastCopiedSeq") || 0) || 0;
let lastAct = Date.now();

function esc(s){return String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
function shortBiz(b){return b ? b.slice(0,14) : "";}
function fmtDate(s){return s ? s.slice(0,16).replace("T"," ") : "";}

function filtered(){
  const q = qEl.value.trim().toLowerCase();
  const only = onlyTitleEl.checked;
  const onlyNew = onlyNewEl.checked;
  const showStale = showStaleEl.checked;
  return DATA.filter(it => {
    if (only && !it.title) return false;
    if (onlyNew && !it.first_seen) return false;
    if (it.stale && !showStale) return false;
    if (!q) return true;
    return (it.title||"").toLowerCase().includes(q) || it.url.toLowerCase().includes(q) || (it.key||"").toLowerCase().includes(q);
  });
}
function pagesOf(n){ return Math.max(1, Math.ceil(n / PAGE_SIZE)); }
function persistSel(){
  sessionStorage.setItem("wx.sel", JSON.stringify([...selected]));
  sessionStorage.setItem("wx.anchor", anchorKey || "");
  sessionStorage.setItem("wx.page", String(page));
}
function syncOnly(){
  copyBtn.disabled = selected.size === 0;
  copyBtn.textContent = "复制选中 (" + selected.size + ")";
  $("selInfo").textContent = selected.size ? "已选 " + selected.size + " 条" : "";
  $("recent").title = (lastCopiedSeq
    ? "上次复制到 seq " + lastCopiedSeq + "。"
    : "还没有复制记录，先选一段复制一次。") + "点击只选中，不会直接复制。";
}
function render(opts){
  opts = opts || {};
  const list = filtered();
  const pages = pagesOf(list.length);
  if (page > pages) page = pages;
  if (page < 1) page = 1;
  const start = (page - 1) * PAGE_SIZE;
  const slice = list.slice(start, start + PAGE_SIZE);
  rowsEl.innerHTML = slice.map(it => {
    const key = it.key;
    const title = it.title ? esc(it.title) : '<span class="untitled">（未取标题）</span>';
    const badge = it.stale ? '<span class="badge">可能失效</span>' : "";
    const biz = it.biz || "";
    const url = esc(it.url);
    const sel = selected.has(key) ? " sel" : "";
    return `<tr data-key="${esc(key)}" class="row${sel}">
      <td class="c"><input type="checkbox" ${selected.has(key) ? "checked" : ""}></td>
      <td class="t"><a class="title" href="${url}" target="_blank" rel="noopener">${title}</a>${badge}
        <div class="url">${url}</div></td>
      <td class="biz" title="${esc(it.key)}">${esc(shortBiz(biz))}</td>
      <td class="date">${esc(it.first_seen ? fmtDate(it.first_seen) : "历史")}</td>
      <td><button class="mini copyOne">复制链接</button></td>
    </tr>`;
  }).join("");
  emptyEl.hidden = list.length > 0;
  $("count").textContent = DATA.length;
  rowsEl.querySelectorAll("tr").forEach(tr => {
    const key = tr.dataset.key;
    tr.addEventListener("click", e => {
      if (e.target.closest("a,button,input,label")) return;
      rangeSelect(key, e.metaKey || e.shiftKey);
    });
    tr.querySelector("input[type=checkbox]").addEventListener("change", e => {
      if (e.target.checked) selected.add(key); else selected.delete(key);
      anchorKey = key;
      persistSel();
      tr.classList.toggle("sel", e.target.checked);
      syncOnly();
    });
    tr.querySelector(".copyOne").addEventListener("click", e => {
      e.stopPropagation();
      const it = DATA.find(x => x.key === key);
      if (it) copyURLs([it.url], [it]);
    });
  });
  updatePager(list.length, pages, start);
  syncOnly();
  persistSel();
  if (opts.scroll) {
    const top = document.querySelector("main").offsetTop;
    window.scrollTo({top: Math.max(0, top - 8)});
  }
}
function rangeSelect(key, extend){
  const list = filtered();
  const idx = list.findIndex(it => it.key === key);
  if (idx < 0) return;
  const a = anchorKey ? list.findIndex(it => it.key === anchorKey) : -1;
  if (extend && a >= 0) {
    const lo = Math.min(a, idx), hi = Math.max(a, idx);
    for (let i = lo; i <= hi; i++) selected.add(list[i].key);
  } else {
    selected.clear();
    selected.add(key);
  }
  if (!extend || a < 0) anchorKey = key;
  persistSel();
  render();
}
function updatePager(total, pages, start){
  const end = Math.min(start + PAGE_SIZE, total);
  $("pinfo").textContent = total
    ? ("第 " + page + " / " + pages + " 页 · " + (start + 1) + "–" + end + " / " + total + " 条")
    : "0 条";
  $("prev").disabled = page <= 1;
  $("first").disabled = page <= 1;
  $("next").disabled = page >= pages;
  $("last").disabled = page >= pages;
  $("jump").max = pages;
  $("jump").value = page;
}
function go(p){
  page = p;
  anchorKey = null;
  persistSel();
  render({scroll: true});
}
async function pullMarker(){
  try {
    const r = await fetch("/api/marker?t=" + Date.now(), {cache: "no-store"});
    if (!r.ok) return;
    const j = await r.json();
    if (typeof j.marker === "number" && j.marker > lastCopiedSeq){
      lastCopiedSeq = j.marker;
      localStorage.setItem("wx.lastCopiedSeq", String(lastCopiedSeq));
      syncOnly();
    }
  } catch (e) {}
}
function pushMarker(seq){
  try {
    fetch("/api/marker", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({seq: seq}),
    });
  } catch (e) {}
}
function copyURLs(urls, items){
  if (!urls.length){ toast("没有可复制的链接"); return; }
  copyText(urls.join("\\n"));
  if (items && items.length){
    const maxSeq = Math.max(...items.map(it => it.seq || 0));
    if (maxSeq > lastCopiedSeq){
      lastCopiedSeq = maxSeq;
      localStorage.setItem("wx.lastCopiedSeq", String(lastCopiedSeq));
      pushMarker(lastCopiedSeq);
    }
  }
  syncOnly();
}
function copyText(text){
  if (navigator.clipboard && window.isSecureContext){
    navigator.clipboard.writeText(text).then(
      ()=>toast("已复制 " + text.split("\\n").length + " 条"),
      ()=>fallback(text)
    );
  } else fallback(text);
}
function fallback(text){
  const ta = document.createElement("textarea");
  ta.value = text; document.body.appendChild(ta); ta.select();
  try { document.execCommand("copy"); toast("已复制"); } catch(e){ toast("复制失败"); }
  ta.remove();
}
let toastTimer;
function toast(msg){
  const el = $("toast");
  el.textContent = msg; el.classList.add("on");
  clearTimeout(toastTimer); toastTimer = setTimeout(()=>el.classList.remove("on"), 1600);
}

qEl.addEventListener("input", () => { page = 1; render({scroll: true}); });
onlyTitleEl.addEventListener("change", () => { page = 1; render({scroll: true}); });
onlyNewEl.addEventListener("change", () => { page = 1; render({scroll: true}); });
showStaleEl.addEventListener("change", () => { page = 1; render({scroll: true}); });

$("recent").addEventListener("click", async () => {
  await pullMarker();
  const all = DATA.filter(it => !it.stale).sort((a, b) => b.seq - a.seq);
  let newer;
  if (lastCopiedSeq > 0){
    newer = all.filter(it => it.seq > lastCopiedSeq);
  } else {
    newer = all.filter(it => it.first_seen);
    if (!newer.length) newer = all.slice(0, 20);
  }
  if (!newer.length){ toast("上次复制之后没有新文章"); return; }
  qEl.value = ""; onlyTitleEl.checked = false; onlyNewEl.checked = false; showStaleEl.checked = false;
  selected.clear();
  newer.forEach(it => selected.add(it.key));
  anchorKey = newer[newer.length - 1].key;
  page = 1;
  persistSel();
  render({scroll: true});
  toast("已选中 " + newer.length + " 条" + (lastCopiedSeq ? "（上次复制之后）" : "（还没有复制记录，先选了最新一批）"));
});
$("selPage").addEventListener("click", () => {
  const list = filtered();
  const start = (page - 1) * PAGE_SIZE;
  list.slice(start, start + PAGE_SIZE).forEach(it => selected.add(it.key));
  persistSel(); render();
});
$("selAll").addEventListener("click", () => {
  filtered().forEach(it => selected.add(it.key));
  persistSel(); render();
});
$("clear").addEventListener("click", () => {
  selected.clear(); anchorKey = null; persistSel(); render();
});
copyBtn.addEventListener("click", () => {
  const picked = DATA.filter(it => selected.has(it.key) && !it.stale).sort((a, b) => b.seq - a.seq);
  const skipped = selected.size - picked.length;
  if (!picked.length){ toast("选中的都是可能失效的链接"); return; }
  copyURLs(picked.map(it => it.url), picked);
  if (skipped) toast("已复制 " + picked.length + " 条（跳过 " + skipped + " 条失效）");
});
$("reload").addEventListener("click", () => location.reload());
$("prev").addEventListener("click", () => go(page - 1));
$("next").addEventListener("click", () => go(page + 1));
$("first").addEventListener("click", () => go(1));
$("last").addEventListener("click", () => go(pagesOf(filtered().length)));
$("jump").addEventListener("change", e => {
  const p = Math.max(1, Math.floor(Number(e.target.value) || 1));
  go(p);
});

["click","keydown","input","scroll"].forEach(ev => {
  document.addEventListener(ev, () => { lastAct = Date.now(); }, true);
});
window.addEventListener("scroll", () => {
  sessionStorage.setItem("wx.scroll", String(window.scrollY));
}, {passive: true});
window.addEventListener("load", () => {
  const y = Number(sessionStorage.getItem("wx.scroll") || 0);
  if (y) setTimeout(() => window.scrollTo(0, y), 0);
});
setInterval(() => {
  if (!selected.size && Date.now() - lastAct > 90000) location.reload();
}, 30000);

async function checkLive(){
  try {
    const r = await fetch("/api/status?t=" + Date.now(), {cache: "no-store"});
    if (!r.ok) return;
    const j = await r.json();
    const diff = (j.count || 0) - DATA.length;
    const el = $("live");
    if (diff > 0){
      el.textContent = "有 " + diff + " 篇新文章 · 点击刷新";
      el.hidden = false;
    } else {
      el.hidden = true;
    }
    const bg = document.querySelector(".bgstatus");
    if (bg && typeof j.bg_ok === "boolean"){
      if (j.bg_ok){
        bg.className = "bgstatus ok";
        bg.textContent = "后台采集正常 · 最后运行 " + (j.bg_at || "");
      } else {
        bg.className = "bgstatus bad";
        bg.textContent = "后台采集没有权限：" + (j.bg_error || "") +
          "。去 系统设置 → 隐私与安全性 → 完全磁盘访问，添加解释器后等 2 分钟。";
      }
    }
  } catch (e) {}
}
$("live").addEventListener("click", () => location.reload());
setInterval(checkLive, 5000);
checkLive();

render();
pullMarker();
</script>
</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser(description="收集微信内置浏览器打开过的公众号文章链接")
    ap.add_argument("--backfill", action="store_true", help="从头重扫 Favicons（默认也会，只是有水位时只取新增）")
    ap.add_argument("--titles", type=int, default=0, help="为最新的 N 篇抓标题（默认 0）")
    ap.add_argument("--no-auto-titles", action="store_true", help="不给新发现的条目自动补标题")
    ap.add_argument("--retry-titles", action="store_true", help="重试之前失败的标题")
    ap.add_argument("--rebuild", action="store_true", help="不读库，只按 links.json 重新生成页面")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--background", action="store_true", help="launchd 调用：记录后台采集状态")
    ap.add_argument("--profile", help="手动指定 profile 目录")
    args = ap.parse_args()

    os.makedirs(CACHE_DIR, exist_ok=True)

    state = load_json(STATE_PATH, {})
    forced = args.rebuild or args.backfill or args.titles or args.retry_titles
    profile = None
    perr = ""
    sig = None
    if not args.rebuild:
        profile, perr = (args.profile, "") if args.profile else find_profile()
        if profile:
            sig = io_signature(profile)
            if not forced and sig is not None and state.get("io_sig") == sig:
                state["last_run"] = now_iso()
                if args.background:
                    state["bg_ok"] = True
                    state["bg_error"] = ""
                    state["bg_at"] = now_iso()
                save_json(STATE_PATH, state)
                return

    data = load_json(LINKS_PATH, {"version": 1, "items": []})
    items = {it["key"]: it for it in data.get("items", []) if it.get("key")}

    # 老数据没有 biz / stale 字段：从 key / url 里补；key 形如 long:<biz>:<mid>:<idx>
    for it in items.values():
        if "biz" not in it:
            parts = it["key"].split(":")
            it["biz"] = parts[1] if (it.get("kind") == "long" and len(parts) > 2) else ""
        it.setdefault(
            "stale",
            it.get("kind") == "long" and "chksm=" not in it.get("url", ""),
        )

    # 首次回填的那批没有真实发现时间，统一标成历史；只做一次
    if not state.get("backfill_marked"):
        for it in items.values():
            it["first_seen"] = ""
            it["backfill"] = True
        state["backfill_marked"] = True

    added_total = 0
    prev_bg = state.get("bg_ok")

    if not args.rebuild:
        if not profile:
            if args.background:
                state["bg_ok"] = False
                state["bg_error"] = perr or "找不到微信 profile"
                state["bg_at"] = now_iso()
            log("找不到微信 profile（%s），跳过采集" % (perr or "未知原因"), args.quiet)
        else:
            if args.background:
                state["bg_ok"] = True
                state["bg_error"] = ""
                state["bg_at"] = now_iso()
            db_path = sync_favicons(profile, args.quiet)
            if db_path:
                try:
                    rows = read_favicons(db_path)
                except sqlite3.Error as exc:
                    log("读 Favicons 失败: %s" % exc, args.quiet)
                    rows = []
                if rows:
                    max_id = max(r[0] for r in rows)
                    watermark = 0 if args.backfill else int(state.get("fav_rowid", 0) or 0)
                    if watermark and max_id < watermark:
                        log("Favicons 被重建（max_id < 水位），从头扫", args.quiet)
                        watermark = 0
                    next_seq = int(state.get("next_seq", 1) or 1)
                    added = 0
                    is_backfill = watermark == 0
                    for row_id, url in rows:
                        if row_id <= watermark:
                            continue
                        found = canonical(url)
                        if not found:
                            continue
                        kind, key, clean = found
                        full_key = "%s:%s" % (kind, key)
                        if full_key in items:
                            continue
                        items[full_key] = {
                            "key": full_key,
                            "kind": kind,
                            "url": clean,
                            "title": "",
                            "biz": key.split(":")[0] if kind == "long" else "",
                            "stale": kind == "long" and "chksm=" not in clean,
                            "first_seen": "" if is_backfill else now_iso(),
                            "backfill": is_backfill,
                            "seq": next_seq,
                        }
                        next_seq += 1
                        added += 1
                    state["fav_rowid"] = max_id
                    state["next_seq"] = next_seq
                    if added:
                        log("Favicons 新增 %d 篇" % added, args.quiet)
                    added_total += added

            # 当前标签页：很多时候文章还没写 favicon，Sessions 已经先有了
            next_seq = int(state.get("next_seq", 1) or 1)
            added = 0
            for url in session_urls(profile):
                found = canonical(url)
                if not found:
                    continue
                kind, key, clean = found
                full_key = "%s:%s" % (kind, key)
                if full_key in items:
                    continue
                items[full_key] = {
                    "key": full_key,
                    "kind": kind,
                    "url": clean,
                    "title": "",
                    "biz": key.split(":")[0] if kind == "long" else "",
                    "stale": kind == "long" and "chksm=" not in clean,
                    "first_seen": now_iso(),
                    "backfill": False,
                    "seq": next_seq,
                }
                next_seq += 1
                added += 1
            state["next_seq"] = next_seq
            state["last_run"] = now_iso()
            if added:
                log("Sessions 新增 %d 篇" % added, args.quiet)
            added_total += added

    ordered = sorted(items.values(), key=lambda it: it.get("seq", 0))
    titled = 0
    if not args.rebuild and not args.no_auto_titles:
        pending = [
            it for it in ordered
            if it.get("first_seen") and not it.get("title") and not it.get("title_error")
        ]
        if pending:
            got = enrich_titles(pending, 5, args.quiet)
            if got:
                titled += got
                log("自动补标题 +%d" % got, args.quiet)
    if args.titles:
        got = enrich_titles(ordered, args.titles, args.quiet, args.retry_titles)
        log("标题抓取成功 %d/%d" % (got, args.titles), args.quiet)

    status_flip = args.background and prev_bg != state.get("bg_ok")
    changed = bool(added_total) or status_flip or bool(titled)
    need_build = changed or not args.quiet or not os.path.exists(LINKS_PATH)
    if sig is not None:
        state["io_sig"] = sig
    save_json(STATE_PATH, state)
    if need_build:
        save_json(LINKS_PATH, {"version": 1, "generated_at": now_iso(), "items": ordered})
        build_index(ordered, state)
        log("写入 %d 篇（新增 %d）→ index.html / links.txt / latest.txt"
            % (len(ordered), added_total), args.quiet)


if __name__ == "__main__":
    main()
