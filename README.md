# DanmakuRepo

**无人值守的直播归档系统。** 自动发现开播 → 录制 → 把弹幕烧进视频 → 上传网盘 →
定时清理源文件。7×24 跑着，不需要人盯。

> 🤖 **AI 接手 / 换机器 / 交接维护：先读 [`HANDOVER.md`](HANDOVER.md)** ——
> 30 秒了解项目在干什么、现在什么状态、哪些事不能做、出事查哪。
> 完整历史与全部踩坑在 [`docs/maintainer-log.md`](docs/maintainer-log.md)。

- 实盘规模：**51 个主播**同时监控（抖音为主），7×24 长期稳定运行
- 一场直播全程无人工：开播自动录、下播自动渲染、自动上传、24 小时后自动删源
- 崩溃能自愈：开机自启、跨会话迁移、优雅停止、启动对账、孤儿分段接管
- 录制期与渲染期双体检：坏流、中途换清晰度档自动切断重录；seek 假阳性整片顺序解码复核；radio 语音线路自动跳过
- 现代暗色 **WebUI 控制中心**：概况 KPI 指标条、SSE 实时控制台、事件分类筛选、手机端自适应卡片、Tailscale HTTPS、`Open_WebUI.bat` 动态入口
- 共享平台协调器与缓存优化：51 路共享 HTTP 连接池 + 令牌桶限速 + 房间快照复用（空闲内存降至 **~80 MB**）、`FFprobe` 元数据缓存、流式早期退出体检
- 有 **920+ 个单元测试**兜底

> **第一次用？就三步：**
> 1. 双击 **`Setup.bat`** —— 装环境（Python 虚拟环境、依赖、ffmpeg、rclone）
> 2. 双击 **`Start_DMR.bat`** —— 开始录制
> 3. 出任何问题双击 **`Doctor.bat`** —— 一键体检，直接告诉你哪里坏了、怎么修
>
> 三个脚本都在项目根目录，**放哪个盘都能跑**，不依赖特定路径。
>
> **Linux / macOS 用户**：改用 `./setup.sh` → `./start.sh`。
> 核心录制/渲染/上传能跑，但三层自启、桌面快捷方式这些 Windows 专属功能没有。
> 详见 [`docs/跨平台.md`](docs/跨平台.md)（含还差哪些、大约多少工作量）。

> **如果你是要接手这个项目的人或 AI**：这份 README 本身就是完整的交接文档，
> 读完就能动手。跑起来之后的坑、出事了怎么救、为什么代码长成这样，都在下面。
> 不需要看别的仓库、也不需要问原作者。

---

## 目录

1. [名称与三个必知约定](#一名称与三个必知约定)
2. [它做什么](#二它做什么)
3. [架构与目录](#三架构与目录)
4. [从零跑起来](#四从零跑起来)
5. [日常操作](#五日常操作)
6. [必须知道的十一个坑](#六必须知道的十一个坑)
7. [出事了怎么办](#七出事了怎么办)
8. [运维工具](#八运维工具)
9. [测试与改动纪律](#九测试与改动纪律)
10. [已知未修问题](#十已知未修问题)
11. [历史：为什么是现在这样](#十一历史为什么是现在这样)

---

## 〇、项目文件地图（AI / 新人先看这张）

> 目的：一眼分清**什么是活的、什么是历史记录**。历史文件不是垃圾，
> 它们记录了**实测结论和踩过的坑**，是本项目最贵的资产之一。

| 位置 | 是什么 | 优先级 |
|---|---|---|
| **`HANDOVER.md`** | **交接入口**：状态快照、架构地图、14 条铁律、坑速查表、待办、命令速查 | 🔴 先读这个 |
| **`AGENTS.md`** | 给 AI 工具的入口约定（Codex/Cursor/Claude Code 会自动读） | 🔴 AI 先读这个 |
| `main.py` + `DMR/` | **全部运行时代码**（代码自带逻辑，看这里就够） | 🔴 |
| `configs/` | 45 个任务配置 + `global.yml`（**不入 git**） | 🔴 运行时读 |
| `tools/`（58 个） | 运维工具，按用途分组，索引在 `tools/README.md` | 🟡 遇到具体事时用 |
| `unit_tests/` | 920+ 个单元测试，改代码后必跑 | 🟡 |
| `docs/maintainer-log.md` | **完整历史 + 全部踩坑**（按时间，最新在末尾） | 🟡 改代码前翻 |
| `docs/project_state.md` | 当前设计与取舍 | 🟡 |
| `docs/archive/`（11 份） | **实测记录 / 事故复盘 / 规范**，有索引 `archive/README.md` | 🟢 需要考古时看 |
| `docs/排查记录-*.md`、`docs/跨平台.md`、`docs/installation.md`、`docs/usage.md` | 单项专题 | 🟢 按需 |
| `logs/`、`直播回放/`、`.temp/` | 运行时产物（**不入 git**） | ⚪ 不用管 |
| `git log`（119 个提交） | **每一处改动的来龙去脉**，`git log --stat` 就是完整变更史 | 🟡 |

**已刻意删除的东西**（2026-11-02 / 11-03 两轮清理，git 里都能找回）：
一次性诊断脚本 96 个、CD2 方案相关 7 个、旧版 README 副本与旧交接文档 13 份。
清单和原因写在 `tools/README.md` 与 `docs/maintainer-log.md`。

---

## 一、名称与三个必知约定

**DanmakuRepo** = Danmaku Media Repo（弹幕媒体归档库），缩写 **DMR**。

因为缩写恰好是 DMR，所以下面这些标识符**全部沿用 DMR，不是历史遗留错误**：

| 标识符 | 实际值 | 说明 |
|---|---|---|
| 代码包名 | `DMR/` | `from DMR.Config import Config` |
| 配置键 | `dmr_engine_args` | `global.yml` 顶层键 |
| 日志文件 | `logs/DMR-YYYYMMDD.log` | 每天一个 |
| 任务配置 | `configs/DMR-<主播名>.yml` | **`DMR-` 前缀是识别标记**，去掉就不被当成任务 |
| 桌面/根目录脚本 | `DMR-*.bat`、`Start_DMR.bat` | |
| 计划任务 | `DMR_Boot` / `DMR_SessionWatch` / `DMR_Desktop` | |

**项目目录在 `F:\DanmakuRepo`**（2026-11-02 从 `F:\DanmakuRender_AutoUp` 改名）。

**但代码不依赖这个路径** —— 所有工具用 `_PROJECT_ROOT = dirname(dirname(__file__))`
自动识别自己所在的仓库根，shell 脚本用 `%~dp0`，计划任务在安装时按实际路径生成。
**克隆到任何目录都能直接跑**，不用改任何东西。

---

## 二、它做什么

```
45 个主播轮询（默认 60 秒一次）
   ↓ 检测到开播
ffmpeg 拉流录制 → ts 分段（默认每小时一段）
   ↓ 下播
渲染弹幕版 → 把 .ass 字幕烧进 mp4
   ↓
上传网盘（rclone → CloudDrive2 挂载的百度网盘）
   ↓ 默认 24 小时后
删除源视频 + 源弹幕；弹幕版永久保留
```

| 能力 | 实现要点 |
|---|---|
| **多平台录制** | 抖音（主力）、B站、虎牙、斗鱼；引擎支持 ffmpeg / streamlink / streamgears |
| **弹幕采集** | WebSocket 长连接，落 `.ass` 字幕；支持过滤（类型/关键词/用户/长度） |
| **弹幕渲染** | 逐条烧进视频，可配字体/字号/透明度/描边/停留时长；**含字形安全清洗**（见坑 9） |
| **上传** | rclone，失败 5 次重试 + 冷却；可配规则**跳过**横屏/高码率视频 |
| **延迟清理** | 上传完成后延迟删源（默认 24h），弹幕版永不删；待删清单持久化，重启不丢 |
| **状态持久化** | SQLite 记录每个分段的录/渲/传/清状态，重启后自动续跑，不重复投稿 |
| **无人值守** | 三层自启、跨会话迁移、优雅停止、启动对账（补渲染/补上传/补清理/接管孤儿） |
| **可观测** | 30 分钟心跳、状态面板、上传前时长校验、失败任务队列 |

**配置哲学**：所有任务配置只写 `url` + `output_dir`，其余全部继承
`configs/global.yml`。这是 45 个任务能压到 22 行的原因 ——
**任务文件里没写的键，都会从全局继承**。改全局等于改所有任务。

---

## 三、架构与目录

```
Setup.bat                首次安装 / 环境修复（幂等，随时可重跑）
Start_DMR.bat            启动（守护循环，崩溃自动重拉）
Restart_DMR.bat          一键重启（优雅停止 + 重新拉起 + 验证）
Stop_DMR.bat             优雅停止（ffmpeg 写完当前段并改名）
Open_WebUI.bat           动态探测端口与 Tailscale 域名并打开 WebUI（桌面有「DMR-打开WebUI」）
Start_IdleRestart.bat    等录制全停后自动重启（改完代码又不想截断录制时用）
Doctor.bat               一键体检
_env.bat                 所有 bat 共用：解析 Python 解释器 + 补全 PATH
tools/                   60 个运维工具，默认预览、加 --apply 才动手
unit_tests/              920+ 个单元测试
configs/                 DMR-*.yml 任务配置；temp/ 是停用归档区
logs/                    DMR-*.log 日志 + dmr_state.db 状态库
直播回放/原视频/<主播>/  源视频 + .ass（上传后按 24h 延迟队列删）
直播回放/弹幕版/<主播>/  渲染成品（永久留本地，不上传也不删）

DMR/
  ├── paths.py           **所有路径的唯一来源**（根目录 / tools / logs / 快照…）
  ├── maintenance.py     周期性维护：日志轮转 / 磁盘水位 / SQLite WAL checkpoint / 每日体检 / 索引页
  ├── crashdump.py       崩溃现场快照（主线程、子线程、C 层崩溃）
  ├── notify.py          开播通知（Server酱³，重启通知附带 WebUI 地址）
  ├── __init__.py        DanmakuRepo 主类：装配组件、启动对账（reconciler）
  ├── engine.py          插件式引擎：cleaner / downloader / render / uploader / webservice
  ├── Config/            配置合并（default.yml ← global.yml ← 任务 yml），瞬态锁容错
  ├── Downloader/        录制；resguard.py 录制期守护（坏流 / 换清晰度档切段，可取消）
  │   └── Danmaku/       持久缓冲 AssWriter + glyphs.py 字形清洗 + 礼物连击聚合
  ├── LiveAPI/           各平台取流与弹幕连接；coordinator.py 共享连接池/令牌桶/快照缓存
  ├── Render/            dmrender.py：QSV 硬编优先、帧率跳重试、软编清 hwaccel_args
  ├── Uploader/          rclone 上传（非 BMP 字符清洗、动态防挂死超时、失败去重）
  ├── Cleaner/           延迟清理 + 待删清单（fsync）+ 弹幕版文件名/目录双硬保护
  ├── WebService/        暗色无渐变控制中心（KPI 指标条 / SSE 实时控制台 / metrics.py / console_tail.py）
  ├── state/             SQLite WAL 状态库（自动截断）+ 启动对账
  ├── utils/toolsmgr.py  外部工具定位（ffmpeg / rclone / biliup，不锁版本）
  ├── utils/ffprobe.py   ffprobe 元数据缓存（按 abspath + size + mtime_ns）
  ├── utils/tssps.py     增量解析 TS 里的 H.264 SPS（识别换清晰度档）
  ├── utils/mediahealth.py 流式早期退出解码体检（动态分辨率宏块阈值）
  ├── utils/werkzeuglog.py 第三方库日志接入与 4xx 聚合
  └── Task/liveevents.py 事件中枢：开播/下播/渲染/上传/清理判定与内存回收
```

**三个最重要的路径**：

| 路径 | 是什么 |
|---|---|
| `configs/global.yml` | 全局配置（**不在 git 里**，含个人化参数）。改动**必须重启**才生效 |
| `logs/dmr_state.db` | 状态库。哪些分段录完/渲完/传完/清完。重启不丢，也是续跑依据 |
| `直播回放/原视频/<主播>/` | 源视频 + .ass（上传后按 24h 延迟队列删） |
| `直播回放/弹幕版/<主播>/` | 渲染成品，**永久留本地**（命中跳过上传规则的分段也留，只是不传云） |

**关于路径的硬规则**：新代码不许写死盘符，也不许用 `./xxx` 这种依赖当前工作
目录的写法。一律 `from DMR.paths import p, ROOT`。
`paths.py` 里还有一个 `enter_root()`，入口脚本早期调一次就够。

---

## 四、从零跑起来

### 一句话版本

下载代码 → 双击 **`Setup.bat`** → 双击 **`Start_DMR.bat`**。

`Setup.bat` 依次处理：找 Python → 建 `.venv` → 装依赖 → 找/下载
ffmpeg、rclone → 生成 `configs/global.yml` →（可选）建桌面快捷方式和开机任务。
每一步都幂等，**环境坏了随时再跑一遍**就是修复。

### 依赖：不锁版本

| 依赖 | 要求 | 缺了会怎样 |
|---|---|---|
| Python | **3.9 以上都能跑**（推荐 3.11+，开发机 3.11.9） | 没有就无法启动 |
| ffmpeg / ffprobe | 任意较新版本 | **硬依赖**，缺了录不了 |
| rclone | 任意较新版本 | 只影响网盘上传 |
| biliup | 可选 | 只有 B 站上传才需要 |
| CloudDrive2 | 可选 | 把网盘挂成盘符给 rclone 用 |

**为什么不写死版本号**：上游哪天停止维护某个版本，用户装新的照样能跑。
代码只验证「这个 exe 能不能执行」，**不解析版本号**。

**工具放哪都能被找到**，查找顺序：

1. 环境变量 `DMR_FFMPEG` / `DMR_RCLONE` / `DMR_BILIUP`（写完整路径）
2. 项目 `tools\` 目录
3. 系统 PATH
4. **注册表里的最新 PATH** —— 进程环境的 PATH 是启动那一刻的快照，
   用户刚装完工具时它还是旧的，只查进程 PATH 会误报"没装"
5. `C:\Program Files\...`、`C:\User Program Files\...` 下名字带工具名的目录

手动装也行：`winget install ffmpeg` / `winget install rclone`，
或者把 exe 直接丢进 `tools\`。

### 路径：放哪个盘都行

项目里**没有任何写死的盘符**。所有路径都从 `DMR/paths.py` 的 `ROOT` 派生
（= 该文件所在包的上一级），所以克隆到 `D:\工具\DMR` 也能直接跑。
启动脚本全部用 `%~dp0`，不再有 `F:` 开头的切盘命令。

要换数据位置就设环境变量：

| 变量 | 作用 | 默认 |
|---|---|---|
| `DMR_DATA_ROOT` | 录制数据根目录 | 项目根 |
| `DMR_SNAPSHOT_DIR` | 配置快照目录 | `<项目>\backups\配置快照` |
| `DMR_BACKUP_DIR` | 大件备份目录 | `<项目>\backups` |

> 旧版本的配置快照写在 `F:\_DMR配置快照`（项目外）。第一次运行新版时，
> 如果新位置为空、旧位置存在，会**自动复制**一份过来（只复制，不删原件）。

### 启动

```bat
Start_DMR.bat          :: 守护循环，进程退出后 10 秒自动重拉（有窗口）
```

所有启动脚本都通过 `_env.bat` 解析解释器，顺序是
`.venv` → 项目内 `python\` → `py -3` → PATH 里的 `python`。
所以**没跑过 Setup.bat 但机器上已有 Python** 时，直接双击也能起。

### 桌面快捷方式

```bat
python tools\install_desktop_links.py        :: 建 7 个常用入口
python tools\install_desktop_links.py --all  :: 再加"推送全部"（共 8 个）
```

生成的是**真正的 .lnk**，指向项目里的 bat。项目挪了位置只要重跑一次。
桌面上那些旧的 .bat 副本会被移到 `backups\desktop-shortcuts-<日期>\`（不是删除）。
**用户自己的 yml 模板（`DMR-某某.yml`）永远不动。**

> `Setup.bat` 跑到最后会**问一次**「要在桌面创建快捷方式吗？」，
> 回车（默认 Yes）就会自动建这 7 个；第 8 个「推送全部」只在 `--all` 时建。

### 手机上加主播：Web 控制台

**这是本项目最省事的一个功能** —— 在外面用手机刷到直播，直接加任务，不用回家开电脑。

WebUI 默认**不启用**（安全考虑：包内自带的默认值是 `127.0.0.1` + `admin/admin`，
绑出去等于把配置编辑/删除权限给整个局域网）。要开启，改 `configs/global.yml` 三处：

```yaml
dmr_engine_args:
  # ① 把 webservice 加进去 —— 光设 web_api: True 没用，
  #    插件不在这个列表里就根本不会实例化，5000 端口从不监听
  enabled_plugins: ['cleaner', 'downloader', 'render', 'uploader', 'webservice']

webservice_kernel_args:
  web_api: True
  port: 5000
  # ② 想用手机/别的机器访问必须是 0.0.0.0（或本机具体网卡 IP）
  host: '0.0.0.0'
  force_login: True
  username: 'admin'
  # ③ 必须是强口令。留在 admin/password 时程序会**强制收窄回 127.0.0.1**，
  #    日志里会留一条 WARNING —— 这是保护，不是 bug
  password: '<自己设一个>'
```

改完**重启一次**（WebUI 只在插件启动时创建，不热加载）：

```bat
Restart_DMR.bat
```

然后在浏览器打开 `http://<本机IP>:5000`，用上面配的用户名/口令登录。

**开启后包含 6 个页面**（现代暗色扁平控制中心，手机端自适应卡片 + ETag 304 + SSE 实时流）：

| 页面 | 干什么 |
|---|---|
| **概况** `/` | 顶部 4 项 KPI 指标条（录制中 / 队列 / 24h 成品 / 磁盘剩余）+ 主播实时筛选；在播排最前，其余按最后开播时间倒序 |
| **控制台** `/console` | SSE 实时日志流（支持 10 类事件着色与筛选、DEBUG 切换、清屏）、运行状态/磁盘/WAL/心跳、一键优雅重启 |
| **任务** `/tasks` | 渲染/上传队列与失败重试（自动去重），全字段 HTML 转义防 XSS |
| **管理** `/tasks/manage` | 列出启用/停用任务，支持停用（移至 `configs/temp/`）、启用、编辑、删除（二次确认） |
| **加主播** `/add` | 粘贴抖音分享文案/短链/直播间链接/纯房间号 → 预览 → 确认写入，约 10 秒热加载生效 |
| **配置** `/config` | 编辑/删除任务 YAML 配置（禁止通过 WebUI 读写删 `global.yml`） |

**忘记地址怎么办**：双击根目录 **`Open_WebUI.bat`**（或桌面快捷方式 **`DMR-打开WebUI`**），
会自动读取 `configs/global.yml` 端口并探测当前 Tailscale HTTPS 域名，打开浏览器；
每次重启通知也会自动附带当前 WebUI HTTPS 链接。

**安全加固**：默认禁用 `/api/put_message`、禁止读写删 `global.yml`、同源 `Origin`/`Referer` CSRF 校验、
全站转义防 XSS、登录态支持 `remember_days`（默认 3650 天）并持久化会话密钥至 `.temp/webui_secret.key`。
最新发行说明见 [`docs/RELEASE-v6.2.0.md`](docs/RELEASE-v6.2.0.md)。

停用机制复用了项目原有的手工约定：`Config.check_update()` 只对 `configs/`
做**非递归** glob，所以 `configs/temp/` 里的任务天然不会被加载。
**这个目录不用预先创建** —— 第一次点「停用」时会自动建（`os.makedirs(..., exist_ok=True)`）。

> **跨网络访问**：如果本机加入了 Tailscale，`host: 0.0.0.0` 之后手机也能用
> `http://<Tailscale IP>:5000` 直连。防火墙记得放行该端口。
> iOS 上 Loon 之类会与 Tailscale 抢 VPN 通道 —— 若那台路由器做了子网路由（site-to-site），
> 手机**不用开 Tailscale**，连着那个 WiFi 就能访问。

> **只想临时加个主播、不想动 DMR 主进程**：`python tools\webui_standalone.py`
> 起一个独立控制台（默认 5001），同一份代码、同样的页面，只是看不到录制进度。
> 它是应急工具，不是长期方案 —— 它的进程跟着那个终端走。

### 三层自启（生产机已配好，换机器要重建）

| 层 | 名字 | 触发 | 作用 |
|---|---|---|---|
| 1 | Startup `DMR_AutoUp.cmd` | 用户登录 | 交互式启动，**有可见窗口** |
| 2 | 计划任务 `DMR_SessionWatch` | 登录 + 解锁 | 把 DMR 迁到当前会话，窗口跟着人走 |
| 3 | 计划任务 `DMR_Boot` | 开机 | session 0 常驻守护，无人登录时兜底 |

重建第 3 层：`python tools\install_boot_task.py`（需管理员，会自己提权）。
它**运行时生成任务**，不再依赖 `tools/boot_task.xml` 那个写死路径的模板。
第 2 层：`tools/install_session_tasks.ps1`。第 1 层：往 Startup 目录放一份等价 cmd。

> 计划任务拉起的进程**窗口必然隐藏**（Windows 行为，不是 bug）。
> 要窗口只能由用户交互启动 —— 双击 `DMR-启动`。

### 换机器 / 灾难恢复

能直接跑起来的东西在私有仓库 `DanmakuRepo-Full`：除了代码还有 `configs/`
（含全部主播链接）和 `logs/dmr_state.db`。**克隆到任意目录都行**：

```bat
git clone https://github.com/SylvanLee205/DanmakuRepo-Full
cd DanmakuRepo-Full
Setup.bat
Start_DMR.bat
```

**只有 ffmpeg 是真正的硬前提**，其余缺了都能跑（功能打折）：

| 缺什么 | 后果 |
|---|---|
| Python（3.9+） | 完全起不来。`Setup.bat` 会提示下载地址并打开浏览器 |
| **ffmpeg / ffprobe** | 录不了。`Setup.bat` 可自动下载到 `tools\` |
| rclone | 录制渲染照常，只是不传网盘 |
| CloudDrive2 | 上传通道不通（rclone 的目标盘不存在） |

计划任务要自己重建（见上一节）。纯手动跑则不建也能用。

⚠️ 私有仓库含主播直播间链接，**绝不能改成 public**。

---

## 五、日常操作

| 想干什么 | 怎么做 |
|---|---|
| **加主播** | 复制抖音直播间链接 → 双击 `DMR-添加主播.bat`。自动取名、写配置、**热加载不用重启** |
| **看状态** | 双击 `DMR-看实时日志.bat`，或 `python tools/dmr-status.ps1` |
| **回看录播** | 打开项目里的 `index.html`（每天 06:00 自动重建）。想立刻生成：`python tools\build_index.py --open` |
| **磁盘快满了** | 不用管——低于 60GB 会自动删已渲染完的源视频；低于 20GB 会暂停开新任务并发通知 |
| **停用主播** | 打开 Web 控制台 → 「管理」→ 点**停用**（文件移到 `configs/temp/`，不删）。没有 WebUI 时手工做同样的两件事：① 配置挪进 `configs/temp/` ② `python tools/purge_task_state.py --apply` |
| **重新启用** | 「管理」→ 点**启用**（从 `configs/temp/` 挪回，热加载）。手工则是把配置挪回 `configs/`。历史状态没了，进度从头记 |
| **改全局配置** | 改 `configs/global.yml` → **重启 DMR** |
| **重启** | 双击 **`Restart_DMR.bat`**（= `python tools/restart_dmr.py`）：停守护 → 优雅停 DMR → 重新拉起 → 验证。别只关窗口，守护会 10 秒后重拉 |
| **改完代码** | 跑测试 → **重启 DMR**（代码不热加载） |

**桌面快捷方式**（生产机 `C:\Users\Administrator\Desktop\`，
名字就是 `DMR-启动` 这样，是 **.lnk** 不是 .bat）：

```
DMR-启动          拉起 DMR（已在跑会安全跳过，不会双开）
DMR-停止          优雅停止（含录制子进程）
DMR-重启          改完代码/配置后优雅重启（= Restart_DMR.bat）
DMR-看实时日志     滚动日志 + 定期状态行
DMR-添加主播       剪贴板里的链接 → 新任务
DMR-重启后检查     重启后自检：自动登录、会话位置、窗口可见性
DMR-体检          出任何问题先跑这个（Doctor.bat）
DMR-推送全部       推两个仓库（公开脱敏 + 私有完全体）—— 需 --all 才建
```

> 平时只有「添加主播」和「看实时日志」会用。启动/停止是应急操作 ——
> 正常流程里开机自动起，不用碰。
> 手机上则用 Web 控制台的「加主播」「管理」两页，等价于这两个桌面入口。

---

## 六、必须知道的十一个坑

按"会不会咬人"排序。**前六个都实际造成过事故。**

**1. 改 `DMR/` 下的代码必须重启才生效。**
热加载只覆盖 `configs/`，不覆盖代码。踩过三次 —— 改完不重启，以为修好了，
其实跑的还是旧代码。

**2. 改 `configs/global.yml` 同样必须重启。**
DMR 检测到变化只会打一行警告"需要重启程序才会生效"，**不会自动应用**。

**3. 停用主播必须两步。**
只把配置挪进 `configs/temp/` 会让一致性校验拒绝启动，守护循环每 10 秒重拉
→ **崩溃循环刷日志**（2026-10-23 实际刷了 26 个日志文件）。
第 2 步 `tools/purge_task_state.py --apply` 清状态库里这个任务的记录
（先自动备份 `.db`，**不碰磁盘录像**）。

**4. 任务名 ≠ 录像目录名。**
`DMR-<任务名>.yml` 的文件名和它的 `output_dir` 没有必然关系，出现过三次
（`DMR-迪佳奥特曼.yml` → `直播回放/原视频/我已经不会再流泪/`）。
找录像先看配置里的 `output_dir`，别按任务名找。

**5. 重启前确认没有正在渲染的任务。**
正在录的分段会停在 `[正在录制]`、rename 不执行；正在渲染的会半途而废
（2026-10-30 因此丢过一场）。`stop_dmr.py` 默认优雅停止能兜住，
但**手动 kill 没有这个保护**。

**6. `.bat` 文件必须纯 ASCII。**
cmd.exe 用系统代码页（GBK）解析 bat，`chcp 65001` 生效之前就已经读完了。
中文注释会让命令解析错乱，表现为"双击后只弹一句请按任意键"。写完立刻校验：

```bash
LC_ALL=C grep -q '[^ -~]' xxx.bat && echo "有非 ASCII" || echo "OK"
```

**7. `glob` 匹配不了 `[正在录制]`。**
方括号是 glob 的字符类语法，会一个都匹配不到。必须用 `os.listdir` + `startswith`。
踩过两次。

**8. 上传前会校验 mp4 时长，读不出就拒传。**
这是防半成品的闸门，但**它有误报**：加 `-movflags +faststart` 的 mp4 要等编码
结束后把索引重写到文件头，此刻探测会失败（2026-11-02 实际误跳过一段完好的
33 分钟视频）。看到"读不出时长"，先用 ffprobe 确认文件是不是真的坏了：

```bash
ffprobe -v error -show_entries format=duration -of csv=p=0 "xxx.mp4"
```

**9. 一条 ffmpeg 断言可能对应多个不相干的原因。**
`Assertion ... bytewidth failed at libavutil/imgutils.c:351` 背后有三个独立真凶：
**无字形字符**（注音ㄓ U+3103）、**彩色 emoji 字体**（回退到 SegoeUIEmoji）、
**源视频损坏帧导致 libass 输出帧 stride 算错**。
排查必须分层：`-f null`（不编码）隔离字幕层，换 `libx265` 隔离编码层。
详见 [`docs/排查记录-20261102-渲染崩溃三个真凶.md`](docs/排查记录-20261102-渲染崩溃三个真凶.md)。

**10. DMR 日志里的"原因判断"不可信。**
它只看退出码就写"GPU 编码会话被其他程序占用"，而实际可能是 libass 字幕帧坏。
报错要回到 ffmpeg 原始输出看。

**11. 直播流中途会换清晰度档，一个 ts 里能有两种分辨率。**
抖音在 1088x1920 / 720x1280 / 544x768 之间跳（实测 24 个分段里 3 个有，最高一次
连降两档）。渲染若用 `-noautoscale`，编码器按**首帧**尺寸初始化：libx264 直接崩
（`Input picture width (1088) is greater than stride (768)`），hevc_qsv 不报错但会把
小图写进大平面的左上角、其余留旧帧 —— 成品是合法码流，**ffprobe 怎么查都通过**，
只有人眼看得出接缝，所以这类问题不会在日志里留下任何痕迹。
现在两头都堵：渲染统一 `-s 首帧尺寸`，录制端每 10 秒扫 SPS、发现换档就切段重录
（`segment_on_resolution_change`）。代价是低档那几秒被放大、略糊。

---

## 七、出事了怎么办

| 症状 | 大概率原因 | 处理 |
|---|---|---|
| 日志出现 `源视频解码异常，跳过渲染` | 源分段坏了（取流拿到无效流），**渲染前体检按设计拦下** | 确认后删掉那个 ts；产物已落 `failed` 不会再重试 |
| 成品局部有接缝 / 像画中画 | 旧版本渲染 `-noautoscale` 时换档导致编码错位 | 新渲染已统一尺寸，重渲该段即可（源还在的情况下） |
| 日志反复出现 `清晰度换档 X → Y，换段重录` | 该路流不稳定的正常反应（一次切段只断 1~2 秒） | 一天 1~3 次属正常；某任务过于频繁就关掉它的 `segment_on_resolution_change` |
| DMR 起不来，日志刷 Traceback | 状态库与配置不一致（刚停用过主播） | `python tools/purge_task_state.py --apply` |
| 守护循环每 10 秒重拉、日志暴涨 | 同上，崩溃循环 | 先 `DMR-停止.bat`，再 purge_task_state |
| 某主播渲染反复失败 | 弹幕字符 / 硬件编码器 / 源视频损坏 | 看日志里那条渲染错误后面的 ffmpeg 原始输出 |
| 磁盘被占满 | 源视频没被清（跳过上传的分段曾有 bug） | `python tools/clean_skipped_backlog.py`（默认预览） |
| `[正在录制]` 文件越积越多 | 进程被杀留下的孤儿 | `python tools/rename_orphans.py --apply`，下次启动自动接管 |
| 上传一直失败 | 网盘 / 网络 | 看上传日志与 `.temp/failed_uploads.json`；上传有 5 次重试 + 冷却；云端对账用 `python tools/audit_cloud.py` |
| 重启后没有 DMR 窗口 | 计划任务拉起的进程窗口必隐藏 | 正常。用 `DMR-看实时日志.bat` 看状态；要窗口就双击 `DMR-启动.bat` |
| RDP 连不上（报 0x5） | 单账号单会话被占 | 关自动登录 + 注销 console 会话 |

**通用三步**：

```bat
Doctor.bat                                        :: 1. 一键体检（先跑这个）
python tools/dmr-status.ps1                       :: 2. 看整体状态
findstr /C:"[error]" logs\DMR-*.log               :: 3. 看最近的错
python tools\stop_dmr.py                          :: 4. 优雅停止
Start_DMR.bat                                     :: 5. 重启
```

`Doctor.bat` 会逐项检查 Python / 依赖 / ffmpeg / rclone / 磁盘 / 配置 /
状态库 / 进程 / 计划任务 / 通知通道，每条都给出「现状 + 怎么修」。
加 `--export` 会打包一份诊断 zip 到 `.temp\`，直接发给 AI 就能定位问题。

---

## 八、运维工具

全部在 `tools/`，**默认都是预览模式，加 `--apply` / `--force` 才真动手**。

### 自动维护（不用管，DMR 自己会做）

`DMR/maintenance.py` 每分钟 tick 一次，按各自节奏干活。全部动作失败只记
warning，**绝不影响录制**。配置在 `global.yml` 的 `maintenance:` 段。

| 什么时候 | 做什么 | 为什么需要 |
|---|---|---|
| 每 6 小时 | **日志轮转**：删超过 14 天或总量超 500MB 的旧日志（今天的保留） | 4 个日志文件曾涨到 36MB，只增不减 |
| 每 5 分钟 | **磁盘水位**：低于 120GB 记警告，低于 60GB 自动删「已渲染完」的最旧源视频，低于 20GB 再暂停开新任务 | 盘满了 ffmpeg 写失败 = 丢内容 + 状态库变脏 |
| 每天 05:00 | **定时体检**：跑 `doctor.py` 的全部检查，**只有严重问题才发通知** | 出问题时人往往几天后才发现 |
| 每天 06:00 | **重建索引页** `index.html` | 想回看时不至于翻文件夹 |
| 崩溃时 | **现场快照** `.temp/crash-*.txt`（完整 traceback + 所有线程栈 + 日志尾部 + 内存） | 子线程崩了以前完全静默 |

**磁盘清理的安全规则**（每条都对应一次真实教训）：
跳过 `[正在录制]`、跳过 `.part`/`.ass` 等中间产物、**跳过弹幕版成品本身**、
必须有对应的「（弹幕版）」产物才允许删、只删 2 小时没动过的、从最旧开始删。

> ⚠️ 2026-11-02 实测抓到过一个 bug：判断"有没有对应弹幕版"时，
> 弹幕版**自己**也满足条件 —— 差点把成品删光。现在先排除带「（弹幕版）」的文件。

### 手动工具

| 工具 | 干什么 |
|---|---|
| `bootstrap.py` | **首次安装 / 环境修复**：venv、依赖、ffmpeg、rclone、配置 |
| `doctor.py` | **一键体检**，`--export` 打诊断包 |
| `build_index.py` | 生成录播索引页 `index.html`（搜主播 / 筛日期 / 点开就播） |
| `install_desktop_links.py` | 在桌面建 .lnk 快捷方式（`--all` 含推送脚本） |
| `install_boot_task.py` | 注册/注销开机计划任务（运行时生成，不依赖 XML 模板） |
| `add_room.py` | 读剪贴板链接 → 自动取名 → 写 `configs/`，热加载 |
| `stop_dmr.py` | **优雅停止**：ffmpeg 收到 `q` 写完当前段并改名，超时才硬杀 |
| `restart_when_idle.py` | **等录制全停再重启**：无 `[正在录制]` + 无录制 ffmpeg + 连续两轮才动手，然后调 `restart_dmr.py`。`--status` 查状态、`--dry-run` 只看判定（桌面 `Start_IdleRestart.bat`） |
| `autostart_launch.py` | 登录自启 + 跨会话迁移（窗口跟着人走） |
| `rename_orphans.py` | 把 `[正在录制]` 孤儿登记进状态库，启动对账自动接管 |
| `clean_skipped_backlog.py` | 清"命中跳过上传规则却永不清理"的积压源视频 |
| `purge_task_state.py` | 清停用任务的状态库记录（先备份 .db） |
| `backup_configs.py` | 配置快照：snapshot / verify / list / restore |
| `backup_to_disk.py` | 整个项目异盘备份（自动挑盘，可 `--with-videos`） |
| `pack_cloud_backup.py` | 打包代码 + git 历史 + bundle，传网盘做异地副本 |
| `sync_full_backup.py` | 同步 `configs/` + 状态库到私有完整副本 |
| `push_all.py` | **一条命令推两个仓库**：公开（脱敏）+ 私有（完全体），默认预览 |
| `install_session_tasks.ps1` | 幂等重建 SessionWatch / Desktop 计划任务 |
| `dmr-status.ps1` | 状态面板：进程、会话位置、窗口可见性、自动登录有效性 |
| `post_boot_check.py` | 重启后自检：自动登录四要素、DMR 起在哪个会话 |

---

## 九、测试与改动纪律

```bash
python -B -m unittest discover -s unit_tests -t .
```

**749 个测试，全绿（5 个 expected failure）。**

> 旧版本在找不到 ffmpeg 时会 `input()` 等你回车，无控制台环境下表现为卡死。
> 2026-11-02 起 `toolsmgr` 里**已无任何 `input()`**：找不到就打印指引 +
> 写 `logs/startup_error.log` 并退出，不再挂住。

**改代码前的三条**：

1. 确认你要改的键是不是**从 global.yml 继承**的 —— 任务配置里没写的都会继承。
   改全局等于改 45 个任务。
2. 看 [`docs/TODO.md`](docs/TODO.md) 的未完成项，别重复劳动。
3. 改完**跑测试**，然后**重启验证** —— 只跑测试不算完，热加载不覆盖代码。

**改完记得同步两条线**：本地 `main`（开发主干，完整历史）→ 公开分支（脱敏）→ 私有仓库（完全体）。
一条命令搞定：

```bash
python tools/push_all.py            # 预览：只报告会推什么，不动任何东西
python tools/push_all.py --apply    # 同步 + 提交 + 推送两个仓库
```

| 仓库 | 内容 | 说明 |
|---|---|---|
| 公开 `DanmakuRepo` → `main` | 本地 `public` 分支的树 = `main` 的树 + 10 个发布脚手架（示例配置、脱敏工具） | **脱敏**：无 configs/、无状态库、无内网地址 |
| 私有 `DanmakuRepo-Full` → `main` | `main` 全部内容 **+ `configs/` + `.temp/` + 状态库** | **完全体**，克隆下来放到 `F:\DanmakuRepo` 就能直接跑 |

三个分支各司其职（2026-11-19 统一命名，远端两个仓库都只有 `main`）：

| 分支 | 位置 | 作用 |
|---|---|---|
| `main` | 生产目录 `F:\DanmakuRepo` | 开发主干，同步的唯一来源 |
| `public` | `-prodsync` worktree | 公开树，推送为 `origin/main` |
| `full-backup` | `-full` worktree | 私有完整副本，推送为 `full/main` |

工具会拒绝在 `main` 有未提交改动时推送（宁可让你先整理，也不推半截内容）。
两个 worktree（`-prodsync` / `-full`）由 `git worktree` 维护 ——
**不要在生产目录里切分支**，DMR 正跑着。

---

## 十、已知未修问题

| 问题 | 影响 | 建议 |
|---|---|---|
| **hevc_qsv 硬件编码不稳定** | 长视频（>20 分钟）渲染有概率崩，靠"失败降级 libx265"兜住，但每次白等两轮重试 | **更新 Intel Arc 显卡驱动**（疑与 2026-10-20 蓝屏 0x113 同源） |
| 渲染前无内容占比预检 | 源视频只录到 31% 时仍会渲染 3 分钟，最后被时长校验拒掉，白烧显卡 | 渲染前用 ffprobe 快速算有效内容占比（与已做的"解码体检"是两件事：那个查坏帧，这个查时长占比） |

> **2026-11-28 已修**：源视频损坏帧无检测 → 录制端开录 75 秒体检、渲染前头/中/尾
> 三段体检，坏源不再走完渲染+上传才被发现。换清晰度档导致"画中画"→ 渲染统一尺寸 +
> 录制端主动切段。详见 [`docs/maintainer-log.md`](docs/maintainer-log.md) 2026-11-28 三节。

完整清单与已确认缺陷见 [`docs/TODO.md`](docs/TODO.md)。

---

## 十一、历史：为什么是现在这样

**它不是从零写的，也不是原样照搬别人的。** 演进路径：

```
SmallPeaches/DanmakuRender v5（架构来源：引擎/消息/插件/配置合并/下载器抽象）
        ↓ 2026-10 合并一次，之后上游停更（最后提交 2026-10-10）
本项目的深度定制
        ├─ 上传层重建：B站（biliup） → rclone + 网盘
        ├─ 新增：SQLite 状态库、启动对账、延迟清理
        ├─ 新增：三层自启、优雅停止、孤儿接管、30+ 运维工具
        ├─ 新增：749 个模块级测试
        └─ 改名：DanmakuRender-AutoUp → DanmakuRepo
```

**上游架构完整保留**（引擎、消息、插件、配置合并、下载器抽象一行没改），
换掉的全是外围 —— 那套架构本身是好的，重写它风险高收益低。
保留包名 `DMR/` 也是同一个判断：改它要动 363 处 import 和运行中的进程路径，
而 DMR 这个缩写本来就成立。

**踩过的坑都留在代码和文档里**，README 之外的部分按需查：

| 想看什么 | 去哪 |
|---|---|
| 每个版本改了什么、升级注意 | [`docs/CHANGELOG.md`](docs/CHANGELOG.md) |
| 未完成事项、已确认缺陷 | [`docs/TODO.md`](docs/TODO.md) |
| 架构事实、产物语义、关键决策 | [`docs/project_state.md`](docs/project_state.md) |
| 已完成工作的技术明细（根因/实现/教训） | [`docs/maintainer-log.md`](docs/maintainer-log.md) |
| 生产事故的完整排查复盘 | [`docs/排查记录-20261102-渲染崩溃三个真凶.md`](docs/排查记录-20261102-渲染崩溃三个真凶.md) |
| 历史快照、一次性报告、网盘运维专题 | [`docs/archive/`](docs/archive/)（11 篇，目录里 `README.md` 是清单） |

---

## 致谢

上游与依赖：[SmallPeaches/DanmakuRender](https://github.com/SmallPeaches/DanmakuRender)
（架构来源）、THMonster/danmaku、wbt5/real-url、ForgQi/stream-gears、
ffmpeg / libass / rclone / fontTools / psutil。

**本程序仅供研究学习使用。**
