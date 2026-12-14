# weibo-x-pipeline

监控指定微博账号 → 抓正文和图片 → 提取网盘链接 → 转存到**自己的**网盘并生成**自己的**分享 → 组装文案发到自己的 X。

一条命令常驻，不需要浏览器自动化（发帖可选油猴桥接）。纯 Python + requests，状态落 SQLite。

```
微博时间线 ──► 去重入库 ──► 提链接+提取码 ──► 转存到我的夸克/百度/迅雷 ──► 生成分享
                                                                      │
                              裁水印 + 压尺寸 ◄── 抓图 ◄─────────────┘
                                    │
                              组装文案 ──► X 队列 ──► 发帖
```

---

## 一、环境要求

| 项 | 版本 | 必需 | 说明 |
|---|---|---|---|
| Python | **3.10+**（开发用 3.13） | ✅ | 主程序 |
| Python | **3.12** | 仅网盘管家模式 | 网盘管家的适配器是 3.12 字节码，必须单独装一个 3.12 解释器 |
| Node.js | 18+ | 仅夸克 CLI 模式 | 夸克官方 CLI 是 `.cjs` |
| Tampermonkey | 任意 | 仅 browser 发帖模式 | 装在 Chrome/Edge 上 |
| 「文阵·网盘管家」 | 2.0.1 | 仅网盘管家模式 | 提供夸克/百度/迅雷三盘适配器 |
| 操作系统 | Windows | 推荐 | 后台常驻脚本是 `.cmd`/`.ps1`；Linux/macOS 可用 `nohup` 或 systemd |

安装依赖：

```bash
pip install -r requirements.txt
# requests>=2.31  Pillow>=10.0  numpy>=1.24
# 可选：pip install gallery-dl   （tools/gdl.py 抓 gif/livephoto 用，不装不影响主链路）
```

---

## 二、五分钟跑通（最小配置）

```bash
git clone https://github.com/ximishan/weiboMessageToOther.git
cd weiboMessageToOther
pip install -r requirements.txt
cp config.example.json config.json
```

打开 `config.json`，**只有 3 项是必填的**：

```jsonc
{
  "weibo": {
    "uids": ["7982893314"],        // ① 要监控谁的微博（主页地址里的数字）
    "cookie": "SUB=_2A25...; ..."  // ② 你的微博登录 Cookie
  },
  "runtime": {
    "data_root": "D:/weibo-x-pipeline"  // ③ 数据库/日志/图片落哪
  }
}
```

然后：

```bash
python run.py fetch      # 只抓取并打印，验证 Cookie 有效
python run.py dry        # 跑一轮但不转存、不发帖，看流程通不通
python run.py once       # 正式跑一轮
python run.py watch      # 常驻（Windows 推荐双击 start_all.cmd）
```

到这一步**抓取已经能用**。要发到 X、要做网盘转存，继续看下面第三节、第四节。

### 用管理页一键开始（不用记命令）

双击 `start_all.cmd` 后打开 http://127.0.0.1:8791/ ，页面最上方有「开始任务」：

1. 粘贴微博主页链接（如 `https://weibo.com/u/7982893314`，直接贴数字 UID 也行）
2. 点 **开始任务**

点击后做三件事：把该 UID 加进监控列表（已存在就跳过）→ 确保 `watch` 后台进程在跑 → 写唤醒文件让 `watch` 跳过休眠立刻抓一轮。
之后按 `runtime.poll_interval` 常驻轮询，只抓最近 `weibo.max_age_minutes` 分钟内的微博；正文里的汇总文档会全量解析，按《》内剧名和本地已发布内容判重后转存、入队。
唤醒靠 `data_root/data/run_now.flag`，`watch` 每轮休眠时每秒查一次，所以不用等满 120 秒，也不会另起进程重复抓同一个 mid。

按钮下方的「刷新日志」直接显示 `data_root/data/run.log` 尾部（点开始/停止后会自动跟 20 秒）。日志把卡在哪一步分开写了：

```
账号 7982893314：拉取时间线（最多 3 页，窗口起点 22:16:43）
账号 7982893314：接口返回 20 条（置顶跳过 2 条）    ← 接口有数据
账号 7982893314：窗口外丢弃 20 条（早于 22:16）      ← 时间窗内没有，不是抓取失败
本轮完成：无新内容
```

接口一条都没返回时写的是「没有可抓的微博」；Cookie 失效会单独报 `WeiboAuthError` 并暂停轮询。

**「停止任务」做什么**：停掉 `watch` 进程 + 把 `x.browser.auto_post` 置为 `false`（发帖闸关闭）。
**队列不动**：`pending`/`held`/`done`/`cancelled` 全部原样保留，已 `claimed` 的退回 `pending`，点「开始任务」后按 3~5 分钟节奏接着发。
唯一无法撤回的是浏览器脚本已经取走、正在发的那一条 —— 它会在当前这条完成后停下。

**记住上次任务**：每次点「开始任务」都会把原始输入和 UID 写进 `runtime.last_task`。管理页重启时：
- 输入框自动预填上次的链接，下面显示「上次任务：UID …」
- 只要「重启后自动执行上次任务」勾选着（默认开），就会确保该 UID 在监控列表、确保 watch 在跑，并立刻抓一轮
- watch 日志会出现 `自动恢复上次任务：UID=…`

想重新测试时，在「发帖队列」点「清空发布记录」：只删 `x_jobs` 里的 X 发布记录，**已经抓取入库的帖子不动**。要连帖子状态一起重来，用 `python run.py revive --yes`（把过期的帖捞回待处理）。

---

## 三、三个凭证怎么拿

### 1. 微博 UID

主页地址 `https://weibo.com/u/1234567890` 里的 `1234567890`。

`weibo.uids` 是数组，可以监控多个号。管理页 `#config` → 「新增监控账号」支持直接粘主页链接，会自动抽数字。

### 2. 微博 Cookie（必需）

微博接口对游客返回 `432` / `ok:-100`，必须带登录态。

1. 浏览器登录 `https://weibo.com`（或 `m.weibo.cn`）
2. F12 → Network → 刷新 → 任选一个 `weibo.com` 请求
3. 复制请求头里的**完整 Cookie**，整段贴进 `weibo.cookie`

关键是 `SUB` 字段，有它就能过。Cookie 一般能撑几周，失效时日志写 `WeiboAuthError`。

**一个号抓几十条就会被限流**，所以推荐用 Cookie 池（管理页 `#pool`）放多个小号轮换：

```
主号	SUB=_2A25...; SUBP=0033...; SCF=...; ALF=...
小号1 SUB=_2A25...; SCF=...
```

三种格式都认（`备注<TAB>Cookie` / `备注 空格 Cookie` / 纯 Cookie）。池子为空时自动回落到 `weibo.cookie`。

### 3. X 发帖凭证

三选一，见第四节。

---

## 四、X 发帖：三种模式

`config.json → x.mode` 选一个。

### 模式 A：`browser`（推荐，不用开发者账号）

原理：任务进本地 SQLite 队列，Tampermonkey 脚本在**你已经登录的 x.com 页面里**填框、上传图、点 Post，回执写回队列。不需要 `auth_token` / `ct0`，也不用复刻 GraphQL 签名。

**配置步骤：**

1. `x.mode` 设为 `"browser"`（`config.example.json` 默认就是）
2. 起服务：`python run.py web`（默认 `http://127.0.0.1:8791`）
3. 浏览器装 Tampermonkey 扩展
4. 装脚本：把 `tools/x_autopost.user.js` 全文复制 → Tampermonkey 面板 →「添加新脚本」→ 粘贴覆盖 → 保存
   - 或起个本地服务用「从 URL 安装」：`python -m http.server 8792 --bind 127.0.0.1`，然后访问 `http://127.0.0.1:8792/tools/x_autopost.user.js`
5. 打开 `https://x.com/home` 并**保持这个标签页开着** —— 脚本靠它轮询队列

脚本每 5 秒问一次 `/api/xq/next`，有任务就领走（服务端原子 claim，两个标签页不会抢到同一条）；脚本崩了任务 240 秒后自动退回 pending，不会卡死流水线。

**必须先开总闸**（默认是关的，防止误发）：

```jsonc
"x": { "browser": {
  "auto_post": true,        // ← 总闸。false 时脚本只心跳、领不到任务
  "min_interval_sec": 600,  // 两条之间至少隔 10 分钟
  "daily_max": 10           // 每天最多 10 条
}}
```

改完重启服务生效。

### 模式 B：`cookie`（不用开发者账号，但会撞风控）

登录 x.com 后 F12 → Application → Cookies → `https://x.com`：

- `auth_token` → `x.cookie_mode.auth_token`
- `ct0` → `x.cookie_mode.ct0`
- `bearer` 已内置公开 web token，不用改

### 模式 C：`oauth1`（官方 API，最稳）

developer.x.com 建 App，权限设 **Read and Write**，拿四项填进 `x.oauth1_mode`：

```jsonc
"x": { "mode": "oauth1", "oauth1_mode": {
  "consumer_key": "...", "consumer_secret": "...",
  "access_token": "...",  "access_token_secret": "..."
}}
```

### 防封号：三层闸门

| 闸门 | 配置 | 作用 |
|---|---|---|
| 总闸 | `x.browser.auto_post` | `false` 时脚本只心跳不发帖 |
| 最小间隔 | `x.browser.min_interval_sec` | 距上一条不足 N 秒就不给任务，默认 `180`（3 分钟） |
| 最大间隔 | `x.browser.max_interval_sec` | 实际间隔在 min~max 之间随机，默认 `300`（5 分钟）；`0` = 固定用最小间隔 |
| 每日上限 | `x.browser.daily_max` | 当天已发满 N 条就不给任务 |

这四项在管理页「配置」页签可直接改（X 最小间隔 / X 最大间隔 / X 每日上限 / 自动发 X），等价于改 `config.json` 里 `x.browser` 的同名字段；watch 每轮开头重载配置，下一轮就生效，不用重启。

节流逻辑在服务端（`src/xqueue.py:throttle`），挡在脚本取任务之前 —— 脚本只是轮询，服务端不给 job 它什么都不做。间隔绑定**上一条发帖完成时间**，每两条单独抽一个随机值并缓存住，不会因为多次轮询而反复重抽。

> **实测教训**：脚本装上后曾在 2 分半钟里连发 11 条（间隔 10~30 秒），典型 spam 节奏。
> 所以默认 `auto_post: false`，`min_interval_sec: 180`，`max_interval_sec: 300`，`daily_max: 10`。别为了快把它调小。

**发布不看时间。** 时间窗只管抓取（`weibo.max_age_minutes` 决定哪些新微博入库），帖子一旦入库就按先后依次转存、入队、发出去，压再久也照发。发布节奏只由 `x.browser.min/max_interval_sec` 控制，不再有「发布窗口」这道闸。

---

## 五、网盘转存：两种后端

发到 X 的是**你自己的分享链接**，不是原博主的。

### 后端 A：网盘管家（夸克 + 百度 + 迅雷 三盘）

用「文阵·网盘管家」的适配器能力，账号不用重新登录 —— 桥接层直接读网盘管家的 `accounts.json`。

**前置：**

1. 本机装了「文阵·网盘管家」（默认找 `D:\文阵软件\网盘管家\app\2.0.1\文阵_网盘管家.exe`，可用 `--exe` 指定）
2. **单独装一个 Python 3.12**（网盘管家的字节码是 3.12 的，主程序 3.13 加载不了）
3. 在网盘管家界面里把三个盘都登录好

**配置：**

```jsonc
"netdisk": {
  "enabled": ["quark", "baidu", "xunlei"],
  "pk": {
    "enabled": true,
    "python": "C:/Users/<你>/AppData/Local/Programs/Python/Python312/python.exe",
    "bridge": "tools/pk_bridge.py",
    "target_dir": "/微博资源",       // 转存到网盘的哪个目录（不存在会自动建）
    "acc_id": {"quark": "", "baidu": "", "xunlei": ""},  // 留空=用网盘管家里该盘的当前账号
    "share_period": 0,               // 分享有效期，0=永久
    "timeout": 900
  },
  "publish_all_pans": true           // 一条帖同时挂三个盘的链接
}
```

首次调用时 `tools/pk_extract.py` 会自动从 EXE 里抽出适配模块到 `vendor/pankeeper/`（带 exe 大小+mtime 缓存，EXE 升级自动重抽，不用手动管）。

验证：

```bash
python run.py netdisk-status
python run.py test-netdisk "https://pan.quark.cn/s/xxx" --code 6x9k
```

### 后端 B：夸克 CLI（只要夸克时用）

需要 Node.js 和夸克官方 CLI `quark-drive.cjs`（来自 WorkBuddy 的 `quarkclouddrive` skill）：

```jsonc
"netdisk": {
  "quark_cli": "C:/Users/<你>/.workbuddy/skills/quarkclouddrive/scripts/quark-drive.cjs",
  "target_dir_fid": "目标目录的 fid",
  "enabled": ["quark"]
}
```

流程：`saveas` 转存 → 用返回的 `save_as_top_fids` 定位 FID（回落 `browse` 按目录名找）→ `share <fid>` 生成自己的分享。

**多账号**：官方 CLI 一份安装只有一份登录态，命令没有 `--account` 参数，两个号会互相顶掉。绕开的办法是**副本隔离** —— 每个账号复制一份独立 CLI 到 `D:\weibo-x-pipeline\quark-accounts\<id>\scripts\quark-drive.cjs`，CLI 按自身路径推导配置目录，副本之间登录态完全独立。管理页 `#netdisk` 可以一键新增/登录/切换/删除副本。

### 不转存的盘

`linkx` 认得夸克、UC、百度、阿里云盘、115、天翼、迅雷、123、移动云盘、微云十家。没在 `netdisk.enabled` 里的会被识别入库，但状态标 `unsupported`，原始链接保留着，需要时手动存一次。

`netdisk.require_quark = true`（默认）：一条微博里**没有夸克链接就跳过不发**。因为博主的帖常常同时贴百度/迅雷/夸克，只有百度和迅雷的那种，退回去发原链接等于替他引流，而且提取码在正文里被拆开就是废链。

---

## 六、完整配置参考

`config.example.json` 是脱敏模板，所有字段都在下面。

### `weibo` — 抓取

| 字段 | 默认 | 说明 |
|---|---|---|
| `uids` | `["你的微博 uid"]` | **必填**。要监控的账号列表，可多个 |
| `uid` | 同上 | 兼容老配置，加载时自动取 `uids[0]` |
| `cookie` | 占位串 | **必填**。微博登录 Cookie。管理页 Cookie 池非空时优先用池子 |
| `max_pages` | `3` | 每次翻几页时间线（每页约 20 条） |
| `fetch_comments` | `true` | 是否抓评论区（网盘链接常藏在评论里） |
| `comment_pages` | `2` | 每条微博抓几页热门评论 |
| `min_interval` | `1.2` | 请求间隔秒数，别调太小 |
| `only_with_netdisk` | `true` | 只要带网盘链接的微博 |
| `max_parse` | `30` | 每个账号的解析上限（按账号算，不是总数） |
| `max_age_minutes` | `10` | **抓取时间窗**。只抓发布时间在「现在 − N 分钟」之后的微博；例：10 分钟、现在 20:30 → 只认 20:20 之后发的帖，更早的一律不抓不入库。`0` = 不限（会把整页历史当新帖，慎用） |
| `digest_max_entries` | `5` | 汇总帖一轮最多处理几个条目。`0` = 不限。超出的条目照样落库排队，下一轮接着发 |
| `digest_strict_titles` | `false` | 剧名判重口径。`false` = 有书名号认书名号，没有书名号的条目去掉集数/备注后按剧名本体判重；`true` = 只认书名号，没书名号的一律不判重 |

### 汇总帖（正文只有一个文档链接）

博主会发「1213汇总」这种帖：正文只有一条短链，落地是在线文档（超级文档 `sdocapp.com`），
文档里按段落列出几十条资源，每条带 `d：`（百度）`k：`（夸克）`x：`（迅雷）三个短链。

处理方式（`src/sdoc.py` + `src/titles.py` + `pipeline._process_digest`）：

1. **全量拉本地**：文档里每个条目落一行 `posts`（`mid = 父mid#序号`），原始链接存 `posts.raw_links`。
2. **按剧名判重**：取书名号《》里的内容当「漫剧身份」，跟本地已发布/已转存的内容比；
   一致就是同一部剧 → 标 `skipped`，**不转存、不进队列**。
   没有书名号的条目（`听雪 1-8 🍚`、`千年爱恋 26-27 🐰（超级好看）`）默认走兜底：
   去掉集数、括号备注、emoji 后按剧名本体判重，`digest_strict_titles=true` 可关掉兜底。
3. **其余进队列**：展开短链 → 三盘转存 → 发 X，节奏由 `x.browser.min_interval_sec ~ max_interval_sec` 控制。

手动跑一条汇总帖（真转存，不发帖）：

```bash
python -u tools/run_digest.py --url https://weibo.com/u/7982893314/RvIYnm1Uq --limit 3 --db data/_try.db
python -u tools/run_digest.py --url https://weibo.com/u/7982893314/RvIYnm1Uq        # 写正式库
```

**同名合并（默认开）**：目标目录里已经有同名目录时**不新建 `(1)(2)` 副本**，只把分享里
缺的文件补进原目录，原目录继续用 —— 之前发出去的分享链接内容自动跟着更新。
配置在 `netdisk.pk`：

| 键 | 默认 | 作用 |
|---|---|---|
| `merge_same_name` | `true` | 同名合并：只补差异，不新建副本。`false` = 每次整棵转存（会堆 `(1)(2)`） |
| `reuse_share` | `true` | 目录已经分享过就沿用原链接，不重复建分享。`false` = 每次新建一条分享 |

合并的三条路径（`tools/pk_bridge.py`）：读得到分享子层 → 递归比对只转缺的；读不到子层
（百度部分分享只给根层）→ 整棵转进 `.merge_<时间戳>` 暂存目录，把缺的搬进原目录后删暂存；
目标目录没有同名条目 → 整棵转存。盘里同时有 `X` / `X(1)` / `X(2)` 时一律落到 `X`。

转存侧的两个坑（`tools/pk_bridge.py` 已处理，换后端时注意）：

- **百度目标目录已有同名目录时，转存接口返回成功但根本不落盘**。桥接先给目标目录拍快照、
  转存后轮询等新 fid；没等到就按分享根层名字找盘里已有的同名条目，直接分享那一份
  （资源已经在自己盘里，不再堆重复目录）。
- **一个分享可能有多个根条目**（一次转存进来七八个目录），桥接会把它们一起分享。
- 迅雷 sso 约 12 小时过期，报「迅雷验证已过期」时去网盘管家界面重新登录迅雷账号。

```jsonc
"x": { "browser": { "min_interval_sec": 180, "max_interval_sec": 300 } }  // 两条之间随机隔 3~5 分钟
```

所有入库帖子的发布都不看时间，节奏统一由发帖间隔控制。


### `media` — 图片

| 字段 | 默认 | 说明 |
|---|---|---|
| `dir` | `"data/media"` | 相对 `runtime.data_root` 解析 |
| `max_images` | `4` | 每条微博最多带几张图（X 单帖上限 4） |
| `max_bytes` | `5242880` | 单图上限 5MB，超了自动压到 2560px / q88 |
| `timeout` | `30` | 下载超时秒数 |
| `user_agent` | Chrome UA | 下载用的 UA |
| `remove_watermark` | `true` | 裁掉底部微博水印带，见第八节 |

### `netdisk` — 网盘

| 字段 | 默认 | 说明 |
|---|---|---|
| `provider` | `"quark"` | 主网盘（仅夸克 CLI 模式用） |
| `quark_cli` | 占位串 | 夸克 CLI 的 `.cjs` 路径 |
| `active_account` | `"default"` | 默认用哪个夸克副本账号 |
| `quark_accounts[]` | 1 条 | 多账号副本列表：`id` / `alias` / `cli` / `target_dir_fid` / `enabled` / `shared` |
| `target_dir_fid` | 占位串 | 夸克转存目标目录的 fid |
| `share_url_type` | `1` | 生成的分享链接类型 |
| `share_expired_type` | `1` | 分享有效期（`1` = 永久） |
| `auto_transfer` | `true` | `false` = 只抓不发 |
| `require_quark` | `true` | 没有夸克链接的帖直接跳过 |
| `transfer_timeout` | `900` | 单次转存超时秒数 |
| `enabled` | 三盘 | 启用哪些网盘的自动转存 |
| `pk.enabled` | `true` | 启用网盘管家桥接。`false` 时回落夸克 CLI |
| `pk.python` | 占位串 | **Python 3.12 解释器路径**（网盘管家模式必填） |
| `pk.bridge` | `"tools/pk_bridge.py"` | 桥接脚本 |
| `pk.target_dir` | `"/你的转存目录"` | 转存到网盘的哪个目录 |
| `pk.acc_id` | 三盘全空 | 指定网盘管家里的账号 id，留空=当前账号 |
| `pk.share_period` | `0` | 分享有效期，`0` = 永久 |
| `pk.timeout` | `900` | 桥接调用超时秒数 |
| `publish_all_pans` | `true` | 一条帖同时挂所有成功转存的盘。`false` = 第一个成功就停（单盘） |

### `x` — 发帖

| 字段 | 默认 | 说明 |
|---|---|---|
| `mode` | `"browser"` | `browser` / `cookie` / `oauth1` |
| `cookie_mode.auth_token` / `ct0` / `bearer` | 空 | cookie 模式用；`bearer` 留空用内置公开 token |
| `oauth1_mode.*` | 空 | oauth1 模式的四项凭证 |
| `template` | `"{text}\n\n{links}\n{tags}"` | 文案模板，见下 |
| `tags` | `"资源分享,网盘"` | 话题，逗号分隔 |
| `max_weight` | `275` | 正文字数权重上限（X 的 280 留 5 余量） |
| `attach_images` | `true` | 是否带图 |
| `reply_link_when_long` | `true` | 正文被截断时，在自己帖子下回一条完整正文 |
| `browser.timeout` | `180` | 脚本多久没回执就判失败 |
| `browser.auto_post` | `false` | **总闸**。改 `true` 才会发帖 |
| `browser.min_interval_sec` | `180` | 两条之间最小间隔秒数（管理页「X 最小间隔」） |
| `browser.max_interval_sec` | `300` | 两条之间最大间隔秒数，`0` = 固定间隔（管理页「X 最大间隔」） |
| `browser.daily_max` | `10` | 每天最多发几条 |
| `pan_hints` | `{"quark": "…"}` | 按盘追加提示语，跟在链接后面 |

**模板占位符：**

| 占位符 | 内容 |
|---|---|
| `{text}` | 清洗后的微博正文（超权重自动截断加 `…`） |
| `{links}` | 网盘清单，每行 `📦 夸克：<url> 提取码：<code>` |
| `{share_url}` | 第一条分享链接（老模板兼容用） |
| `{passcode_line}` | 第一条的提取码行（老模板兼容用） |
| `{source_url}` | 微博原帖地址 |
| `{tags}` | 话题行 |

模板里没有 `{links}` 时，多出来的盘会自动追加到末尾，不会丢。

### `runtime` — 运行

| 字段 | 默认 | 说明 |
|---|---|---|
| `data_root` | `"D:/weibo-x-pipeline"` | **数据库/日志/图片的根目录**。留空=都在项目根下 |
| `db` | `"data/state.db"` | SQLite 状态库 |
| `log` | `"data/run.log"` | 运行日志 |
| `poll_interval` | `120` | 每轮间隔秒数，最小 60 |
| `jitter` | `10` | 每轮随机多加 0~N 秒，避免机器般精准的节奏 |
| `dry_run` | `false` | `true` = 不转存不发帖 |

`db` / `log` / `media.dir` 填相对路径时一律相对 `data_root` 解析，填绝对路径就按绝对值走。

### `webui` — 管理页

| 字段 | 默认 | 说明 |
|---|---|---|
| `host` | `"127.0.0.1"` | 只监听本机。**别改成 0.0.0.0** |
| `port` | `8791` | 管理页端口（油猴脚本里写死了 8791，改了要同步改脚本） |
| `password` | 空 | 预留字段，**当前代码未启用鉴权** —— 靠只绑 127.0.0.1 保证安全 |

### `share_watch` — 源分享更新监听

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 是否启用 |
| `interval_minutes` | `30` | 限频：距上次扫描满 N 分钟才真扫（心跳仍是 `poll_interval`） |
| `max_per_round` | `6` | 每轮扫几条链接。**注意：按 `updated_at` 倒序取，不是轮转**，调大才能全覆盖 |
| `depth` | `1` | 扫几层目录 |
| `max_items` | `300` | 单条分享最多列多少项 |
| `page_size` | `50` | 分页大小 |
| `throttle` | `1.0` | 每次请求间隔秒数 |
| `auto_apply` | `false` | 扫到更新后是否自动补转 + 重发分享。`false` = 只记事件，手动在管理页点「应用」 |

### 环境变量覆盖

不想把敏感值落盘时，用环境变量覆盖（`src/cfg.py`）：

```
WEIBO_UID / WEIBO_UIDS / WEIBO_COOKIE
X_AUTH_TOKEN / X_CT0
X_CONSUMER_KEY / X_CONSUMER_SECRET / X_ACCESS_TOKEN / X_ACCESS_SECRET
QUARK_CLI
PIPELINE_DRY_RUN
```

---

## 七、去重与轮询

**判定「新」看的是 mid，不是时间。** 每轮只翻第一页，置顶帖剔除，第一条非置顶就是「他最新发布的那条」；mid 在库里没有过就抓，跟它是 5 分钟前还是 3 小时前发的无关。博主几小时才发一条也照样抓得到。

置顶帖必须剔除：`statuses/mymblog` 返回的列表里置顶永远排最前面，但发布时间可能是几个月前。不剔除的话每一轮都会把它当成「最新一条」拉进来。

去重分两层：

1. **mid 去重** — `posts.mid` 是主键，见过的直接跳过
2. **内容指纹去重** — `posts.content_hash` = 正文去空白后的 sha1（纯图博退化成图片文件名哈希）。博主删帖重发、同一条被转成多个 mid、图片重新上传换了 pid，只要文案一样就判重

**改完配置不用重启**：`watch` 每轮开头重读 `config.json`，休眠期间每 10 秒看一次。改小间隔会立刻中断当前休眠。只有换 `runtime.db` 或 `media.dir` 才会重开连接。

历史被误杀的可以捞回来：

```bash
python run.py revive --minutes 240         # 预览最近 4 小时被误杀的
python run.py revive --minutes 240 --yes   # 真恢复成 new
```

---

## 八、图片与水印

**换尺寸段拿不到无水印图。** 同一张 pid 逐段拉下来比对，`large` / `original` / `mw2000` / `orj1080` / `woriginal` / `bmiddle` 六个尺寸段右下角**全都**带「微博 logo + @昵称」—— 博主开了水印开关时，服务端把它烧进了所有尺寸，URL 层没有干净版本。

`media.remove_watermark = true`（默认）时，`src/watermark.py` **把图片最下面那条水印带直接裁掉**：

- 裁掉高度 = `3.2%W + 1.4%W + 4px`（几何按**图宽**，实测 690~2000px 宽拟合）
- 先检测（框内高频边缘密度 + 成片近白行数 ≥ 3），检测不到就不裁
- 原图 `NN_xxx.jpg` 永远保留，成品另存 `NN_xxx_wm.jpg`，改了算法能重跑

试过像素级修补（上下镜像移植 / 纯色填充），在白底文字海报上会把正文毁掉或出现倒字乱码，所以最终选了裁剪：损失 4~7% 高度，换 100% 干净。实测 16 张图裁掉 35~96px，无残留。

> 图片**右上角**那个「空气微腐」不是微博水印，是出处在图里烧好的，任何 URL 段都拿不到干净版，不处理。

超过 5MB 的图自动压到 2560px / q88。视频不下载、不上传。

**可选：gallery-dl**（`tools/gdl.py`）比自研下载器多两件事 —— gif/livephoto 原生支持、archive 按 status_id 去重：

```bash
pip install gallery-dl
python tools/gdl.py --uid 7982893314 --range 1-20
python tools/gdl.py --status https://weibo.com/7982893314/RvFGnBkGI
python tools/gdl.py --uid 7982893314 --urls-only   # 只看 URL 不下载
```

它抓到的图同样带水印 —— 水印在像素里，工具层绕不过。

---

## 九、源分享更新监听

博主往**已经转存过的源分享**里加新文件时，自动发现并补转。

流程（`src/pkwatch.py`）：

1. 用网盘管家把分享的**整棵树**摊平拉回来（`share_inspect`，一层目录不用起一个进程）
2. 算指纹 = 所有 `路径|是否目录|大小|fid` 排序后 sha1
3. 跟上次快照比：指纹一样 → `unchanged`；变了 → `updated`，再用 `_diff()` 列出**新增 / 变更 / 移除**的具体文件；拉不到 → `dead`（失效）或 `auth`（要重新登录），这两类分开记，不会误判成博主删了
4. 写进 `share_snapshots` / `share_events` 两张表

`auto_apply: false`（默认）时**只记事件不补转**。要补转在管理页点「应用」，或把它改成 `true`（补转后自动重发分享）。

手动扫一次：

```bash
python run.py share-watch                                  # 本轮扫 20 条，只报告
python run.py share-watch --url https://pan.quark.cn/s/xxx # 只扫这一条
python run.py share-watch --apply                          # 检测到更新就补转 + 重发分享
python run.py share-watch --limit 66 --depth 2             # 扫全部 / 递归两层
```

**两个坑：**

- `max_per_round` 按 `updated_at DESC LIMIT N` 取，**不轮转** —— 永远只盯最近更新过的那几条。要全覆盖得把它调到链接总数
- 限频时间戳写在库里，web 和 watch 两个进程共用；在管理页手动扫一次会把时间戳重置，后台那次顺延

---

## 十、管理页

```bash
python run.py web              # http://127.0.0.1:8791
python run.py web --port 9000  # 换端口（记得同步改油猴脚本里的 API 地址）
```

四个页签：Cookie 池 `#pool`、网盘账号 `#netdisk`、转存试跑 `#transfer`、抓取与基础配置 `#config`。只监听本机。

**Cookie 池状态机**（`src/cookiepool.py`）：

| 状态 | 含义 | 自动转回 |
|---|---|---|
| `active` | 可调度 | — |
| `cooldown` | 刚失败，退避冷却 | 60s / 5min / 30min 三档，到点自动回 active |
| `invalid` | 连续失效 3 次 | 需人工「复活」，或换新 Cookie 后自动回 active |

轮换取 `last_used` 最小的（最久没用），天然均摊。一次抓取撞到风控会换下一个号重试同一请求，最多换 3 次。

> 「微博账号」那一列读的是**这条 Cookie 实际登录的昵称**（"我是以谁的身份在抓"），不是"我在抓谁"—— 被监控的账号在 `#config` → 「新增监控账号」里配。
>
> 两者相同时（表格标 `同号自读·无替补`）是可用配置：以目标号自己的身份读自己的时间线，风控概率最低。代价是**没有替补**，这个号掉线整条流水线当场断。

**夸克授权是阻塞式的**：`login` 会起本地授权服务并打开浏览器，阻塞到用户点确认为止。所以接口不同步等 —— `POST /api/netdisk/quark/login` 立刻返回 `{pending:true}`，前端每 3 秒轮询 `GET /api/quark/accounts/<id>/login-job`。手上有授权码时走 `login --token <code>` 同步返回。

---

## 十一、命令行

| 命令 | 说明 |
|---|---|
| `python run.py fetch --pages 2 --limit 8` | 只抓取并打印解析结果，验证 Cookie |
| `python run.py dry` | 跑一轮但跳过转存和发帖 |
| `python run.py once --limit 5` | 正式处理最多 5 条 |
| `python run.py watch` | 常驻，间隔取 `runtime.poll_interval` ± 抖动 |
| `python run.py web` | 起管理页 |
| `python run.py test-x --text "hello"` | 测 X 发帖（可加 `--image 路径`） |
| `python run.py test-quark "https://pan.quark.cn/s/xxx" --code abcd` | 单独测夸克转存 |
| `python run.py test-netdisk "https://pan.baidu.com/s/1xxx" --code abcd` | 按域名自动选网盘转存 |
| `python run.py netdisk-status` | 网盘配置与授权状态 |
| `python run.py share-watch` | 手动扫一次源分享更新 |
| `python run.py share-watch --url <链接> --apply` | 只扫一条，检测到更新就补转 + 重发分享 |
| `python run.py share-watch --limit 20 --depth 2` | 本轮扫几条 / 递归几层（默认取配置） |
| `python run.py pool list\|add\|test\|revive` | Cookie 池管理 |
| `python run.py uid list\|add\|del` | 监控账号管理 |
| `python run.py revive --minutes 240 [--yes]` | 捞回被误杀的历史帖 |
| `python run.py stats` | 看状态分布与最近失败原因 |
| `python run.py selftest` | 离线自测（水印、链接、权重、池子、网盘调度） |

---

## 十二、后台常驻

Windows 推荐**双击 `start_all.cmd`**（起 web + watch），不要直接 `python run.py watch`：

- 用 `pythonw.exe` + WMI `Win32_Process.Create` 起进程，**零控制台窗口**，父进程是 `WmiPrvSE.exe`
- 从终端派生的进程挂在那个 shell 的 Job 上，shell 一退就被整组回收，现象是浏览器 `ERR_CONNECTION_REFUSED` 而日志停在某一刻。由 WMI 起的进程不在任何会话 Job 里，关窗口、断会话都不会死
- 幂等：`run.py web` / `run.py watch` 已在跑就不再起第二份（两个 watch 会重复抓取、重复转存）
- `stop_all.cmd` 按命令行精确匹配杀，不碰其它 python 进程

起不来 / 起来又断的排查顺序：先 `stop_all.cmd` 再 `start_all.cmd`。

Linux/macOS：

```bash
nohup python run.py watch > /dev/null 2>&1 &
# 或 systemd / cron
*/10 * * * * cd /path/to/weibo-x-pipeline && python run.py once >> data/cron.log 2>&1
```

---

## 十三、数据落点

`runtime.data_root` 决定库、日志、图片全放哪，默认 `D:/weibo-x-pipeline`：

```
D:\weibo-x-pipeline\
├── cookies.txt                       gallery-dl 用的 Netscape cookie（从 config 生成）
└── data\
    ├── state.db                      微博帖 / 网盘链接 / Cookie 池 / 发帖队列
    ├── run.log                       运行日志
    ├── media\<mid>\01_xxx.jpg         下载的原图（带水印，永远保留）
    ├── media\<mid>\01_xxx_wm.jpg      裁掉水印后的成品（发给 X 的就是这个）
    └── gdl\<nn>_xxx.jpg              gallery-dl 抓的图
```

项目目录里只剩代码和配置，跑完不会往 C 盘写图片或数据库。

---

## 十四、状态与排错

所有状态在 `data/state.db`：

```sql
SELECT mid, status, attempts, error FROM posts ORDER BY updated_at DESC LIMIT 20;
SELECT mid, provider, url, transfer_url, status, msg FROM netdisk_links;
SELECT id, mid, status, result_url, error FROM x_jobs ORDER BY id DESC LIMIT 20;
```

**`posts.status`**：`new` 待处理 / `skipped` 无网盘链接 / `fetched` 仅抓取（`x.enabled=false` 时链接已入库、不转存不发帖） / `transferred` 仅转存（dry-run）/ `posted` 已发 / `failed` 失败 / `expired` 旧版时间闸留下的状态（现在也当待处理补发）

失败自动重试，`attempts` 到 3 停止。改完原因后复活：

```sql
UPDATE posts SET attempts=0, status='failed' WHERE mid='...';
```

**常见错误：**

| 现象 | 原因 | 处理 |
|---|---|---|
| 微博 `432` / `ok:-100` | Cookie 失效 | 换 `weibo.cookie`，或管理页加新 Cookie |
| X `429` | 限流 | 日志会算出需要等待的秒数；调大 `min_interval_sec` |
| X 队列任务一直 pending | 油猴脚本没在线 | 见下方「任务 pending 却不发」排查顺序 |
| 夸克 `-2101` | 分享链接格式不对或被取消 | 检查源链接 |
| 夸克转存失败 `code` 非 0 | 换号期间未授权 | 管理页 `#netdisk` 重新登录 |
| 百度「转存文件数超限」 | 非会员有转存文件数上限 | 换会员号，或只用夸克 |
| 迅雷登录失败 | SSO 过期 | 在网盘管家界面重新扫码 |
| 网盘管家报找不到 3.12 | `pk.python` 没配 | 装 Python 3.12 并填绝对路径 |
| 浏览器 `ERR_CONNECTION_REFUSED` | 后台进程被 shell 回收 | `stop_all.cmd` → `start_all.cmd` |
| 帖子里的夸克链接点开显示「该链接暂时无法访问」 | **夸克对 X App 内置浏览器 UA 有风控** | 不是链接失效。用浏览器打开就正常；`x.pan_hints` 会自动加提示语 |

> 夸克链接「失效」这条实测过：15 条分享匿名调接口全部 `audit_status=4` 审核通过、`status=1`、`violation_cnt=0`、永久有效；PC / Safari / Android Chrome UA 渲染都正常，**只有 `Twitter for iPhone` UA 被拦**。`?entry=ucpro`、结尾加 `/`、`quark.cn/s/xxx` 三种写法都绕不开。

### 任务 pending 却不发：排查顺序

服务端只把任务备好放进 `x_jobs`，**真正点 Post 的是 x.com 页面里的油猴脚本**。队列一直 pending 时按这个顺序查，每步都能定位一个独立故障：

1. **脚本有没有心跳**：`curl -s http://127.0.0.1:8791/api/xq/stats`，看 `beat_age`。持续增长的秒数 = 脚本没在轮询；脚本正常时每 5 秒会跳一次（`beat_age` 一直是 0~5）。
   - 注意：直接调 `/api/xq/next` 也会记一次心跳，会造假象。要看"自己会不会跳"，得隔 10 秒看两次。
2. **x.com 标签页开没开 / 页面是不是错误页**：`ERR_CONNECTION_TIMED_OUT` 时脚本无法加载。国内网络要确认代理（本项目用 `127.0.0.1:7897`），必要时开系统代理。
3. **油猴脚本是不是被禁用了**：打开 Tampermonkey 面板，找「Weibo→X 自动发帖（本地队列桥）」，开关必须是**彩色**。灰色就是禁用的——即使代码在、页面也开着，脚本也不会执行。
   - 被禁用时：关掉 Chrome → `python tools/enable_x_script.py`（改油猴 LevelDB 里的 `enabled` 并重算 CRC，自动备份）→ 重开 Chrome 加载 `x.com/home`。
4. **确认脚本文件在安装源上**：脚本 fileURL 是 `http://127.0.0.1:8792/tools/x_autopost.user.js`，油猴更新检查会访问它。起服务：`python -m http.server 8792 --bind 127.0.0.1`（脚本代码本身存在油猴库里，8792 不在线一般不影响执行，只影响更新检查）。

本次实战（2026-12-13）就是第 3 条：脚本在油猴里但开关是灰的，队列堆着不发。启用后脚本立刻恢复心跳、任务从 pending 变 done，推文链接写回 `x_jobs.result_url`。

---

## 十五、贴吧投喂（可选，本地不转存）

### 先关掉 X 那条线（只抓不发）

```json
"x": { "enabled": false }
```

`x.enabled=false` 时整条 X 线停用，但抓取照跑：

- `posts.status` 走到 `fetched` 就收工 —— 链接写进 `netdisk_links`，不转存、不配图、不组文案、不入 `x_jobs`
- `/api/xq/next` 直接回 `hold: X 发帖已停用（x.enabled=false）`，优先级高于 `auto_post`：即使界面点「开始任务」把 auto_post 重新打开，堆着的 pending 也一条都派不出去
- 抓取窗口、指纹去重、Cookie 池、汇总帖展开全部保持原样

改完要重启才生效（`stop_all.cmd` → `start_all.cmd`）。想让 X 恢复：删掉这一行或改回 `true`。

想同时发贴吧时，不用自己转存网盘 —— 直接把抓到的**原始链接**扔给「阿楠贴吧工作台」，
转存 / 换链 / AI 改写 / 发帖全由它做。本地只负责把内容递过去。

**前提**：工作台在跑（`AnanTieba.exe`，`127.0.0.1:8899` 在监听），界面里已导入贴吧 cookie。

```bash
# 看会投什么（不 prepare 不发布，纯读库）
python tools/tieba_bridge.py --plan

# 真发 5 条试试
python tools/tieba_bridge.py --limit 5 --publish --yes

# 全量（71 条）—— 工作台按 5~8 分钟一条排，跑完要小半天
python tools/tieba_bridge.py --publish --yes --batch-size 5
```

**常驻模式（推荐）**: 抓取照常跑，投喂进程每 5 分钟扫一次库，有新百度条目就送过去。

```
start_tieba.cmd      启动（只投基线之后新抓到的，不碰存量）
stop_tieba.cmd       停止（读 data/tieba_feed.pid，不按窗口标题瞎猜）
```

日志在 `data/tieba_feed.log`。要连存量一起补投，加 `--backfill`。

**基线落盘在 `data/tieba_baseline`**（内容是已投到的 `netdisk_links.id`）。不放内存里，是因为
watch 进程一重启、或者机器重启，内存基线就从"当前最大 id"重新算 —— 停机期间抓到的条目全部
被当成存量，永久漏投。重置基线用 `python tools/tieba_bridge.py --watch 300 --reset-baseline`。

启动走 `tools/launch_tieba.py` 而不是 `start ... >> log`：cmd 的 start 会吞掉子进程输出
（日志常年 0 字节），而 PowerShell 的 `Start-Process -RedirectStandardOutput` 在本机会崩
（环境变量 `HTTPS_PROXY` / `https_proxy` 大小写冲突）。launcher 用 `subprocess` +
`DETACHED_PROCESS`，父子脱钩、stdout 直接绑文件。

**发帖记录怎么存（三层，丢不掉）**

发出去的帖子找不回 tid，所以记录按三层落盘，任何一层坏了都能重建：

| 文件 | 作用 | 写时机 |
|---|---|---|
| `data/tieba_posted.json` | 主台账，一个 `netdisk_links.id` 一条，用来判重 | 发帖**前**记 `pending`，拿到回执立刻改 `published`，每轮轮询都落盘 |
| `data/tieba_posted.json.bak` | 上一版主台账 | 每次覆盖前自动复制 |
| `data/tieba_posted_history.jsonl` | 每次变更存一整份快照，只增不改 | 每次 `save_ledger` |
| `data/tieba_published.jsonl` | 全量发帖流水，一行一帖 | 每发出一条追加一行，按 `post_url` 去重 |

为什么分两层台账：同一部剧工作台可能换标题发多篇（实测《白昼与你》发了 9 篇），
一个 id 存不下。主台账只留最新一条做判重，全部帖子进 `tieba_published.jsonl`，一条不丢。

写入一律 `写 .tmp → fsync → os.replace`，断电不会留半个文件。

```bash
# 看台账现状
python tools/tieba_bridge.py --show-ledger

# 台账丢了 / 上次轮询被打断 → 从工作台自己的 published_posts.json 反查补录
python tools/tieba_bridge.py --rebuild-ledger
```

`--rebuild-ledger` 按 `tid` / `post_url` 精确匹配，再用 `own_pan_url` / `core_name` 兜底，
顺手校准时间戳（本地手写的 `at` 可能是错的，工作台的 `published_at` 才是准的），
并把重复抓取导致的一帖多 id 标成 `dup_of` 合并计数。它是幂等的，跑几次结果一样。

**状态字段**：`pending`（已交工作台等回执）/ `published` / `failed`（可重试）/
`unknown`（工作台没回执，需人工核验）。判重规则是：只有 `failed` 且没有 `post_url` 的才允许重发，
`pending` / `unknown` 一律跳过 —— 宁可漏一条，不重复发（重复发会被吧务当刷屏）。

**它做了什么**

```
state.db(netdisk_links)  ──►  /api/parse_text          原文拼块，它自己剔掉非百度
     ↑ 只读，不改库            /api/pipeline/prepare     do_transfer=True：转存 + 换链 + AI 改写
                                /api/publish/batch/start  批量发帖
                                /api/publish/batch/status 轮询结果，回填台账
```

**几个已踩过的坑**

- `/api/config` 的 `cookie` 在**顶层**，`config` 这个键本身是 `null`。按 `resp["config"]["cookie"]` 取会拿到空。
- 轮询字段是 `completed` / `succeeded` / `failed`，不是 `done`；`results[].item` 才是完整条目，标题在 `item.publish_title` 里。
- `--interval-min` 传小于工作台配置的 `publish_interval_min`（默认 300）会被它抬回去，脚本会打印实际生效值。
- **干跑也会真转存** —— 只要进了 `prepare` 就占工作台的盘和额度。想零消耗只能用 `--plan`。
- 台账 `data/tieba_posted.json` 按 `netdisk_links.id` 去重，重跑不会重复发。Redis 里的老帖子要补录，手写这个文件即可。
- 标题优先取 `save_fid` 的书名号，其次取微博原文的书名号，再次取原文最长一行。抓取时被截成 `1214`、`可怜的` 这种目录名，靠后两级补回来。

---

## 十六、已知边界

- 自动转存走网盘管家适配器（夸克 / 百度 / 迅雷），未启用 `netdisk.pk` 时回落夸克 CLI
- 百度非会员有转存文件数上限；迅雷 SSO 过期需在网盘管家界面重新扫码
- 图片右上角的出处水印（不是微博水印）拿不到干净版，不处理
- 视频不下载、不上传 X（原帖视频只保留原帖地址）
- 微博评论区只抓热门评论前 N 页，网盘链接藏在转发链深处的情况抓不全
- `tools/gdl.py` 依赖 `gallery-dl`，不装不影响主链路
- 管理页是 Flask 自带的开发服务器，只绑 127.0.0.1，**别往外网暴露**（`webui.password` 当前未启用鉴权）
- `share_watch.max_per_round` 不轮转，只盯最近更新的几条

---

## 目录结构

```
weibo-x-pipeline/
├── config.example.json   配置模板（脱敏，复制成 config.json 再填）
├── config.json           本地配置 —— 已在 .gitignore
├── run.py                命令行入口
├── requirements.txt
├── start_all.cmd         双击起 web + watch（pythonw + WMI，零窗口）
├── start_web.cmd / start_watch.cmd / start_bg.cmd / stop_all.cmd
├── start_tieba.cmd       贴吧投喂常驻（只投新抓到的，见「十五、贴吧投喂」）
├── stop_tieba.cmd        按 pid 文件停掉投喂进程
├── tools/
│   ├── start_bg.ps1      后台启动（WMI Win32_Process.Create，脱离终端 Job）
│   ├── stop_bg.ps1       按命令行匹配停掉 web / watch
│   ├── tieba_bridge.py   投喂贴吧工作台：parse_text → prepare(转存换链改写) → batch/start，本地不转存
│   ├── launch_tieba.py   脱终端启动投喂（subprocess + DETACHED_PROCESS，输出直写日志）
│   ├── x_autopost.user.js  Tampermonkey 脚本：x.com 页面内发帖（browser 模式）
│   ├── pk_extract.py     从网盘管家 EXE 抽出适配模块到 vendor/pankeeper/
│   ├── pk_bridge.py      Python 3.12 常驻 JSON Lines 桥接进程
│   ├── gdl.py            gallery-dl 封装（gif/livephoto + archive 去重）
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
    ├── media.py          图片下载 + 去水印 + X 尺寸压缩
    ├── watermark.py      水印检测 + 裁掉底部水印带
    ├── linkx.py          10 家网盘链接 + 提取码提取、t.cn 短链展开
    ├── netdisk.py        网盘调度：域名判定 + 网盘管家适配器 / 夸克 CLI 回落
    ├── quark.py          夸克 CLI 封装：转存 → 定位 FID → 生成自己的分享链接
    ├── pk.py             网盘管家桥接客户端（主进程 → 3.12 子进程）
    ├── pkwatch.py        源分享更新监听（整树快照 + 指纹差集 + 增量补转）
    ├── sharewatch.py     夸克 CLI 版更新监听（pk 未启用时的回落）
    ├── compose.py        X 文案组装（280 权重制截断 + 多网盘清单）
    ├── xqueue.py         X 发帖任务队列（SQLite，claim 原子化 + 节流）
    ├── xbrowser.py       browser 模式发帖器（入队，等油猴脚本领）
    ├── xpost.py          X 发帖：cookie / oauth1 / browser 三通道
    └── pipeline.py       串流程
```

---

## 安全须知

- `config.json` 含真实 Cookie / 凭证，**已在 `.gitignore`**，不要提交
- `vendor/pankeeper/` 是从商业软件抽出的字节码，不适合进公开仓库，已 gitignore
- 管理页无鉴权，只绑 `127.0.0.1`；`webui.password` 字段当前未生效
- 发帖前确认 `x.browser` 的三层闸门（总闸 / 最小间隔 / 每日上限）都符合你的预期
