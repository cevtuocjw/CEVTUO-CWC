# Cevtuo-CWC

把 **Mac 微信内置浏览器打开过的公众号文章** 收集成一份可批量复制的链接清单。

![Cevtuo-CWC](docs/cwc-list.jpg)

演示视频：[docs/cwc-select.mp4](docs/cwc-select.mp4)（9 秒，范围选择 → 复制选中）

- 项目站：<https://apps.cevtuogrnd.com/cwc/>（独立页面，不含 CEVTUOGRND 版式）
- 适用：macOS + 微信 4.x（Chromium 内核）
- 数据只留在本机；页面只绑 `127.0.0.1`

## 设计参考

`/cwc/` 的结构参考 awwwards 2026-11-04 Site of the Day **Grail**（Denormalized）：
固定产品图 + 章节滚动 + 高对比衬线。只借结构，不使用其素材、文案或字体。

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

## 在微信里怎么用

1. **打开文章**：微信 Mac 4.x 里点开任意公众号文章。它会在内置浏览器打开——设置里的
   「使用系统默认浏览器打开第三方网页」不覆盖公众号，这是微信的设计，不是设置没生效。
2. **不用关闭**：打开后等 10 秒左右，CWC 从 `Sessions` / `Favicons` 记录；页面顶部会亮出
   「有 N 篇新文章」。不需要关闭文章再等。
3. **批量**：连续打开几篇，等提示后点刷新。点第一行，Command 点后面一行，中间全部选中；
   「复制选中」只输出链接，一行一个。
4. **近期复制**：Tuna / app 的「近期复制」只取上次复制之后的新文章。第一次没有游标时，
   先取「今日新发现」的一批；复制一次后游标推进，之后每天只拿增量。

**没出现？** 确认微信是 4.x；页面顶部后台状态是否绿色；给 Python 完全磁盘访问；
还不行就跑一次 `python3 collect.py --quiet`，看 `logs/collect.log`。

## 功能

- 微信公众号文章 → 链接清单（历史 + 当前标签页）
- **同一篇只留一条**：短链 `/s/<token>` 会解析出 `biz / mid / idx`，与长链合并；
  解析失败时再按唯一同标题兜底
- **重开不重复**：再次打开已有文章只更新「今日打开」，不新增条目；Sessions 只处理
  本轮新出现的标签页，不会每 10 秒把同一批旧文章重新顶到上面
- 每页 100 条；点一行，按住 **Command** 点另一行，中间全部选中
- **复制选中**只输出链接，一行一个，不带标题
- 长链接在页面上只占一行（超长用省略号，悬停看全）；复制的始终是完整 URL，一行一个
- **补标题**：把本页最新的 20 篇未取标题文章当场重抓一遍；失败的标题 30 分钟后自动重试（最多 3 次）
- **近期复制**：从「上次复制过的最新一篇」之后，一直选到最新
- 浏览器与 Tuna 共用 `state/copied.json` 游标
- URL 只保留 `__biz / mid / idx / sn / chksm`，剥掉 `key / pass_ticket / exportkey` 等登录凭证
- 本地 API：`/api/status`、`/api/recent`、`/api/marker`、`/api/retitle`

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
python3 collect.py --dedupe                 # 解析短链，合并同一篇的长短链
python3 collect.py --reindex                # 按真实发现时间重排顺序（修乱序）
python3 collect.py --rebuild                # 只重生成页面
```

产物：

| 文件 | 用途 |
|---|---|
| `public/index.html` | 页面（搜索、范围选择、复制、分页） |
| `public/links.txt` | 全量链接，一行一个，可直接粘进 RWP |
| `public/latest.txt` | 最新 60 条 |
| `public/links.json` | 脱敏后的全量数据 |

## 开发与测试

```bash
python3 -m unittest discover -s tests -v
```

去重规则（同一 `biz:mid:idx` 只留一条、短链优先于无 `chksm` 长链、同名兜底）
都在 `tests/test_collect.py`。CI 在 macOS + Python 3.13 上跑同一组测试。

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

实测环境：M5 / 16GB / macOS 27。

| 场景 | 实测 | 说明 |
|---|---|---|
| 空闲 run（每 10 秒） | 0.05–0.09 秒 CPU · 28 MB | 只 stat 签名；不解析 1.3 MB 的 `links.json`（之前 57 MB） |
| `Favicons` 变化 | 0.3–0.4 秒 · 58 MB | APFS `cp -c` 克隆 0.02 秒；GLOB 索引查询 0.01 秒（之前 `LIKE` 0.15 秒） |
| 本地服务 | 15 MB · 1 ms/次 | `/api/status` 每 5 秒一次 |
| 页面重建 | 仅变化时 | 不在每 10 秒重写 1.3 MB |

### 四个优化点

1. **空闲签名跳过**：每 10 秒只 stat `Favicons` 与 `Sessions` 的 `(mtime_ns, size)`；
   签名没变就直接退出，不加载 `links.json`。空闲内存从 57 MB 降到 28 MB。
2. **APFS 写时复制**：`Favicons` 变化时用 `cp -c` 克隆 24 MB 的库（0.02 秒），
   SQLite 直接读克隆；不产生真实的数据拷贝。
3. **GLOB 走覆盖索引**：查询从 `LIKE '%mp.weixin.qq.com%'`（全表 0.15 秒）改成
   `GLOB 'https://mp.weixin.qq.com*'`（0.01 秒）。少掉的 4 条是 `weixin://` 伪链接，
   `canonical` 本来就会拒绝。
4. **按需重建页面**：只有新增文章、标题或后台状态变化时才写 `public/`；空闲不会每 10 秒
   重写 1.3 MB。

### 为什么不能直接读微信的活库

微信运行时对 `Favicons` 持有独占锁；20 次 `mode=ro` 只读尝试全部返回
`database is locked`。所以必须读副本；但副本只在文件变化时克隆，60 秒空闲采样变化 0 次。

### 还能怎么省

把 launchd 的 `StartInterval` 从 10 调到 15/30 秒，或只保留 `WatchPaths`。
当前空闲约 0.5–0.9% 单核，已经低于 1%，通常不需要改。

## 已知限制

- 只能看到微信 **favicon 记录里仍然存在** 的文章；微信会清理旧记录
- 回填条目只标「历史」，顺序按 favicons 写入先后，不是真实阅读时间
- 长链缺 `chksm` 会失效，这类条目标「可能失效」，默认不写进 `links.txt`
- 短链 `/s/<token>` 会读取页面里的 `biz / mid / idx` 与长链合并；只有文章已删除、
  页面取不到标识时，才会退化为「唯一同标题」合并。已删除的短链会保留为一条，
  不会凭空消失
- 标题按需抓取；已删除/被屏蔽的文章会失败并记录 `title_error`，30 分钟后自动重试，
  最多 3 次；也可以点页面上的「补标题」手动重抓（只改标题，不动 URL / 顺序 / `links.txt`）

## License

MIT © 2026 cevtuo
