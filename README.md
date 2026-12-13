# weibo-x-pipeline

微博账号监控 → 抓正文/图片 → 提取网盘链接 → 转存到自己的夸克网盘 → 组装文案发到自己的 X。

单进程、纯 Python 标准库 + requests，没有浏览器依赖。抖音式长驻不需要，一个 `watch` 跑着就行。

## 目录

```
weibo-x-pipeline/
├── config.example.json   配置模板（脱敏，复制成 config.json 再填）
├── config.json           本地配置（账号、Cookie、模板、限速）—— 已在 .gitignore
├── run.py                命令行入口
├── requirements.txt
├── start_all.cmd         双击起 web + watch（pythonw + WMI，零窗口）
├── start_web.cmd / start_watch.cmd / stop_all.cmd
├── tools/
│   ├── start_bg.ps1      后台启动（WMI Win32_Process.Create，脱离终端 Job）
│   ├── stop_bg.ps1       按命令行匹配停掉 web / watch
│   ├── x_autopost.user.js  Tampermonkey 脚本：x.com 页面内发帖（browser 模式）
│   ├── pk_extract.py     从网盘管家 EXE 抽出适配模块到 vendor/pankeeper/
│   ├── pk_bridge.py      Python 3.12 常驻 JSON Lines 桥接进程
│   ├── gdl.py            gallery-dl 封装（开源抓图，gif/livephoto + archive 去重）
│   └── probe_links.py    链接提取诊断
├── vendor/pankeeper/     网盘管家字节码（第三方商业软件，自动重抽，已 gitignore）
├── webui/
│   ├── app.py            本地管理页后端（Flask）
│   └── static/index.html 单页前端，无 CDN 依赖
└── src/
    ├── cfg.py            配置加载 + 环境变量覆盖
    ├── store.py          SQLite 状态（去重、转存结果、发帖回执）
    ├── cookiepool.py     微博 Cookie 池（轮换 / 冷却 / 失效）
    ├── weibo.py          微博接口、长文展开、评论抓取、撞风控自动换号
    ├── media.py          图片下载（尺寸段归一→最大尺寸）+ 去水印 + X 尺寸压缩
    ├── watermark.py      水印检测 + 裁掉底部水印带
    ├── linkx.py          10 家网盘链接 + 提取码提取、t.cn 短链展开
    ├── netdisk.py        网盘调度：域名判定 + 网盘管家适配器 / 夸克 CLI 回落
    ├── quark.py          夸克 CLI 封装：转存 → 定位 FID → 生成自己的分享链接
    ├── pk.py             网盘管家桥接客户端（Python 3.13 → 3.12 子进程）
    ├── pkwatch.py        源分享更新监听（整树快照 + 指纹差集 + 增量补转）
    ├── sharewatch.py     夸克 CLI 版更新监听（pk 未启用时的回落）
    ├── compose.py        X 文案组装（280 权重制截断 + 多网盘清单）
    ├── xqueue.py         X 发帖任务队列（SQLite，claim 原子化 + 节流）
    ├── xbrowser.py       browser 模式发帖器（入队，等油猴脚本领）
    ├── xpost.py          X 发帖：cookie / oauth1 / browser 三通道
    └── pipeline.py       串流程
```

## 快速开始

```bash
pip install -r requirements.txt

# 0. 复制配置模板，填 Cookie 和网盘账号
cp config.example.json config.json

# 1. 打开管理页填配置（推荐）
python run.py web          # http://127.0.0.1:8791

# 2. 也可以直接改 config.json：weibo.uids（账号列表）/ weibo.cookie
# 3. 验证抓取
python run.py fetch

# 4. 跑一轮（不转存不发帖，看流程）
python run.py dry

# 4. 正式跑一轮
python run.py once

# 5. 常驻
python run.py watch
```

常驻请用 `start_all.cmd`（双击）而不是直接 `python run.py watch`：它用
`pythonw.exe` + WMI 起进程，**零控制台窗口**，父进程是 `WmiPrvSE.exe`，
关掉窗口/断开终端都不会把它带走。`stop_all.cmd` 停。
`start_web.cmd` / `start_watch.cmd` 只起其中一个，同样零窗口、幂等。

## 轮询节奏与去重

**判定「新」看的是 mid，不是时间。** 每轮只翻第一页（他最近 20 来条），置顶帖剔除，
第一条非置顶就是「他最新发布的那条」；mid 在库里没有过就抓，跟它是 5 分钟前还是 3 小时前发的无关。
博主几小时才发一条也照样抓得到 —— 按时间窗砍的结果就是「超过窗口就当没发生」，轮询再密也是空转。

| 参数 | 位置 | 默认 | 作用 |
|---|---|---|---|
| `runtime.poll_interval` | config / 管理页「轮询间隔」 | `180` | 每轮间隔秒数，最小 60 |
| `runtime.jitter` | config | `10` | 每轮随机多加 0~N 秒，避免机器般精准的节奏 |
| `weibo.max_new_per_round` | config / 管理页「每轮最多新帖」 | `5` | 一轮最多处理几条新帖。`1` = 每轮只发最新那条，调大就是把积压一次补完 |
| `weibo.bootstrap_max_posts` | config | `3` | 第一次抓某个号（库里没有它的记录）时，只取最新 N 条，避免把历史全灌进来 |
| `weibo.max_age_minutes` | config / 管理页「首次回溯」 | `10` | **只影响首次抓取**的回溯范围，日常轮询不看它 |
| `weibo.publish_max_age_minutes` | config | `0` | 发布队列兜底：`0` = 不判死（推荐）；`>0` = 压超过 N 分钟就不发了 |

置顶帖为什么必须剔除：`statuses/mymblog` 返回的列表里，置顶永远排在最前面，但它的发布时间
可能是几个月前。不剔除的话，每一轮都会把它当成「最新一条」拉进来，日志天天重复
「N 条超出时间窗已丢弃」，看着就像在爬主页历史。

去重分两层，任何一层命中都不会重复产出：

1. **mid 去重**：`posts.mid` 是主键，见过的直接跳过 —— 同一条微博反复出现在时间线里也只入库一次。
2. **内容指纹去重**：`posts.content_hash` = 正文去空白后的 sha1（纯图博退化成图片文件名哈希）。博主删帖重发、同一条被转成多个 mid、图片重新上传换了 pid，只要文案一样就判重。入库时命中就把这条丢掉，日志打 `重复内容跳过 mid=...`。

旧版本按 `max_age_minutes` 同时卡发布队列，会把正常发布判成 `expired`（实测一个号
13:09~14:20 的 11 条全被误杀）。现在默认 `publish_max_age_minutes=0` 不再判死；
历史被误杀的可以捞回来：

```bash
python run.py revive --minutes 240      # 预览最近 4 小时被误杀的
python run.py revive --minutes 240 --yes  # 真恢复成 new，下一轮按发布时间从早到晚处理
```

**改完不用重启**：`watch` 每轮开头重读 `config.json`，休眠期间每 10 秒看一次。
管理页改「轮询间隔 / 每轮最多新帖」→ 下一轮就按新值跑；改小间隔会立刻中断当前休眠。
日志会打 `配置已更新：间隔 180s → 240s，每轮最多 1 → 5 条` 或
`休眠中检测到间隔变更 60s → 180s，立即按新间隔排下一轮`。
只有换 `runtime.db` 或 `media.dir` 才会重开连接（日志会写一条）。

```bash
python run.py watch        # 前台
start_watch.cmd            # 守护版：进程掉了自动拉起（双击即可）
start_bg.cmd               # 后台版：不弹窗口，关掉终端也活着（见下）
```

起不来 / 起来又断的排查顺序：先 `stop_all.cmd` 再 `start_bg.cmd`。

`start_bg.cmd` 走 `tools\start_bg.ps1`，用 WMI `Win32_Process.Create` 起 python，
父进程是 `WmiPrvSE.exe` 而不是当前 shell。原因：从终端或助手派生的进程挂在那个 shell 的
Job 上，shell 一退就被整组回收，现象是浏览器 `ERR_CONNECTION_REFUSED` 而日志停在某一刻。
由 WMI 起的进程不在任何会话 Job 里，所以关掉窗口、断开会话都不会死。
脚本幂等：`run.py web` / `run.py watch` 已在跑就不再起第二份（两个 watch 会重复抓取、重复转存）。
`stop_all.cmd` 按命令行精确匹配杀，不碰其它 python 进程。

## 数据落点（默认 D 盘）

`config.json → runtime.data_root` 决定库、日志、图片、`cookies.txt` 全放哪，默认 `D:/weibo-x-pipeline`：

```
D:\weibo-x-pipeline\
├── cookies.txt                     gallery-dl 用的 Netscape cookie（从 config 生成）
└── data\
    ├── state.db                    微博帖 / 网盘链接 / Cookie 池 / 发帖状态
    ├── run.log                     运行日志
    ├── media\<mid>\01_xxx.jpg       下载的原图
    └── gdl\<nn>_xxx.jpg            gallery-dl 抓的图
```

项目目录里只剩代码和配置，跑完不会往 C 盘写图片或数据库。`runtime.db / media.dir / runtime.log`
填相对路径时一律相对 `data_root` 解析；填绝对路径就按绝对值走。留空 `data_root` 则回到
「都在项目根下」的老行为。管理页「基础配置」底部会显示当前实际落点。

## 管理页（多 Cookie + 网盘配置）

```bash
python run.py web            # 默认 127.0.0.1:8791
python run.py web --port 9000
start_web.cmd                # 守护版：进程掉了自动拉起（双击即可）
```

`start_web.cmd` 里写死了本机解释器的绝对路径（`.workbuddy\binaries\python\...`，不存在则退到
`Programs\Python\Python313`），因为 PATH 上的 `WindowsApps\python.exe` 是应用商店存根，
在非交互 shell 里会直接报 127 起不来。要彻底停止就关掉那个 cmd 窗口。

四块：Cookie 池、网盘账号、转存试跑、抓取与基础配置。只监听本机，不对外。

顶部四个页签切换，一次只显示一块，切走的整块从布局里移除，不会留白。
页签带状态徽标：Cookie 池显示池内条数（池子空=黄，全部失效=红）；网盘账号显示 `✓ 就绪`
/ `– 待配置` / `! 异常`。当前页签写进 URL hash（`#pool` `#netdisk` `#transfer` `#config`），
可直接收藏或分享某个页签，刷新后停在同一页，切页签会滚回顶部。

### 微博 Cookie 池

一个号连抓几十条就开始返 `432` / `ok:-100` / 登录页，所以池子里放多个号轮换。

**添加**：把浏览器里的 Cookie 整段粘进去，一行一条，支持带备注：

```
主号	SUB=_2A25...; SUBP=0033...; SCF=...; ALF=...
小号1 SUB=_2A25...; SCF=...
SUB=_2A25...; SCF=...
```

三种格式都认：`备注<TAB>Cookie`、`备注 空格 Cookie`、纯 Cookie。

**这一列是「谁的登录态」**：表里「微博账号」读的是这条 Cookie 实际登录的昵称和 UID
（加号时自动体检一次并落库，老数据点「测试」补全）。它回答的是"我是以谁的身份在抓"，
不是"我在抓谁"——被监控的账号在「基础配置 → 新增监控账号」里配。

两者相同时（表格会标 `同号自读·无替补`），属于一种可用的特殊配置：以目标号自己的身份读
它自己的时间线，请求特征完全是正常用户看自己的主页，风控概率最低。代价是**没有替补**——
这个号掉线、改密、被限，整条流水线当场断，池里没有第二个人能顶上。
所以要么接受这个单点，要么再补一条小号（小号读公开主页同样能拿到全部内容）。

**状态机**（`src/cookiepool.py`）：

| 状态 | 含义 | 自动转回 |
|---|---|---|
| `active` | 可调度 | — |
| `cooldown` | 刚失败，退避冷却 | 60s / 5min / 30min 三档，到点自动回 active |
| `invalid` | 连续失效 3 次 | 需人工「复活」，或换新 Cookie 后自动回 active |

**轮换**：在可用号里取 `last_used` 最小的（最久没用），天然均摊。
一次抓取里撞到风控，`WeiboClient` 会换下一个号重试同一请求，最多换 3 次。

页面上每行有「测试」，会真去打一次 `profile` 接口，返回账号名和粉丝数 —— 这是唯一能确认 Cookie 还有效的方法。批量「全部体检」会每个号间隔 0.8s，避免自己把自己打成风控。

命令行等价操作：

```bash
python run.py pool list
python run.py pool add 'SUB=...; SCF=...' --label 号A
python run.py pool test        # 用池子抓一次，验证调度
python run.py pool revive 3
```

池子为空时自动回落到 `config.weibo.cookie`，不影响单号用法。

### 监控账号（多 UID）

`config.weibo.uids` 是账号列表，一个数组装几个号都行；`weibo.uid` 只为兼容老配置保留，
加载时自动取 `uids[0]`（`src/cfg.py:weibo_uids`）。

**在管理页加（推荐）**：`#config` → 「新增监控账号」框，一行一个，粘完点「添加账号」。
三种写法都收，不用手动截数字：

```
7982893314
https://weibo.com/u/1234567890
uid:5555555555
```

加完点「读取昵称 / 粉丝」确认没填错 —— 打一次 `profile` 接口，回昵称+粉丝数+微博数；
UID 不存在或已注销会直接标红（接口不返回 user），不会等到跑批才发现。

**直接改 config.json**：往 `weibo.uids` 数组里加一条即可，重启进程生效。

**命令行**：

```bash
python run.py uid list
python run.py uid add 7982893314 https://weibo.com/u/1234567890
python run.py uid del 1234567890
```

一轮抓取的顺序（`src/pipeline.py:Pipeline.collect`）：遍历 `uids`，每个号按自己的
`posts.created_at` 断点续抓，`Referer` 按当前账号切（串号容易被判异常）。
**单个账号失败只跳过它自己**（私密/注销/接口异常都会记一条 warning 继续下一个），
Cookie 失效属于全局问题，仍然整轮中止等人工更新。
`max_parse`（每号解析上限，默认 30）是**按账号**算的，不是总数。

同一个 Cookie 池服务所有账号，号池越少越容易撞风控，账号多了就多备几条 Cookie。

### 网盘账号（只做夸克，可多账号）

转存只走夸克，`netdisk.enabled = ["quark"]`。UC 的分享链接也认，底层是同一套接口。

| 环节 | 命令 |
|---|---|
| 转存 | `saveas --url … --passcode …` |
| 定位转存后的 FID | `saveas` 返回的 `save_as_top_fids`，回落 `browse` 按目录名找 |
| 生成自己的分享 | `share <fid> --title …` |
| 查当前账号 | `get-user-info` |
| 换号 | `unauthorize` → `login` |

统一入口在 `src/netdisk.py`，上层只拿 `{ok, provider, share_url, passcode, save_path, msg, account}`。
百度/阿里/115/天翼/迅雷/123/移动云盘/微云仍会被 `linkx` 认出来并入库，
但状态标 `unsupported`，原始链接保留着，需要时手动存一次。

#### 多账号怎么实现的

官方 CLI 一份安装只有一份登录态：`login` 会把 token 写进
`<CLI 所在目录>/../workbuddy/config.json` 的 `currentUserId`，且命令没有
`--account` / `--profile` 这类参数，所以直接跑两个号是做不到的（会互相顶掉）。

绕开的办法是**副本隔离**：每个账号一份独立的 CLI 副本，放在

```
D:\weibo-x-pipeline\quark-accounts\<账号id>\scripts\quark-drive.cjs
```

因为 CLI 是按自身路径推导配置目录的，副本之间登录态完全独立，可以同时在线。
实测：新建副本后 `get-user-info` 返回 `code:-103 未登录`，不会串到主号。

管理页「网盘账号」：

| 操作 | 接口 | 说明 |
|---|---|---|
| 列表 | `GET /api/quark/accounts` | 逐个探昵称 / 会员 / 容量，标出哪个是默认 |
| 新增 | `POST /api/quark/accounts {"alias":"…"}` | 复制一份 CLI 副本，id 自动取 ascii（中文别名会变成目录名，node 命令行传中文路径容易出事） |
| 登录 / 换号 | `POST /api/netdisk/quark/login {"account":"<id>"}` | 见下 |
| 解绑 | `POST /api/netdisk/quark/unbind {"account":"<id>"}` | 只影响这个副本 |
| 设为默认 | `POST /api/quark/accounts/<id>/active` | 转存优先用它 |
| 删除 | `DELETE /api/quark/accounts/<id>` | 副本目录一起删，最后一个不许删 |

转存时按「默认账号 → 其他已授权账号」顺序挑，默认号掉线会自动顺延到下一个，
日志里会写 `转存成功（<昵称>）→ <链接>`。

#### 授权是阻塞式的

`login` 不接收 token 时，CLI 会自己起本地授权服务并**打开浏览器**，然后阻塞到用户
在浏览器里点确认为止。所以这个接口不能同步等：

1. `POST /api/netdisk/quark/login {"account":"<id>"}` 立刻返回 `{pending:true}`，
   同时后台线程用 300s 超时跑 CLI
2. 前端每 3 秒轮询 `GET /api/quark/accounts/<id>/login-job`，拿到 `ok` 就刷新列表
3. 授权成功后昵称自动写回 `config.netdisk.quark_accounts[].alias`

如果手上有授权码（`agent_auth_code`），直接走 `login --token <code>`，同步返回，
不用等浏览器。

#### 换夸克账号（单账号时代的老流程，仍然可用）

凭证存在 CLI 本地，跟着机器走而不是跟着 config。管理页「网盘账号」里点某个账号的
「登录 / 换号」（也可直接访问 `/?swap=1#netdisk` 展开）：

1. **解绑当前账号**（可选，这个副本登录过别的号时才需要）—— 调 `unauthorize`，
   返回一个地址或二维码，必须用**夸克网盘独立 App** 打开确认，普通浏览器打开无效
2. **登录新账号** —— 「获取授权链接」调 `login`，浏览器自动弹出授权页
3. **验证** —— 卡片上会显示新账号昵称、会员等级和容量，认一下是不是要的那个号

解绑到重新授权之间，转存会失败（`code` 非 0），发帖那步不受影响。

命令行等价：

```bash
python run.py netdisk-status
python run.py test-netdisk 'https://pan.quark.cn/s/xxx' --code 6x9k
```

## 三个凭证怎么拿

### 1. 微博 UID
主页地址 `https://weibo.com/u/1234567890` 里的 `1234567890`；或 `m.weibo.cn/u/1234567890`。

### 2. 微博 Cookie（必需）
手机端接口现在对游客返回 432 / `ok:-100`，必须带登录态。

1. 浏览器打开 `https://m.weibo.cn` 并登录
2. F12 → Network → 刷新 → 任选一个 `m.weibo.cn` 请求
3. 复制请求头里的完整 `Cookie`，整段贴进 `config.json` 的 `weibo.cookie`

关键是 `SUB` 这个字段，有它就能过。Cookie 一般能撑几周，失效时日志会写 `WeiboAuthError`，
换一条新的重启即可。

### 3. X 发帖凭证

**A. cookie 模式（默认，不用开发者账号）**

登录 x.com 后 F12 → Application → Cookies → `https://x.com`：

- `auth_token` → `x.cookie_mode.auth_token`
- `ct0` → `x.cookie_mode.ct0`

`bearer` 已内置公开 web token，不用改。

**B. oauth1 模式（官方 API，更稳）**

在 developer.x.com 建 App，权限设 Read and Write，拿到四项填进 `x.oauth1_mode`，
再把 `x.mode` 改成 `"oauth1"`。

## 关键实现说明

### 图片抓取与水印

**实测结论：换尺寸段拿不到无水印图。** 拿 uid 7982893314 同一张 pid 逐段拉下来放大右下角比对：

| 尺寸段 | 尺寸 | 体积 | 右下角水印 |
|---|---|---|---|
| `large` | 1080×810 | 94902B | 微博 logo + @昵称，清晰 |
| `original` | 1080×810 | 94902B | 同上 |
| `mw2000` | 1080×810 | 94902B | 同上 |
| `orj1080` | 1080×810 | 78265B | 同上 |
| `woriginal` | 1080×810 | 47592B | 同上，且压缩更狠、画质更差 |
| `bmiddle` | 440×330 | 25711B | 同上 |

博主开了水印开关时，**服务端把「微博 logo + @昵称」烧进所有尺寸**，URL 层没有干净版本。
只有博主本人后台导出的原图才没水印。所以 `media.unwatermark()` 的用处只剩一个：
把接口偶尔返回的小尺寸段抬到最大尺寸，不承诺去水印。

`media.remove_watermark = true`（默认）时，`src/watermark.py` 会**把图片最下面那条水印带直接裁掉**：

- 裁掉高度 = `3.2%W + 1.4%W + 4px`（几何按**图宽**，实测 690~2000px 宽拟合）
- 先检测（框内高频边缘密度 + 成片近白行数 ≥ 3），检测不到就不裁
- 原图 `NN_xxx.jpg` 永远保留，成品另存 `NN_xxx_wm.jpg`，改了算法能重跑

试过像素级修补（上下镜像移植 / 纯色填充），在白底文字海报上会把正文毁掉或出现倒字乱码，
所以最终选了裁剪：损失 4~7% 高度，换 100% 干净。实测 16 张图裁掉 35~96px，无残留。

### 开源抓图工具（已接入）

`tools/gdl.py` 是 [gallery-dl](https://github.com/mikf/gallery-dl) 的封装，比自研的下载器多两件事：

- **gif / livephoto 原生支持** —— `pic.type == gif` 时它走 `pic["video"]` 直接拿 mp4 动图
- **`archive` 文件按 status_id 去重** —— 补历史时不会重复下载

```bash
pip install gallery-dl

# 抓整个账号（自动用 config.json 里的 cookie 生成 cookies.txt）
python tools/gdl.py --uid 7982893314 --range 1-20

# 抓单条
python tools/gdl.py --status https://weibo.com/7982893314/RvFGnBkGI

# 只看 URL 不下载
python tools/gdl.py --uid 7982893314 --urls-only
```

实测 `--range 1-8` 抓到 7 张 jpg + 1 个 gif，落 `data/gdl/`，命名 `序号_原文件名.ext`。

它抓到的图**同样带水印**——水印在像素里，工具层绕不过。其他常被提到的开源项目：
`dataabc/weibo-crawler`（写 Excel/CSV，图存本地）、`NanmiCoder/MediaCrawler`（Playwright 登录，
覆盖微博/小红书/抖音/B站）、`you-get` / `lux`（偏视频）。都是「能抓，不去水印」。

去水印这层能用的开源件是 **IOPaint**（原 lama-cleaner，Apache-2.0，本地跑 LaMa 模型）：

```bash
pip install iopaint
iopaint start --model=lama --device=cpu --port=8080
# 浏览器里刷掉水印区域，或用 --image / --mask 批量 inpaint
```

超过 5MB 的图会给 X 自动压到 2560px / q88（X 单图上限 5MB）。

### 网盘链接

支持夸克、UC、百度、阿里云盘、115、天翼、迅雷、123、移动云盘、微云。
提取码按链接前后 60/80 字符窗口就近匹配（`提取码/密码/pwd/code`），也吃 URL 自带的 `?pwd=`。
窗口用**相邻链接**夹住：一条微博并排贴 `d:/k:/x:` 三个盘时，夸克不会捡到迅雷的 `?pwd=`。
`t.cn` 短链会跟随重定向拿到落地页再匹配。

正文里以超链接形式出现的网盘地址（`<a href="https://pan.quark.cn/s/xxx">网页链接</a>`）
会把 href 提出来，不会只留「网页链接」四个字 —— 早期版本只认 `t.cn`/`sinaurl`，
导致大量帖 `has_netdisk=1` 但零链接。诊断：`python tools/probe_links.py`。

### 转存

调夸克官方 CLI（`~/.workbuddy/skills/quarkclouddrive/scripts/quark-drive.cjs`）：

1. `saveas --url <原链接> --passcode <提取码>` → 转存到自己网盘
2. 用返回的 `save_as.to_pdir_fid` browse 目录，按名字定位转存后的 FID
3. `share <FID>` → 生成**自己的**公开分享链接

发到 X 的是自己的分享链接，不是原博主的。

**没有夸克链接的帖直接跳过**（`netdisk.require_quark=true`）：博主的帖常常同时贴百度/迅雷/夸克，
只有百度和迅雷的那种，退回去发原链接等于替他引流，而且提取码在正文里被拆开就是废链。
发帖失败重试时复用已转存的分享链接，不会重复转存。

### 文案

X 的长度按权重算：CJK 记 2，拉丁记 1，链接固定记 23。所以中文正文实际只有 ~130 字余量。
`compose.build()` 先算固定骨架（链接 + 提取码 + 话题 + 原帖地址）的权重，剩下的给正文，
超了按权重截断并加 `…`；被截断时自动在自己帖子下面回一条完整正文。

模板在 `config.json → x.template`：

```
{text}\n\n📦 网盘：{share_url}\n{passcode_line}🎬 原帖：{source_url}\n\n#{tags}
```

## 常用命令

| 命令 | 说明 |
|---|---|
| `python run.py web` | 起管理页（Cookie 池、网盘、转存试跑） |
| `python run.py fetch --pages 2 --limit 8` | 只抓取并打印解析结果，验证 Cookie |
| `python run.py dry` | 跑一轮但跳过转存和发帖 |
| `python run.py once --limit 5` | 正式处理最多 5 条 |
| `python run.py watch` | 常驻，间隔取 `runtime.poll_interval` ± 抖动 |
| `python run.py test-x --text "hello"` | 测 X 发帖（可加 `--image 路径`） |
| `python run.py test-quark "https://pan.quark.cn/s/xxx" --code abcd` | 单独测夸克转存 |
| `python run.py test-netdisk "https://pan.baidu.com/s/1xxx" --code abcd` | 按域名自动选网盘转存 |
| `python run.py netdisk-status` | 两家网盘的配置与授权状态 |
| `python run.py pool list\|add\|test\|revive` | Cookie 池管理 |
| `python run.py stats` | 看状态分布与最近失败原因 |
| `python run.py selftest` | 离线自测（水印、链接、权重、池子、网盘调度） |

## 定时跑

Windows 计划任务：

```bash
schtasks /Create /TN "weibo-x" /TR "python C:\Users\Administrator\WorkBuddy\2026-12-13-12-57-00\weibo-x-pipeline\run.py once" /SC MINUTE /MO 10
```

Linux/macOS：

```
*/10 * * * * cd /path/to/weibo-x-pipeline && python run.py once >> data/cron.log 2>&1
```

## 状态与排错

所有状态在 `data/state.db`：

```sql
SELECT mid, status, attempts, error FROM posts ORDER BY updated_at DESC LIMIT 20;
SELECT mid, provider, url, transfer_url, status FROM netdisk_links;
```

- `posts.status`：`new` 待处理 / `skipped` 无网盘链接 / `transferred` 仅转存（dry-run）/ `posted` 已发 / `failed` 失败
- 失败自动重试，`attempts` 到 3 停止，改完原因后可 `UPDATE posts SET attempts=0, status='failed' WHERE mid=...` 复活
- 微博 `432` / `ok:-100` = Cookie 失效，换 `weibo.cookie`
- X `429` = 限流，日志会算出需要等待的秒数
- 夸克 `-2101` = 分享链接格式不对或被取消

## 已知边界

- **抓到的图带水印**：博主开了水印开关时，服务端烧进所有尺寸段，URL 层没有干净版本。
  处理方式是**裁掉底部水印带**（`media.remove_watermark`），损失 4~7% 高度；图片**右上角**的
  「空气微腐」是出处在图里烧好的，任何 URL 段都拿不到干净版，不处理
- 自动转存走网盘管家适配器（夸克 / 百度 / 迅雷），未启用 `netdisk.pk` 时回落夸克 CLI
- 百度非会员有转存文件数上限，超限会报「转存文件数超限」；迅雷 SSO 过期需在网盘管家界面重新扫码
- 夸克换号期间（解绑后未授权）转存会失败，需要到管理页把新号登上
- 视频不下载、不上传 X（原帖视频只保留原帖地址）
- 微博评论区只抓热门评论前 N 页，网盘链接藏在转发链深处的情况抓不全
- `tools/gdl.py` 依赖 `gallery-dl`（`pip install gallery-dl`），不装不影响主链路
- 管理页是 Flask 自带的开发服务器，只绑 127.0.0.1，别往外网暴露
