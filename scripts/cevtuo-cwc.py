#!/usr/bin/python3
# -*- coding: utf-8 -*-
# @tuna.name Cevtuo-CWC
# @tuna.subtitle 打开微信公众号文章链接页（本地 8132）
# @tuna.icon symbol:link.circle
# @tuna.mode inline
# @tuna.input none
# @tuna.output text
#
# Tuna 用法：Fuzzy Mode 输入 Cevtuo-CWC → 回车
# 命令行：  ~/Library/Scripts/cevtuo-cwc.py

import os
import subprocess
import time
import urllib.request

URL = "http://127.0.0.1:8132/"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LOG = os.path.join(os.path.expanduser(os.environ.get("CEVTUO_CWC_ROOT", "~/Cevtuo-CWC")), "logs/tuna.log")


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def alive():
    try:
        with OPENER.open(URL, timeout=1.5) as resp:
            resp.read(1)
        return True
    except Exception:
        return False


def main():
    log("open: start")
    if not alive():
        subprocess.run(
            ["launchctl", "kickstart", "-k",
             "gui/%d/com.cjw.wechat-links.serve" % os.getuid()],
            check=False,
        )
        for _ in range(10):
            if alive():
                break
            time.sleep(0.3)
    subprocess.run(["open", URL], check=False)
    log("open: done")
    print("已打开 Cevtuo-CWC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
