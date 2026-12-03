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
import fcntl
import html
import http.client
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
from contextlib import contextmanager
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
LOCK_PATH = os.path.join(ROOT, "state", "collect.lock")
COPIED_PATH = os.path.join(ROOT, "state", "copied.json")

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

# 短链 /s/<token> 不会 302 到长链，但页面脚本里有文章自身的标识。
# 变量在约 470 KB 处出现，读 768 KB 足够；解析到四个变量就提前断开。
SHORT_VAR_PATTERNS = {
    name: re.compile((r'var %s\s*=\s*"([^"]{0,400})"' % name).encode("ascii"))
    for name in ("biz", "mid", "idx", "sn")
}
SHORT_PAGE_LIMIT = 768 * 1024
RESOLVE_COOLDOWN = 30 * 60
RESOLVE_MAX_ATTEMPTS = 3

# 另一种短链页面（活动/临时链接）不写 var biz，而是在脚本对象里写
# bizuin / mid / idx，值用单引号，且后面常跟 ` * 1`。
SHORT_FALLBACK_BIZ = re.compile(rb"bizuin:\s*'([^']{4,200})'")
SHORT_FALLBACK_MID = re.compile(rb"\bmid:\s*'(\d{4,})'")
SHORT_FALLBACK_IDX = re.compile(rb"\bidx:\s*'(\d{1,3})'")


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


def save_text(path, text):
    # 先写临时文件再替换：server 正在对外供页时不会读到写了一半的 1.4 MB HTML
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def now_iso():
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


@contextmanager
def collect_lock(timeout=180):
    """跨进程写锁：launchd 采集与页面「补标题」不能同时改 links.json。

    只锁「读 → 改 → 写」这一段；复制链接只读 public 下的文件，不受影响。
    """
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    fh = open(LOCK_PATH, "a+")
    deadline = time.time() + timeout
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise TimeoutError("collect.lock 等待超时")
                time.sleep(0.2)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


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


def parse_short_page(blob):
    """从短链页面里取出文章自身的 biz / mid / idx。

    短链不会 302，页面脚本里的 `var biz = "..."` 才是这篇文章的真身。
    拿不到（登录页、验证页、文章已删）就返回 None，交给后面的标题兜底。
    """
    found = {}
    for name, pattern in SHORT_VAR_PATTERNS.items():
        match = pattern.search(blob)
        if not match:
            break
        value = html.unescape(match.group(1).decode("utf-8", "ignore")).strip()
        if not value:
            break
        found[name] = value
    if len(found) == 4 and found["mid"].isdigit() and found["idx"].isdigit():
        return found["biz"], found["mid"], found["idx"]

    # 备用格式：从 bizuin 开始向后找同一对象里的 mid / idx，
    # 避免误抓脚本里别处的 mid。
    biz = SHORT_FALLBACK_BIZ.search(blob)
    if not biz:
        return None
    window = blob[biz.start():biz.start() + 8000]
    mid = SHORT_FALLBACK_MID.search(window)
    idx = SHORT_FALLBACK_IDX.search(window)
    if not (mid and idx):
        return None
    return (
        html.unescape(biz.group(1).decode("utf-8", "ignore")).strip(),
        mid.group(1).decode("ascii", "ignore"),
        idx.group(1).decode("ascii", "ignore"),
    )


def article_key(item):
    """同一篇文章的身份：biz:mid:idx。长链与短链都归到这里。"""
    art = item.get("article") or ""
    if art:
        return art
    key = item.get("key") or ""
    if key.startswith("long:"):
        return key[len("long:"):]
    return ""


def _norm_title(title):
    return re.sub(r"\s+", " ", title or "").strip()


def _url_score(item):
    """合并时选哪个 URL：带 chksm 的长链最稳，其次是短链，最后是无 chksm 长链。"""
    url = item.get("url") or ""
    if item.get("kind") == "long":
        return 3 if "chksm=" in url else 1
    return 2


def merge_item(dst, src):
    """把 src 的信息并进 dst；dst 的 key / 身份不变。返回是否有改动。"""
    changed = False

    if not dst.get("title") and src.get("title"):
        dst["title"] = src["title"]
        dst.pop("title_error", None)
        dst.pop("title_attempts", None)
        changed = True

    sfs = src.get("first_seen") or ""
    dfs = dst.get("first_seen") or ""
    if sfs and (not dfs or sfs < dfs):
        dst["first_seen"] = sfs
        dst["backfill"] = bool(src.get("backfill"))
        changed = True

    sls = src.get("last_seen") or ""
    dls = dst.get("last_seen") or ""
    if sls and (not dls or sls > dls):
        dst["last_seen"] = sls
        changed = True

    sseq = int(src.get("seq", 0) or 0)
    dseq = int(dst.get("seq", 0) or 0)
    if sseq and (not dseq or sseq < dseq):
        dst["seq"] = sseq
        changed = True

    if not dst.get("biz") and src.get("biz"):
        dst["biz"] = src["biz"]
        changed = True

    if not dst.get("article") and src.get("article"):
        dst["article"] = src["article"]
        changed = True

    if _url_score(src) > _url_score(dst):
        dst["url"] = src["url"]
        dst["kind"] = src.get("kind", dst.get("kind", ""))
        dst["stale"] = bool(src.get("stale"))
        changed = True

    return changed


def prepare_items(items):
    """老数据补字段：biz / article / stale。可重复调用。"""
    for it in items.values():
        if "biz" not in it:
            parts = it.get("key", "").split(":")
            it["biz"] = parts[1] if (it.get("kind") == "long" and len(parts) > 2) else ""
        if not it.get("article"):
            key = it.get("key", "")
            it["article"] = key[len("long:"):] if (it.get("kind") == "long" and key.startswith("long:")) else ""
        it.setdefault(
            "stale",
            it.get("kind") == "long" and "chksm=" not in it.get("url", ""),
        )


def article_map(items):
    """article -> 当前代表条目 key。同一篇有长短链时优先带 chksm 的长链。"""
    mapping = {}
    for it in items.values():
        art = article_key(it)
        if not art:
            continue
        current = mapping.get(art)
        if current is None or _url_score(it) > _url_score(items[current]):
            mapping[art] = it["key"]
    return mapping


def upsert_item(items, by_article, item, touch=False):
    """插入一条；若同一篇文章已有长短链，合并而不是新增。

    touch=True 用于「现在又打开了一次」：合并后把代表条目的 seq 提到本次发现，
    这样刚打开的文章仍在最上面，但只出现一次。历史清理时保持最早 seq。

    返回 {"stored": 新条目是否落盘, "changed": 是否有任何改动}。
    """
    key = item["key"]
    if key in items:
        changed = merge_item(items[key], item)
        if touch:
            items[key]["last_seen"] = now_iso()
            if int(item.get("seq", 0) or 0) > int(items[key].get("seq", 0) or 0):
                items[key]["seq"] = item["seq"]
            changed = True
        return {"stored": False, "changed": changed}

    art = article_key(item)
    other_key = by_article.get(art) if art else None
    other = items.get(other_key) if other_key else None
    if other is not None:
        # 长链比短链更适合当代表：新长链留下，旧短链并进来后删掉
        if item.get("kind") == "long" and other.get("kind") == "short":
            new_seq = int(item.get("seq", 0) or 0)
            merge_item(item, other)
            del items[other_key]
            items[key] = item
            by_article[art] = key
            if touch:
                item["last_seen"] = now_iso()
                if new_seq:
                    item["seq"] = new_seq
            return {"stored": True, "changed": True}
        changed = merge_item(other, item)
        if touch:
            other["last_seen"] = now_iso()
            if int(item.get("seq", 0) or 0) > int(other.get("seq", 0) or 0):
                other["seq"] = item["seq"]
            changed = True
        return {"stored": False, "changed": changed}

    items[key] = item
    if art:
        by_article[art] = key
    return {"stored": True, "changed": True}


def merge_article_duplicates(items, quiet=False):
    """按 biz:mid:idx 合并已经存在的长短链重复。"""
    groups = {}
    for it in list(items.values()):
        art = article_key(it)
        if art:
            groups.setdefault(art, []).append(it)

    merged = 0
    for art, group in groups.items():
        if len(group) < 2:
            continue
        longs = [it for it in group if it.get("kind") == "long"]
        if longs:
            primary = max(longs, key=_url_score)
        else:
            primary = min(group, key=lambda it: int(it.get("seq", 0) or 0))
        for it in group:
            if it is primary:
                continue
            merge_item(primary, it)
            items.pop(it.get("key"), None)
            merged += 1
    if merged:
        log("按文章标识合并 %d 条重复" % merged, quiet)
    return merged


def merge_title_duplicates(items, quiet=False):
    """解析失败时的兜底：短链与唯一同名长链合并。

    只在标题完全相同、且同名的长链只有一条时合并；时间差超过 7 天不动，
    避免把「新闻早报」这类同名不同期的文章误并。
    """
    long_titles = {}
    for it in items.values():
        if it.get("kind") != "long":
            continue
        title = _norm_title(it.get("title"))
        if title:
            long_titles.setdefault(title, []).append(it)

    merged = 0
    for it in list(items.values()):
        if it.get("kind") != "short":
            continue
        title = _norm_title(it.get("title"))
        candidates = long_titles.get(title) if title else None
        if not candidates or len(candidates) != 1:
            continue
        target = candidates[0]
        sfs = it.get("first_seen") or ""
        tfs = target.get("first_seen") or ""
        if sfs and tfs:
            try:
                gap = abs(
                    (datetime.strptime(sfs, "%Y-%m-%dT%H:%M:%S")
                     - datetime.strptime(tfs, "%Y-%m-%dT%H:%M:%S")).total_seconds()
                )
            except ValueError:
                gap = 0
            if gap > 7 * 86400:
                continue
        merge_item(target, it)
        items.pop(it.get("key"), None)
        merged += 1
    if merged:
        log("按标题合并 %d 条长短链" % merged, quiet)
    return merged


def duplicate_report(items):
    """返回 (硬重复, 软重复)。硬重复是同一 biz:mid:idx 还有多条；软重复是同名长短链。"""
    groups = {}
    for it in items.values():
        art = article_key(it)
        if art:
            groups.setdefault(art, []).append(it.get("key", ""))
    hard = ["article %s -> %s" % (art, ", ".join(keys))
            for art, keys in groups.items() if len(keys) > 1]

    long_titles = {}
    for it in items.values():
        if it.get("kind") == "long":
            title = _norm_title(it.get("title"))
            if title:
                long_titles.setdefault(title, []).append(it)
    soft = []
    for it in items.values():
        if it.get("kind") != "short" or not it.get("title"):
            continue
        title = _norm_title(it.get("title"))
        if title in long_titles:
            soft.append("title %r short=%s long=%s"
                        % (title[:50], it.get("key"), long_titles[title][0].get("key")))
    return hard, soft


def _resolve_due(item, cooldown=RESOLVE_COOLDOWN, max_attempts=RESOLVE_MAX_ATTEMPTS):
    if not item.get("resolve_error"):
        return True
    if int(item.get("resolve_attempts", 0) or 0) >= max_attempts:
        return False
    try:
        failed_at = datetime.strptime(item["resolve_error"], "%Y-%m-%dT%H:%M:%S").timestamp()
    except (KeyError, TypeError, ValueError):
        return True
    return time.time() - failed_at > cooldown


def resolve_pending_shorts(items, limit=None, quiet=False):
    """把还没解析出文章标识的短链逐条解析。返回成功条数。"""
    targets = [
        it for it in items.values()
        if it.get("kind") == "short" and not it.get("article") and _resolve_due(it)
    ]
    targets.sort(key=lambda it: int(it.get("seq", 0) or 0), reverse=True)
    if limit is not None:
        targets = targets[:limit]

    ok = 0
    for i, item in enumerate(targets, 1):
        art = resolve_short(item["url"])
        if art:
            item["article"] = art
            item.pop("resolve_error", None)
            item.pop("resolve_attempts", None)
            ok += 1
        else:
            item["resolve_error"] = now_iso()
            item["resolve_attempts"] = int(item.get("resolve_attempts", 0) or 0) + 1
        if i % 20 == 0:
            log("短链解析 %d/%d" % (i, len(targets)), quiet)
        time.sleep(0.3)
    return ok


def dedupe_items(items, resolve_limit=0, quiet=False):
    """合并已有重复；resolve_limit>0 时顺带解析 N 条未解析短链。返回合并条数。"""
    prepare_items(items)
    if resolve_limit:
        resolve_pending_shorts(items, resolve_limit, quiet)
    merged = merge_article_duplicates(items, quiet)
    merged += merge_title_duplicates(items, quiet)
    return merged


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


def _url_opener():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=_ssl_context()),
    )


def _request(url):
    return urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        },
    )


def resolve_short(url, timeout=20, read_limit=SHORT_PAGE_LIMIT):
    """把 /s/<token> 解析成 biz:mid:idx；失败返回 None。"""
    try:
        with _url_opener().open(_request(url), timeout=timeout) as resp:
            buf = b""
            while len(buf) < read_limit:
                chunk = resp.read(16384)
                if not chunk:
                    break
                buf += chunk
                parsed = parse_short_page(buf)
                if parsed:
                    return "%s:%s:%s" % parsed
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return None
    return None


def fetch_title(url, timeout=20, read_limit=512 * 1024):
    try:
        with _url_opener().open(_request(url), timeout=timeout) as resp:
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
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return None
    return None


def _title_retry_due(item, cooldown=30 * 60, max_attempts=3):
    """失败的标题什么时候再试：没有失败过就直接取；失败过则冷却 30 分钟、最多 3 次。

    关闭太快、网络抖一下造成的标题失败，以前会永久卡在 title_error；现在会自愈。
    """
    if not item.get("title_error"):
        return True
    if int(item.get("title_attempts", 0) or 0) >= max_attempts:
        return False
    try:
        failed_at = datetime.strptime(item["title_error"], "%Y-%m-%dT%H:%M:%S").timestamp()
    except (KeyError, TypeError, ValueError):
        return True
    return time.time() - failed_at > cooldown


def enrich_titles(items, limit, quiet=False, retry=False):
    targets = [it for it in items if not it.get("title") and (retry or _title_retry_due(it))]
    targets.sort(key=lambda it: it.get("seq", 0), reverse=True)
    ok = 0
    for i, item in enumerate(targets[:limit], 1):
        title = fetch_title(item["url"])
        if title:
            item["title"] = title
            item.pop("title_error", None)
            item.pop("title_attempts", None)
            ok += 1
        else:
            item["title_error"] = now_iso()
            item["title_attempts"] = int(item.get("title_attempts", 0) or 0) + 1
        if i % 10 == 0:
            log("标题 %d/%d" % (i, min(limit, len(targets))), quiet)
        time.sleep(1.2)
    return ok


def retitle_items(keys=None, limit=20, progress=None):
    """给页面上没有标题的条目重新抓标题（页面「补标题」按钮调用）。

    只改 title / title_error 字段：url、seq、links.txt / latest.txt 的内容与顺序
    一律不动，所以补标题进行中也随时可以复制全部链接。
    网络抓取放在锁外，避免把每 10 秒一次的 launchd 采集堵住。
    返回 (成功数, 尝试数)。
    """
    limit = max(1, min(100, int(limit or 20)))
    with collect_lock():
        data = load_json(LINKS_PATH, {"version": 1, "items": []})
        items = {it["key"]: it for it in data.get("items", []) if it.get("key")}
        if keys:
            targets = [items[k] for k in keys if k in items and not items[k].get("title")]
        else:
            targets = [it for it in items.values() if not it.get("title")]
        targets.sort(key=lambda it: it.get("seq", 0), reverse=True)
        targets = [(it["key"], it["url"]) for it in targets[:limit]]
    total = len(targets)
    if not total:
        return 0, 0
    if progress:
        try:
            progress(0, total, 0)
        except Exception:
            pass

    results = []
    ok = 0
    for i, (key, url) in enumerate(targets, 1):
        title = fetch_title(url)
        if title:
            ok += 1
        results.append((key, title))
        if progress:
            try:
                progress(i, total, ok)
            except Exception:
                pass
        if i < total:
            time.sleep(1.2)

    # 重新读一次再写回：抓标题期间后台采集可能新增了文章，不能拿旧快照覆盖
    with collect_lock():
        data = load_json(LINKS_PATH, {"version": 1, "items": []})
        items = {it["key"]: it for it in data.get("items", []) if it.get("key")}
        for key, title in results:
            item = items.get(key)
            if item is None:
                continue
            if title:
                item["title"] = title
                item.pop("title_error", None)
                item.pop("title_attempts", None)
            else:
                item["title_error"] = now_iso()
                item["title_attempts"] = int(item.get("title_attempts", 0) or 0) + 1
        ordered = sorted(items.values(), key=lambda it: it.get("seq", 0))
        save_json(LINKS_PATH, {"version": 1, "generated_at": now_iso(), "items": ordered})
        build_index(ordered, load_json(STATE_PATH, {}))
    return ok, total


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
    opened_today = sum(
        1 for it in ordered
        if (it.get("first_seen") or "")[:10] == today or (it.get("last_seen") or "")[:10] == today
    )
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
    page = page.replace("__OPENED_TODAY__", str(opened_today))
    page = page.replace("__GENERATED__", now_iso())
    page = page.replace("__DATA__", data)
    save_text(INDEX_PATH, page)
    save_text(TXT_PATH, "".join(it["url"] + "\n" for it in fresh))
    save_text(LATEST_PATH, "".join(it["url"] + "\n" for it in fresh[:60]))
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
table{width:100%;border-collapse:collapse;table-layout:fixed}
th,td{text-align:left;vertical-align:top;padding:9px 8px;border-bottom:1px solid var(--line)}
th{font-size:12px;color:var(--muted);font-weight:600;background:var(--bg)}
th.c,td.c{width:34px}
th:nth-child(3),td:nth-child(3){width:120px}
th:nth-child(4),td:nth-child(4){width:90px}
th:nth-child(5),td:nth-child(5){width:88px}
td.t{overflow:hidden}
.title{font-weight:550;color:var(--fg);text-decoration:none;display:block;
  overflow-wrap:anywhere}
.title:hover{color:var(--accent)}
.untitled{color:var(--muted);font-weight:400}
/* 一条链接永远占一行：超长就省略号，悬停看全，复制按钮给的仍是完整 URL */
.url{font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--muted);
  margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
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
    <div class="meta">共 <b id="count">__COUNT__</b> 篇 · 有标题 __WITH_TITLE__ · 可能失效 __STALE__ · 今日新发现 __NEW_TODAY__ · 今日打开 __OPENED_TODAY__ · 生成于 __GENERATED__</div>
    <button id="live" class="live" hidden></button>
    <div class="bar">
      <input id="q" type="search" placeholder="搜标题、链接或 __biz…">
      <label class="chk"><input id="onlyTitle" type="checkbox"> 只看有标题</label>
      <label class="chk"><input id="onlyNew" type="checkbox"> 只看今日</label>
      <label class="chk"><input id="showStale" type="checkbox"> 含可能失效</label>
      <span id="selInfo" class="selinfo"></span>
    </div>
    <div class="bar">
      <button id="recent" class="primary" title="选中上次复制之后的新文章（不会直接复制）">近期复制</button>
      <button id="selPage">全选本页</button>
      <button id="selAll">全选筛选结果</button>
      <button id="clear">清空</button>
      <button id="copySel" class="primary" disabled>复制选中 (0)</button>
      <button id="retitle" title="给本页最新的 20 篇未取标题文章重新抓标题；只改标题，不影响复制链接">补标题</button>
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
const retitleBtn = $("retitle");
let retitleBusy = false;      // 后台正在补标题
let retitleNotice = "";       // 补完提示，刷新后清除

let page = Number(sessionStorage.getItem("wx.page") || 1) || 1;
let anchorKey = sessionStorage.getItem("wx.anchor") || null;
let selected = new Set();
try { selected = new Set(JSON.parse(sessionStorage.getItem("wx.sel") || "[]")); } catch (e) {}
let lastCopiedSeq = Number(localStorage.getItem("wx.lastCopiedSeq") || 0) || 0;
let lastAct = Date.now();

function esc(s){return String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
function shortBiz(b){return b ? b.slice(0,14) : "";}
function fmtDate(s){return s ? s.slice(0,16).replace("T"," ") : "";}
function todayStr(){const d=new Date();return d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0")+"-"+String(d.getDate()).padStart(2,"0");}

function filtered(){
  const q = qEl.value.trim().toLowerCase();
  const only = onlyTitleEl.checked;
  const onlyNew = onlyNewEl.checked;
  const showStale = showStaleEl.checked;
  const today = todayStr();
  return DATA.filter(it => {
    if (only && !it.title) return false;
    if (onlyNew && (it.first_seen||"").slice(0,10) !== today && (it.last_seen||"").slice(0,10) !== today) return false;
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
function untitledOnPage(){
  const list = filtered();
  const start = (page - 1) * PAGE_SIZE;
  return list.slice(start, start + PAGE_SIZE).filter(it => !it.title && !it.stale).map(it => it.key);
}
function syncRetitle(){
  const n = Math.min(untitledOnPage().length, 20);
  retitleBtn.disabled = retitleBusy || retitleNotice !== "" || n === 0;
  retitleBtn.textContent = retitleBusy ? "补标题中…" : (n ? "补标题 (" + n + ")" : "补标题");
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
        <div class="url" title="${url}">${url}</div></td>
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
  syncRetitle();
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
retitleBtn.addEventListener("click", async () => {
  const keys = untitledOnPage().slice(0, 20);
  if (!keys.length){ toast("本页都有标题了"); return; }
  retitleBusy = true;
  syncRetitle();
  try {
    const r = await fetch("/api/retitle", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({keys: keys, limit: 20})
    });
    const j = await r.json();
    if (!j.started && !j.running){
      toast(j.error || "补标题没有启动");
      retitleBusy = false;
      syncRetitle();
      return;
    }
    toast("后台补标题 " + keys.length + " 条，随时可以复制链接");
  } catch (e) {
    toast("补标题请求失败");
    retitleBusy = false;
    syncRetitle();
  }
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
    const rt = j.retitle || {};
    if (rt.running){
      retitleBusy = true;
      retitleBtn.disabled = true;
      retitleBtn.textContent = "补标题中 " + (rt.done || 0) + "/" + (rt.total || 0);
    } else if (retitleBusy){
      retitleBusy = false;
      syncRetitle();
      if (rt.ok > 0){
        retitleNotice = "已补 " + rt.ok + " 个标题 · 点击刷新";
        toast("已补 " + rt.ok + " 个标题");
      } else if (rt.error){
        toast("补标题失败：" + rt.error);
      } else {
        toast("没有补到新标题");
      }
    }
    const notice = diff > 0
      ? "有 " + diff + " 篇新文章 · 点击刷新"
      : retitleNotice;
    el.textContent = notice;
    el.hidden = !notice;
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


def run(args):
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
    prepare_items(items)
    by_article = article_map(items)

    # 首次回填的那批没有真实发现时间，统一标成历史；只做一次
    if not state.get("backfill_marked"):
        for it in items.values():
            it["first_seen"] = ""
            it["backfill"] = True
        state["backfill_marked"] = True

    added_total = 0
    merged_total = 0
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
                        art = key if kind == "long" else ""
                        item = {
                            "key": full_key,
                            "kind": kind,
                            "url": clean,
                            "title": "",
                            "biz": key.split(":")[0] if kind == "long" else "",
                            "article": art,
                            "stale": kind == "long" and "chksm=" not in clean,
                            "first_seen": "" if is_backfill else now_iso(),
                            "backfill": is_backfill,
                            "seq": next_seq,
                        }
                        result = upsert_item(items, by_article, item)
                        next_seq += 1  # 即使被合并，这个序号也算用掉了，避免和后续条目撞号
                        if result["stored"]:
                            added += 1
                        elif result["changed"]:
                            merged_total += 1
                    state["fav_rowid"] = max_id
                    state["next_seq"] = next_seq
                    if added:
                        log("Favicons 新增 %d 篇" % added, args.quiet)
                    added_total += added

            # 当前标签页：很多时候文章还没写 favicon，Sessions 已经先有了。
            # session_keys 记住上一轮见过的标签页：只有“这轮新出现”的标签才处理，
            # 否则同一批打开着的旧文章会每 10 秒被重新解析、重新顶到最上面。
            next_seq = int(state.get("next_seq", 1) or 1)
            previous_sessions = set(state.get("session_keys") or [])
            first_session_scan = "session_keys" not in state
            current_sessions = set()
            added = 0
            for url in session_urls(profile):
                found = canonical(url)
                if not found:
                    continue
                kind, key, clean = found
                full_key = "%s:%s" % (kind, key)
                # 多个 Tabs_* 文件会重复列出同一个标签页；本轮只看一次。
                if full_key in current_sessions:
                    continue
                current_sessions.add(full_key)
                if full_key in previous_sessions:
                    continue
                if full_key in items:
                    # 这轮新出现的标签页：记「今天打开过」；非首次扫描时提到最上面。
                    # 第一次启用跨轮去重时只记 last_seen，不改 seq，避免一次性乱序。
                    target = items[full_key]
                    target["last_seen"] = now_iso()
                    merged_total += 1
                    if not first_session_scan:
                        target["seq"] = next_seq
                        next_seq += 1
                    continue
                # 短链先解析真身：同一篇文章如果已经在 Favicons 里以长链存在，
                # 这次就只合并，不再新增一条重复。
                art = key if kind == "long" else (resolve_short(clean) or "")
                target = items.get(by_article.get(art)) if art else None
                if first_session_scan and target is not None:
                    target["last_seen"] = now_iso()
                    merged_total += 1
                    continue
                item = {
                    "key": full_key,
                    "kind": kind,
                    "url": clean,
                    "title": "",
                    "biz": key.split(":")[0] if kind == "long" else "",
                    "article": art,
                    "stale": kind == "long" and "chksm=" not in clean,
                    "first_seen": now_iso(),
                    "last_seen": now_iso(),
                    "backfill": False,
                    "seq": next_seq,
                }
                result = upsert_item(items, by_article, item, touch=True)
                next_seq += 1  # 即使被合并，这个序号也算用掉了
                if result["stored"]:
                    added += 1
                elif result["changed"]:
                    merged_total += 1
            state["session_keys"] = sorted(current_sessions)
            state["next_seq"] = next_seq
            state["last_run"] = now_iso()
            if added:
                log("Sessions 新增 %d 篇" % added, args.quiet)
            added_total += added

    # 兜底去重：新短链解析失败、或历史数据里已经存在的长短链，在这里合并。
    # 每次最多现场解析 3 条短链，避免把后台采集拖长。
    dedupe_merged = 0
    if not args.rebuild and not args.no_auto_dedupe:
        dedupe_merged = dedupe_items(items, resolve_limit=3, quiet=args.quiet)
        merged_total += dedupe_merged

    ordered = sorted(items.values(), key=lambda it: it.get("seq", 0))
    titled = 0
    if not args.rebuild and not args.no_auto_titles:
        pending = [
            it for it in ordered
            if it.get("first_seen") and not it.get("title") and _title_retry_due(it)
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
    changed = bool(added_total) or bool(merged_total) or status_flip or bool(titled)
    need_build = changed or not args.quiet or not os.path.exists(LINKS_PATH)
    if sig is not None:
        state["io_sig"] = sig
    save_json(STATE_PATH, state)
    if need_build:
        save_json(LINKS_PATH, {"version": 1, "generated_at": now_iso(), "items": ordered})
        build_index(ordered, state)
        log("写入 %d 篇（新增 %d，合并 %d）→ index.html / links.txt / latest.txt"
            % (len(ordered), added_total, merged_total), args.quiet)


def reindex_command(args):
    """按真实发现时间重排 seq，修掉「合并/重开把旧文章顶到新文章上面」造成的乱序。

    只改 seq 和复制游标，不动 URL / 标题 / 去重结果。
    """
    with collect_lock():
        data = load_json(LINKS_PATH, {"version": 1, "items": []})
        items = {it["key"]: it for it in data.get("items", []) if it.get("key")}
        prepare_items(items)
        dedupe_items(items, resolve_limit=0, quiet=args.quiet)

        ordered = sorted(
            items.values(),
            key=lambda it: (it.get("first_seen") or "", int(it.get("seq", 0) or 0)),
        )
        for n, it in enumerate(ordered, 1):
            it["seq"] = n

        state = load_json(STATE_PATH, {})
        state["next_seq"] = len(ordered) + 1

        marker = load_json(COPIED_PATH, {"last_seq": 0})
        at = marker.get("at") or ""
        if at:
            upto = [it for it in ordered if not it.get("first_seen") or it["first_seen"] <= at]
        else:
            upto = [it for it in ordered if not it.get("first_seen")]
        new_marker = max((it["seq"] for it in upto), default=0)
        save_json(COPIED_PATH, {"last_seq": new_marker, "at": marker.get("at", "")})

        save_json(STATE_PATH, state)
        save_json(LINKS_PATH, {"version": 1, "generated_at": now_iso(), "items": ordered})
        build_index(ordered, state)
        log("按发现时间重排：%d 篇，next_seq=%d，复制游标=%d"
            % (len(ordered), state["next_seq"], new_marker), args.quiet)


def dedupe_command(args):
    """独立去重：先在锁外解析短链（网络慢），再在锁内合并、重建页面。

    这样 launchd 每 10 秒的采集只会短暂等写锁，不会陪着等一百多个网页。
    """
    started = time.time()
    data = load_json(LINKS_PATH, {"version": 1, "items": []})
    items = {it["key"]: it for it in data.get("items", []) if it.get("key")}
    prepare_items(items)

    pending = [
        it for it in items.values()
        if it.get("kind") == "short" and not it.get("article")
    ]
    log("短链待解析 %d 条" % len(pending), args.quiet)
    resolved = resolve_pending_shorts(items, args.dedupe_limit or None, args.quiet)
    resolutions = {
        it["key"]: it["article"]
        for it in items.values()
        if it.get("kind") == "short" and it.get("article")
    }

    with collect_lock():
        data = load_json(LINKS_PATH, {"version": 1, "items": []})
        current = {it["key"]: it for it in data.get("items", []) if it.get("key")}
        prepare_items(current)
        for key, art in resolutions.items():
            it = current.get(key)
            if it is not None and not it.get("article"):
                it["article"] = art

        merged = dedupe_items(current, resolve_limit=0, quiet=args.quiet)
        hard, soft = duplicate_report(current)
        ordered = sorted(current.values(), key=lambda it: it.get("seq", 0))
        save_json(LINKS_PATH, {"version": 1, "generated_at": now_iso(), "items": ordered})
        build_index(ordered, load_json(STATE_PATH, {}))

        elapsed = time.time() - started
        log("短链解析 %d/%d，合并 %d 条，现有 %d 篇；用时 %.0fs"
            % (resolved, len(pending), merged, len(ordered), elapsed), args.quiet)
        for line in soft[:10]:
            log("同名长短链仍未合并（可能不是同一期）: " + line, args.quiet)
        if hard:
            for line in hard[:20]:
                log("仍有硬重复: " + line, args.quiet)
            log("去重未完成：还有 %d 组同一篇文章的多条记录" % len(hard), args.quiet)
            raise SystemExit(1)


def main():
    ap = argparse.ArgumentParser(description="收集微信内置浏览器打开过的公众号文章链接")
    ap.add_argument("--backfill", action="store_true", help="从头重扫 Favicons（默认也会，只是有水位时只取新增）")
    ap.add_argument("--titles", type=int, default=0, help="为最新的 N 篇抓标题（默认 0）")
    ap.add_argument("--no-auto-titles", action="store_true", help="不给新发现的条目自动补标题")
    ap.add_argument("--retry-titles", action="store_true", help="重试之前失败的标题")
    ap.add_argument("--rebuild", action="store_true", help="不读库，只按 links.json 重新生成页面")
    ap.add_argument("--dedupe", action="store_true", help="解析短链并按文章标识合并重复，然后重建页面")
    ap.add_argument("--dedupe-limit", type=int, default=0, help="--dedupe 本次最多解析多少条短链（0=全部）")
    ap.add_argument("--reindex", action="store_true", help="按真实发现时间重排顺序并修复复制游标")
    ap.add_argument("--no-auto-dedupe", action="store_true", help="日常采集不自动解析短链/合并重复")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--background", action="store_true", help="launchd 调用：记录后台采集状态")
    ap.add_argument("--profile", help="手动指定 profile 目录")
    args = ap.parse_args()

    if args.dedupe:
        dedupe_command(args)
        return
    if args.reindex:
        reindex_command(args)
        return
    with collect_lock():
        run(args)


if __name__ == "__main__":
    main()
