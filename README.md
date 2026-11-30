# Cevtuo-CWC

把 **Mac 微信内置浏览器打开过的公众号文章** 收集成一份可批量复制的链接清单。

![Cevtuo-CWC](docs/cwc-list.jpg)

演示视频：[docs/cwc-select.mp4](docs/cwc-select.mp4)（9 秒，范围选择 → 复制选中）

- 项目页：<https://apps.cevtuogrnd.com/cwc/>
- 适用：macOS + 微信 4.x（Chromium 内核）
- 数据只留在本机；页面只绑 `127.0.0.1`

## 为什么不用 History

微信 4.2 的 `multitab_<uid>/History` 是 SQLCipher 加密的（文件头是随机字节），
没有密钥读不了。可用的两条**明文**来源：

| 来源 | 内容 | 特点 |
|---|---|---|
| `Favicons` SQLite | `icon_mapping.page_url` | 微信渲染过的每个页面，按 rowid 写入 ⇒ 顺序 ≈ 打开顺序 |
| `Sessions/Tabs_*` | 当前（及最近）标签页 URL | 打开文章时先更新，早于 favicon |

## 触发时机

不是「关闭文章才触发」。`collect.py` 每 **10 秒**扫一次，并由 launchd 的
`WatchPaths` 监听 `Favicons` 与 `Sessions`。打开文章时 `Sessions` 先写入，
所以新链接通常几秒内出现；`Favicons` 落盘更晚，是兜底。

## 功能

- 微信公众号文章 → 链接清单（历史 + 当前标签页）
- 每页 100 条；点一行，按住 **Command** 点另一行，中间全部选中
- **复制选中**只输出链接，一行一个，不带标题
- **近期复制**：从「上次复制过的最新一篇」之后，一直选到最新
- 浏览器与 Tuna 共用 `state/copied.json` 游标
- URL 只保留 `__biz / mid / idx / sn / chksm`，剥掉 `key / pass_ticket / exportkey` 等登录凭证
- 本地 API：`/api/status`、`/api/recent`、`/api/marker`

## 安装（macOS）

### 1. 放代码

```bash
git clone https://github.com/cevtuocjw/CEVTUO-CWC.git ~/Cevtuo-CWC
cd ~/Cevtuo-CWC
```

需要 Python 3.9+（系统 `/usr/bin/python3` 即可；本仓库用 3.13 开发）。

### 2. 完全磁盘访问

launchd 里的进程不在 Terminal/Cherry 的 TCC 授权范围内，读微信容器会
`Operation not permitted`。给解释器加一次「完全磁盘访问」：

系统设置 → 隐私与安全性 → 完全磁盘访问 → `+` →
`/Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13`
（换成本机实际解释器路径）。

### 3. launchd

先找到微信在用的 profile（选 `Favicons` 最大的那个）：

```bash
ls -l ~/Library/Containers/com.tencent.xinWeChat/Data/Documents/app_data/radium/web/profiles
```

```bash
PY=$(command -v python3)
ROOT=$HOME/Cevtuo-CWC
PROFILE=~/Library/Containers/com.tencent.xinWeChat/Data/Documents/app_data/radium/web/profiles/multitab_<uid>

sed -e "s|__PYTHON__|$PY|g" -e "s|__ROOT__|$ROOT|g" \
    -e "s|__FAVICONS__|$PROFILE/Favicons|g" -e "s|__SESSIONS__|$PROFILE/Sessions|g" \
    launchd/com.cjw.wechat-links.collect.plist.template \
    > ~/Library/LaunchAgents/com.cjw.wechat-links.collect.plist
sed -e "s|__PYTHON__|$PY|g" -e "s|__ROOT__|$ROOT|g" \
    launchd/com.cjw.wechat-links.serve.plist.template \
    > ~/Library/LaunchAgents/com.cjw.wechat-links.serve.plist

launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.cjw.wechat-links.collect.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.cjw.wechat-links.serve.plist
```

打开 <http://127.0.0.1:8132/>。

### 4. Tuna（可选）

```bash
cp scripts/cevtuo-cwc.py scripts/cevtuo-cwc-recent.py ~/Library/Scripts/
chmod +x ~/Library/Scripts/cevtuo-cwc*.py
```

脚本默认读 `~/Cevtuo-CWC`；装在别处就设 `CEVTUO_CWC_ROOT`。
Tuna 的 `scriptsDirectories` 需要包含 `~/Library/Scripts`。

Tuna 里：

- `Cmd+K` → 输入 `Cevtuo-CWC` → 回车：打开页面
- `Cmd+K` → 输入 `Cevtuo-CWC 近期复制` → 回车：把「上次复制之后」的新链接写进剪贴板

也可以在 Finder / Launchpad / Dock 用两个 `.app`：

```bash
osacompile -o "/Applications/Cevtuo-CWC.app" -e 'open location "http://127.0.0.1:8132/"'
```

「近期复制」app 的 AppleScript：

```applescript
try
  set out to do shell script "/usr/bin/python3 /Users/you/Library/Scripts/cevtuo-cwc-recent.py 2>&1"
  display notification out with title "Cevtuo-CWC 近期复制"
on error errMsg
  display notification errMsg with title "Cevtuo-CWC 出错"
end try
```

图标用 `icon/CWC.icns`（替换 `Contents/Resources/applet.icns`）。

## 用法

```bash
python3 collect.py --backfill --titles 40   # 首次回填 + 标题
python3 collect.py --quiet                  # 增量（launchd 用）
python3 collect.py --titles 30              # 继续补历史标题
python3 collect.py --rebuild                # 只重生成页面
```

产物：

| 文件 | 用途 |
|---|---|
| `public/index.html` | 页面（搜索、范围选择、复制、分页） |
| `public/links.txt` | 全量链接，一行一个，可直接粘进 RWP |
| `public/latest.txt` | 最新 60 条 |
| `public/links.json` | 脱敏后的全量数据 |

## 本地 API

`server.py` 只绑 `127.0.0.1`：

| 接口 | 用途 |
|---|---|
| `GET /api/status` | 条数、失效数、游标、后台采集状态 |
| `GET /api/recent[?limit=N]` | 上次复制之后的链接（新的在前） |
| `GET/POST /api/marker` | 读写 `state/copied.json` |

## 隐私

- 只读微信容器的 `Favicons` / `Sessions`，不写微信数据库
- 原始 URL 里的 `key`、`pass_ticket`、`exportkey`、`uin` 全部剥掉
- 少 `chksm` 会被 302 到“未知错误”，所以 `chksm` 保留
- 页面与 API 不出本机

## 资源占用

- 空闲 run（每 10 秒）：约 0.05–0.09 秒 CPU，峰值约 28 MB；只 stat 签名，不解析 `links.json`。
- `Favicons` 变化时：约 0.3–0.4 秒；用 APFS `cp -c` 写时复制，不产生 25 MB 数据拷贝。
- 本地服务常驻：约 15 MB；`/api/status` 约 1 ms。
- 页面只在有新文章/状态变化时重建，不会每 10 秒重写 1.3 MB。

## 已知限制

- 只能看到微信 **favicon 记录里仍然存在** 的文章；微信会清理旧记录
- 回填条目只标「历史」，顺序按 favicons 写入先后，不是真实阅读时间
- 长链缺 `chksm` 会失效，这类条目标「可能失效」，默认不写进 `links.txt`
- 短链 `/s/<token>` 与长链 `?__biz=...` 可能是同一篇，脚本不去重
- 标题按需抓取；已删除/被屏蔽的文章会失败并记录 `title_error`

## License

MIT © 2026 cevtuo
