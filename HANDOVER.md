# 交接文档 · DanmakuRepo（AI 接手请先读这一份）

> 最后更新：**2026-12-28**（升级至 **v6.2.0**：完成三批审计修复/性能优化/架构升级 + 实时 WebUI + `Open_WebUI.bat` 动态入口）
>
> 上一版：2026-12-02 03:35（坑速查补一条系统层坑：启动文件夹里的未知扩展名会被 ShellExecute）
>
> 本文件是**给下一个接手者（尤其是 AI）**的入口。先读这一份，再按第 1 节指路读别的。
> 读完能回答"这项目在干什么、现在什么状态、哪些事不能做、出事该查哪" = 交接完成。
>
> ⚠️ **第 2 节的详细数字是 2026-11-29 的快照**（保留作对照）。
> 要最新状态看仓库根 `AGENTS.md` 的「当前状态」一节，或直接跑
> `.venv\Scripts\python.exe tools\check_dmr_alive.py`。

---

## 0. 一句话

**DanmakuRepo（DMR）**：把 B 站直播流录下来 → 拉弹幕转成 `.ass` 字幕 → 渲染成"弹幕版"视频 →
推送到百度网盘，同时微信推送到手机通知开播。Windows 上无人值守长期运行。

| 项 | 值 |
|---|---|
| 本机目录 | `F:\DanmakuRepo` |
| 公开仓库（代码） | `github.com/SylvanLee205/DanmakuRepo` —— 默认分支 **main** |
| 私有仓库（含配置+状态库） | `github.com/SylvanLee205/DanmakuRepo-Full` —— 远端分支 **main**；本地 worktree `F:\DanmakuRepo-full` 在 **`full-backup`** 分支（`push_all.py` 生成完整副本快照后推 `full/main`） |
| **当前发行版** | **`v6.2.0`**（2026-12-28）—— 说明见 `docs/RELEASE-v6.2.0.md` |
| Python | 3.11，项目内 venv：`.venv\Scripts\python.exe` |
| 主程序入口 | `main.py`（`python main.py`） |
| 外部依赖 | ffmpeg / ffprobe、rclone、biliup、stream-gears、CD2 应用（WebDAV 网盘通道）、Server酱³ |

**发行版 tag 打在 `public` 分支（推送后即 `origin/main` 的树），不是本地 `main`**：
`public` 含 `configs/global.example.yml` 等示例配置，别人下载 Source code 就能直接当模板用。
本地 `main` 是开发主干，不含任何示例配置。**v6.0.0 的 tag 当时打错了（打在旧的生产分支），已作废不用。**

> 2026-11-19 改名：开发主干 `master` → `main`；原公开分支 `main` → `public`。
> 远端两个仓库现在都只有 `main`。老文档里出现的 "master" 一律指今天的 `main`。

**克隆要看仓库**：公开仓库**不含** `configs/`（用户配置被 .gitignore 排除）、
不含 `.temp/` 和状态库。要能直接跑起来，克隆**私有仓库**（或公开仓库 + 自己填 `configs/`）。
公开仓库里有 `configs/global.example.yml` 可作模板。

---

## 1. 30 秒上手：按这个顺序读

1. **本文件**（你在这）
2. `docs/maintainer-log.md` —— **完整历史**：每个功能为什么这么做、踩过什么坑、验证证据。
   末尾"2026-11-02（下午～晚间）"是最近的大改（目录新布局 / CD2 出殡 / 通知重写 / 一键重启）。
3. `docs/project_state.md` —— 当前状态与设计取舍
4. `README.md` —— 怎么用、一键脚本清单、常见问题表

工具脚本索引在 `tools/README.md`（**58 个脚本**，按"我要干什么"分组，不按字母序）。

---

## 2. 当前状态快照（2026-11-29 22:45，开机自启复核后）

> **⚠️ 这一节是 2026-11-29 的历史快照**，其中的 PID / 任务数 / 测试数都已过期，
> 只作对照用。**要看最新状态请读仓库根 `AGENTS.md` 的「当前状态」一节**。
> 折叠块里是 11-16 / 11-09 的更快照，数字已旧但结论仍成立。

| 项 | 状态 |
|---|---|
| DMR 主进程 | 运行中（起于 **11-29 21:46 开机自启**；session 0 守护 PID 8032/8068，session 1 界面 PID 10864/10900，现查 `tools/dmr-status.ps1`） |
| 守护进程 | 运行中（`DMR_Boot` 保持运行态，兜底计时未触发 = 主路径正常） |
| 正在录制 | **4 路**（断尾人类 / 最优解 / 猫不懒 / 羊村第一萌）；21:46 起陆续恢复 |
| 任务配置 | `configs/DMR-*.yml` 共 **45 个**（不入 git）；停用归档在 `configs/temp/` |
| 状态库 | `logs/dmr_state.db` 1.25MB / 36 场次 / 163 产物（cleaned 79 / uploaded 38 / missing 21 / skipped 21 / recording 4） |
| 磁盘 | F 盘 926G，用 286G（31%），剩 **640G** |
| 测试 | `unittest discover` **749 passed**；`check_undefined_names` / `check_critical_names` / `audit_configs` / `doctor` 全过 |
| 工具 | `tools/` **58 个**（索引 `tools/README.md`） |
| 启动对账 | 重启前被打断的 2 场（uu萌 2 段、断尾人类 3 段）全部 `uploaded`+`cleaned`，无中间态 |
| 代码状态 | 录制期守护 + 渲染尺寸统一 + 复审修复 19 条 + 插件注册时序修复，均已生效 |

**2026-11-29 这轮修的是什么**（完整清单见 `docs/CHANGELOG.md` 顶部，动因见
`docs/maintainer-log.md` 同日期一节）：一轮全仓复审提了约 20 条，逐条回源码核验后
确认 19 条、判误报 3 条。最要紧的三个都会造成实际损失 ——

1. **残缺弹幕版在重启间来回翻**：半截 mp4 判 `FAILED` → 同轮又被"磁盘上有文件"
   改回 `RENDERED` → 下次重启再翻回来，永远不重渲、日志每轮重复。现在 `FAILED`
   保持 `FAILED`（文件按你的要求留着），`UPLOADED` 也不会因为待删清单查不到被打回重传。
2. **接口超时被当成"已下播"**：`Onair()` 返回 `None` 时原来被当作确认下播，
   清零退避并把一场直播切成两场。现在三态：`None` = 未知，等下一轮再问。
3. **跑一次导入检查可能删线上源视频**：`check_imports.py` 实例化 Cleaner 会触发
   到期条目重删。现在 `Cleaner(..., rearm_pending=False)`。

**2026-11-28 落地的两件事**（完整根因与验证在 `docs/maintainer-log.md` 三节里）：

1. **整段花屏**（vvu 11-27 17:08）—— 取流重试"成功"但拿到无效流。录制端现在开录
   75 秒后解码 45 秒做体检，宏块错误 ≥15 次就结束本段重连；渲染前还会再体检一次
   （开头 40 秒 + 中段 30 秒 + 末尾 30 秒），坏源直接判 failed、不产出成品。
   **实战证据**：重启后 reconciler 补派的 vvu 那条，`190 次宏块错误`当场被拦，
   产物落 `failed` 不再重试。
2. **局部"画中画"/接缝**（小奈儿 11-14）—— 流中途换清晰度档，一个 ts 里出现两种 SPS。
   渲染端 `-noautoscale` 改成显式 `-s 首帧尺寸`；录制端每 10 秒扫 SPS，发现换档就
   结束本段用新分辨率重录（段长 <5 分钟、1 小时切满 6 次时不切）。

配套工具：`tools/restart_when_idle.py` —— 盯着"录制全停"自动重启，判据是
无 `[正在录制]` 分段 + 无录制 ffmpeg + 连续两轮。本次 07:57 的重启就是它干的。

---

<details>
<summary>历史快照：2026-11-16 / 2026-11-09（点开看旧数字）</summary>

**2026-11-16 17:10**

| 项 | 状态 |
|---|---|
| DMR 主进程 | PID 13356/15520，起于 11-16 17:10 优雅重启 |
| 任务配置 | 46 个；状态库 0.9MB / 30 场次 / 143 产物 |
| 磁盘 | 剩 699.7G |
| 测试 | 578 passed |

11-16 全量修复：A-1/A-2/P-1/A-3 + P-2~P-4、D-1~D-12、S-1~S-4、R-1~R-15、L-1~L-22。
两条值得单独记：

- **R-13 的前提是错的**：CD2 服务其实一直在跑（`clouddrive.exe` PID 6772 / 19798 监听），
  启动通知里那句"CD2 服务不存在"是 `_ps()` 在 session 0 下拿不到系统命令导致的
  （根因与 R-14 同一个）。已改成用 `rclone lsd` 直接探上传链路。
- **L-3 救回一个卡了 3 天的成品**：`掉了颗兔牙-2026年11月03日00点20分(2)（弹幕版）.mp4`
  （426MB）因"重建出的 VideoInfo 没有时长字段"被判成残缺而永不上传；现在闸门会补一次
  真实探测再判定，重启后 1.7 秒完成上传。

**2026-11-09 12:21**

| 项 | 状态 |
|---|---|
| DMR 主进程 | 运行中（PID 18536/20356，起于 **11-09 12:21 优雅重启**；旧进程连跑 6 天后退役） |
| 守护进程 | 运行中（`DMR_Boot` 计划任务，session 0 常驻） |
| 正在录制 | 重启选在无活跃录制的空窗期；启动对账补派了 1 个渲染任务（vvu 11-07 14:19） |
| 任务配置 | `configs/DMR-*.yml` 共 **43 个**（配置在 `.gitignore` 里，不入仓库）；停用归档在 `configs/temp/` |
| 状态库 | `logs/dmr_state.db`（159 产物 / 33 场次 / 128 上传组）；启动对账按 D4 规则级联清理了「已结束且全产物终态」的场次（386→159，**设计行为非误删**），载荷全部可解析 |
| 录制目录 | `直播回放/原视频/<主播>/`（源视频+ass）、`直播回放/弹幕版/<主播>/`（成品） |
| 磁盘 | F 盘 926G，用 121G（14%）—— 弹幕版永久留本地是硬性要求，增长属预期 |
| 日志 | 新进程写 `logs/DMR-20261109.log`；旧 `DMR-20261103(2).log` 留存至轮转；策略 14 天 / 500MB |
| 今日产出 | 弹幕版累计 174 个成品；近 24h 渲染失败 **0 次**、真实 QSV 降级 0 次 |
| 延迟清理队列 | 32 条，全部未到期（0 条过期）—— 队列机制本身健康 |

**11-09 体检修掉的问题**（详见第 5 节坑速查）：
1. `onTaskError` 失败不写库 → 产物永远卡 `rendering`（已修 + 5 个测试 + 反向验证）
2. `clean_sources.py` 只认老布局 → 静默变成"无文件可清"（已修，双布局兼容）
3. 同工具**无视 24h 队列** → 一次列出 66 个未上传文件（40.9GB）为"可删"（已加保护）
4. 同工具云端校验用截断前缀 → 会把"渲染失败从未上传"的判成"云端已有"（已改严格比对）
5. 状态库 2 条卡 `rendering` 的记录已按磁盘事实修正为 `recorded`
6. 状态库 53 条载荷 JSON 非法转义已修复
7. 清理 9 个真僵尸文件（2.91GB），删除前逐条核实成品**已上传网盘**
   （这 9 个是历史积压；**通用判据是「本地有弹幕版成品」**，命中跳过上传的
   分段云端永远查不到，源视频却本来就该删 —— 见第 5 节坑速查）

**11-09 12:21 优雅重启**：新代码已加载（启动日志 `流水线开关检查（共 43 个任务）`、
`恢复 19 个未完成产物，已重新派发 1 个任务`）。心跳实时任务数、
`onTaskError` 失败落库两处修复自此生效；启动横幅只出现 1 次，无崩溃循环。

**全链路实测证据（2026-11-09 03:41→03:44）**：
```
03:41  原视频/妲己崽崽/02点42分.ts 落盘（分段 4）
03:41  渲染派发（源 3541 秒 → 超时上限 36005 秒）
03:44  渲染完成 → 弹幕版/…/02点42分（弹幕版）.mp4
03:44  rclone 上传成功（~3 秒）
03:44  延迟清理落盘（24.0 小时后执行）
```


**计划任务**（全部已调通，别手改错）：
| 任务 | 作用 | 动作 |
|---|---|---|
| `DMR_Boot` | 开机兜底（session 0 常驻守护） | `F:\DanmakuRepo\Run_DMR.bat` |
| `DMR_SessionWatch` | 登录+解锁触发，跨会话迁移 DMR | `pythonw tools\autostart_launch.py` |
| `DMR_Desktop` | 手动把 DMR 搬到当前会话 | `pythonw tools\autostart_launch.py` |
| `DMR_云端上传审计` | 云端 vs 本地对账（抓 WebDAV 假成功） | `python tools\audit_cloud.py --log logs\cloud_audit.log` |
| `DMR_配置快照` | 配置快照（保留 20 份） | `python tools\backup_configs.py snapshot --keep 20` |

另有 Startup 目录的 `DMR_AutoUp.cmd`（登录自启，L1 层）—— **手工文件，不由脚本重建，换机要手放**。

</details>

---

## 3. 架构地图（每个模块一句话）

```
main.py
└── DMR/__init__.py        主控：配置热加载、60s 轮询维护、崩溃快照钩子
    ├── DMR/engine.py      任务引擎（按配置起停任务、调度上传/渲染/清理）
    ├── DMR/Config/        配置加载与热加载
    ├── DMR/Task/          liveevents：直播事件 → 下载 → 渲染 → 上传 → 清理 的编排
    ├── DMR/Downloader/    流下载器（stream-gears / yutto / virtual）
    │   ├── resguard.py    录制期守护：坏流体检 + 换清晰度档主动切段（2026-11-28）
    │   └── Danmaku/       弹幕抓取 + glyphs.py（无字形/彩色 emoji 清洗）
    ├── DMR/Render/        ffmpeg 渲染（QSV 硬编，失败降级 libx265）
    ├── DMR/Uploader/      推送到 rclone → CD2(WebDAV) → 百度网盘
    ├── DMR/Cleaner/       上传后清理源视频（"弹幕版永不删"硬保护在这）
    ├── DMR/state/         SQLite 状态库 + 启动对账 reconciler（★核心资产）
    ├── DMR/WebService/    本地 Web 界面（配置管理、失败重试）
    ├── DMR/notify.py      Server酱³ 推送（requests + 双端点回退）
    ├── DMR/maintenance.py 日志轮转 / 磁盘水位 / 每日体检 / 索引页
    ├── DMR/crashdump.py   崩溃快照（三个钩子，traceback+线程栈+日志尾）
    ├── DMR/utils/tssps.py        增量解析 TS 里的 H.264 SPS（换档检测用）
    ├── DMR/utils/mediahealth.py  解码错误统计与判据（录制端/渲染端共用）
    └── DMR/paths.py       ★所有路径的唯一来源
```

**数据流**：直播开始 → 下载器落 `直播回放/原视频/<主播>/[正在录制]xxx.ts`
→ 弹幕转 `.ass` → ffmpeg 渲染 → 成品落 `直播回放/弹幕版/<主播>/xxx（弹幕版）.mp4`
→ rclone 上传 → Cleaner 删源视频 → 通知手机。

---

## 4. 铁律（违反会出事，改代码前必读）

| # | 铁律 | 违反后果 |
|---|---|---|
| 1 | **路径只认 `DMR/paths.py`**：`ROOT/TOOLS/CONFIGS/LOGS/TEMP/BACKUPS` + `p()` / `system32()` / `powershell_exe()` | 换机/换目录就跑不起来 |
| 2 | **外部工具只认 `DMR/utils/toolsmgr.py`**：`find_tool('ffmpeg'\|'rclone'\|'biliup')`。顺序：环境变量→项目 `tools/`→PATH→**注册表 PATH**→常见安装目录 | 本机工具装在 `C:\User Program Files\`，不在进程 PATH 里，只查 PATH 会找不到 |
| 3 | **改 `DMR/` 下代码必须重启**（无热加载）：双击桌面「DMR-重启」 | 改了不起效，误以为没改对 |
| 4 | **禁止裸 `except: pass`**：一律 `logger.warning(...)` | 会静默死（开播通知曾因此死两周） |
| 5 | **bat 必须 CRLF + 纯 ASCII**；用 `%DMR_PY%`（`call "%~dp0_env.bat"`），不许硬编码 `.venv\Scripts\python.exe` | LF 的 bat 带 goto 时 cmd **静默失败**；编辑器改 bat 会把 CRLF 换成 LF，改完必须用 python 换回来并验证 |
| 6 | **改配置/状态一律原子写**（temp + `os.replace`） | 写一半崩溃 → 坏配置 → 任务凭空消失 |
| 7 | **`subprocess` 调 `powershell`/`schtasks`/`curl.exe` 必须走 `powershell_exe()` / `system32()`** | venv 进程 PATH 里没有 System32 |
| 8 | **不要改包名 `DMR/`**：缩写不变是有意的（改包名要动 363 处 import，收益为零） | 大规模无意义改动 |
| 9 | **`configs/` 不入 git**：用户配置绝不入库（.gitignore 已排除） | 泄露/冲突 |
| 10 | **磁盘水位**：F 盘 <60G 删"已渲出弹幕版的最旧源视频"，<20G 暂停新录（不打断在录） | —— |
| 11 | **弹幕版成品永不删除**（判据：文件名含 `（弹幕版）` 后缀） | 不可恢复的数据丢失 |
| 12 | **`tools/__init__.py` 是 `from .check_env import *`** —— import 它有副作用，会跑环境检查。要用 tools 里的模块请用 importlib 按路径加载 | 意外执行环境检查 |
| 13 | **多实例共用的 JSON 只能「读-合并-写 + 锁」**（如 `.temp/retry_requests.json`，45 个任务各一份内存副本） | 各持副本整份覆写 → 谁后写谁把别人的条目抹掉 |
| 14 | **构造函数里不许有写副作用**（删除、重投清理任务）。需要就做成显式参数、默认关闭 | `check_imports.py` 实例化 Cleaner 就重删了到期源视频 |

---

## 5. 坑速查（完整版在 `docs/maintainer-log.md`）

| 现象 | 真因 |
|---|---|
| **成品整段花屏，源 ts 也放不了** | **取流重试"成功"但拿到无效流**（vvu 11-27 17:08：1088x1920 共 8160 个宏块，7632 个损坏，而 TS 容器层 20000 包同步字节 0 错误 —— 不是录制写坏）。现在开录 75 秒后解码体检，宏块错误 ≥15 次就切段重连；渲染前再体检一次（头/中/尾三段），坏源判 failed 不产出 |
| **成品局部"画中画"/接缝，但 ffprobe 一切正常** | 流中途换清晰度档，同一个 ts 里出现两种 SPS。`-noautoscale` 让编码器按首帧尺寸初始化：libx264 直接崩（`width (1088) greater than stride (768)`），hevc_qsv 不报错但猜错位置就把 720x1280 写进 1088x1920 左上角、其余留旧帧。成品码流合法所以所有探测都通过，只有人眼看得出。现在渲染显式 `-s 首帧尺寸`，录制端发现换档就切段 |
| **一晚切好几次段，日志反复"换段重录"** | 1088x1920 ↔ 1080x1920 只差 **8 像素**：SPS 裁剪标志抖动，68 个宏块带裁剪算 1080、不带算 1088，画面完全一样。已加 16px 容差（一个宏块）；真降档（1088→720 差 368）照切 |
| **`视频时长无法精确测量…跳过校验保留产物`** | 2026-11-16 定的 fail-open：扫包拿不到可信时长就没有证据说它残缺，宁可留着。不是故障，别去"修" |
| 通知时好时坏 / 发不出去 | 这台机器跑 TUN 代理，Windows 自带 curl（Schannel）跟 `push.ft07.com` 握手失败。已改 requests + 双端点回退 |
| DMR 突然起不来 | `autostart_guard.py` 曾用裸 powershell 列进程 → PATH 没有 → 保守跳过启动。已改 psutil |
| 桌面图标显示成文件夹 | 用了 `shell32.dll,3`（那是文件夹图标）。已自绘 ico（`tools/make_icons.py`） |
| 改完 bat 不生效但没报错 | CRLF 被换成 LF，cmd 静默失败 |
| `boot_task.xml` 创建任务报"XML 格式错误" | PowerShell 变量名不区分大小写，`$new`/`$NEW` 互相覆盖 |
| 一键重启后崩溃循环 | 残留的 `graceful_stop_*` 标志没清 → 新实例启动即退出 → 守护反复重拉 |
| 整场渲染失败（`imgutils.c:351` 断言） | ① 无字形字符（注音 ㄓ 等）② 彩色 emoji 字体回退。已由 `glyphs.py` 清洗，判据是 `color - primary` |
| 同一条断言再次出现 | **不要认定是同一个原因**：用分层验证（`-f null` → libx265 → hevc_qsv）区分字幕层/软件编码/硬件编码 |
| 某主播一直重试渲染 | 只清 `failed_renders.json` 不够，reconciler 会补派目录里的孤儿源视频 —— 必须把源视频移出目录 |
| 停用主播后崩溃循环刷日志 | 状态库里还有该任务会话 → `_check_task_set_consistency` 拒绝启动。正确姿势：配置挪进 `configs/temp/` **且** 跑 `tools/purge_task_state.py --apply` |
| **同一产物每次重启都在 `failed`/`rendered` 之间跳** | 半截 mp4 判 `FAILED` 后又被"磁盘上有文件"改回 `RENDERED`（`_settle_existing_product` 只认 `SKIPPED`）。已改成**库状态优先**：`UPLOADED`/`FAILED` 都保持，只有无记录才按磁盘推断 |
| **一场直播被切成两场、日志里突然 `liveend` 又 `livestart`** | `Onair()` 超时/风控返回 `None`，被 `if not Onair()` 当成确认下播，累计到点就换 `sess_id`。已改三态：`None` = 未知，等下一轮 |
| **跑 `check_imports.py` 后源视频少了几个** | Cleaner 构造时 `_rearm_pending()` 会把到期的待删条目重新提交删除。已加 `rearm_pending=False`，该脚本不再触发 |
| `push_all.py` 打印「公开=nochange」**但其实推了** / 或者**其实没推** | **两种假象都出现过，都已修（2026-12-13）**。① 旧版只看 `git status`，已提交已推也报 nochange；② 更狠的一种：TLS 断线后本地已提交、远端落后，worktree 干净 → 直接 `return 'nochange'`，**压根不查远端**，于是「本地 log 有提交 + status 干净 + 脚本说无变化」三方全绿而代码没上去。现在有 `settle_nochange()`：本地干净时 `git ls-remote` 比 sha，不一致自动补推；离线时只提示不推。**判别法永远只有一个：`git ls-remote origin refs/heads/main` 比 sha**，别信脚本输出 |
| `git push` 报 `TLS connect error: error:0A000126:... unexpected eof while reading` | **不是网络坏，是代理指错了**。`env` 里 `HTTPS_PROXY=127.0.0.1:14388` 是 WorkBuddy **沙箱**代理（只放行白名单域名），GitHub 会被它掐断。真 Clash 是 `127.0.0.1:7890`。用 `env -u HTTPS_PROXY -u HTTP_PROXY git -c http.proxy=http://127.0.0.1:7890 push ...` |
| **`push_all.py` 说"工作区有未提交改动"但 `git diff` 是空的** | 全是**未跟踪**的垃圾文件（`.DS_Store` 等）。`dev_dirty()` 只看 `git status --porcelain` 有没有输出，`??` 也算脏。`git diff` 看不到未跟踪文件，所以极易误判。用 `git status --porcelain` 看 `??` 那几行 |
| `.DS_Store` 越清越多、清不完 | 从 Mac / Finder 浏览这个 SMB 共享**必然**在 Windows 盘生成。只能靠 `.gitignore` 挡住（已加 `.DS_Store` / `._*` / `Thumbs.db` / `desktop.ini`），不要指望手动删干净 |
| 心跳日志里的主播数跟 `configs/` 实际数量对不上 | `main.py` 心跳曾用启动时快照 `n_tasks`，热加载增删主播后不刷新（实测写 33、实际 35）。已改成每次现取 `dmr.engine.task_dict` |
| `requirements.txt` 显示"内容相同却算改动" | `core.autocrlf=true`（PortableGit 全局配置），工作区 CRLF / 索引 LF 来回抖。**已修**：`.gitattributes` 已补 `*.txt` / `*.json` / `*.toml` / `*.ini` 和 `.gitignore` / `.gitattributes` 自身 `text eol=lf`；`*.bat` / `*.cmd` / `*.ps1` 仍锁 `eol=crlf`，别把它们扫进去 |
| **双击「添加主播」报退出码 `-1073741819`，控制台一行输出都没有** | 这个码 = `0xC0000005` 访问冲突（段错误）。真因是 `tools/add_room.py` 读剪贴板时 **`GetClipboardData` 没声明 `restype`** → ctypes 默认按 `c_int`（32 位）处理 → 64 位 HANDLE 高位被**静默截断** → 残指针传给 `GlobalLock` → 崩。**不是**当初以为的"剪贴板被占用"（10-23 加固错了方向，所以 11-06 又崩一次）。修法：所有返回/接收句柄的 API 显式声明 `c_void_p`，字符串用 `ctypes.wstring_at` 手动读，别用 `c_wchar_p` 作 restype。已锁进 `unit_tests/test_add_room.py` |
| **任何 `ctypes` 调 Win32 API 崩得莫名其妙（无 traceback）** | 先怀疑**指针位宽**：不写 `restype` 就是 `c_int`=32 位，64 位下一切指针/句柄都会被截断。对照正确范式：`DMR/utils/instance_lock.py` 用 `wintypes.HANDLE`。这类崩溃发生在 C 层，Python 抓不到，所以**没有任何日志** —— 看到"双击后什么都没发生"就往这想 |
| PowerShell 脚本块 `{ }` 不执行 | 包在 `{}` 里只构造不执行，要平铺语句 |
| **`clean_sources.py` 报"没有可清理的文件"但磁盘明明堆着源视频** | 它按**老布局**扫目录（`直播回放/<主播>/` + `<主播>（弹幕版）/`），11-02 改成 `原视频/<主播>/` + `弹幕版/<主播>/` 后一个都对不上，整个工具静默退化。更狠的是它原来**无视 24h 延迟清理队列** —— 会把刚渲染完还没上传的也列成"可删"（实盘一次列了 66 个/40.9GB）。已在 11-09 修：双布局兼容 + 队列保护 + 崩溃时按"全部保护"处理 |
| **`clean_sources.py` 说"云端已有"就删了源视频** | 原实现 `n.startswith(stem[:len(stem)-6])` —— 截掉末 6 字把 `14点19分` 削成 `...11月07日`，当天任意一场录制都能蒙对。险情：vvu 11-07 14:19、君君 11-06 18:52 这两段**渲染失败从未上传**，被误判成"云端已有"。已改为严格同名比对（含 `(n)` 变体），并禁止再出现截断前缀 |
| **产物永远卡在 `rendering`，源视频永不清理，且重启后才"好转"一轮又复现** | `LiveEvents.onTaskError` 只改内存状态、**从不写库** → `_STATUS_TO_STATE['failed']` 形同虚设（全库 `state='failed'` 记录数长期为 0）。进程连续跑 6 天不重启，所以永远等不到 reconciler 兜底。已修：失败时 `_persist_failed()` 落库 FAILED + `last_error` + `attempts+1`。历史卡住的用 `tools/fix_stuck_artifacts.py --apply` 修 |
| 状态库 `artifacts.data` 解析报 `Invalid \escape` | 旧版拼路径时一条用 `\`、一条用 `\\`，JSON 里出现 `\v` 非法转义。`decode_payload` 有容错（按空载荷处理）**不会挡启动**，但那行记录的全部字段会被静默丢弃。修：`tools/fix_state_payload.py --apply`（实盘 53 条，全是终态，不影响生产） |
| **看到"云端没有这个成品"就判定清理出问题 / 把"已上传"当删除前提** | 有「跳过上传」机制：`render_args.dmrender.skip_upload_rule` = 横屏必选 + (码率≥2500kbps 或 帧率≥40fps) 任一命中 → **三条里命中两条就整组不上传**（B站+网盘都不传）。配置写 `skip_min_matches: 1` 是因为横屏被排除在计数外，别误读成"命中一条"。`global.yml` 原文：**跳过上传不影响本地文件 —— 原视频照常按 clean_args 删，弹幕版永久留本地（不上传也不删）**。所以云端查不到 ≠ 该留着源视频；反过来把云端当硬门槛会让这批源文件永久滞留。`tools/audit_cloud.py` 已正确排除命中的文件，可参考它的 `should_skip_upload()` |
| **磁盘越用越多，想缩短清理延迟 / 把弹幕版挪去冷存** | 弹幕版**永久留本地是用户硬性要求**（`tools/clean_confirmed_uploaded.py` 开头），缩短 `delay` 只影响原视频周转区，对增长无效。单调增长是预期行为。真风险是命中跳过上传的成品**只有本地一份、无云端备份** —— 该做异地备份，不是删本地。另：`clean_sources.py` 默认后悔期必须是 1440 分钟（24h），因为跳过上传的分段不产生上传事件、可能没进 `pending_clean.json`，队列防护兜不住 |
| **开机日志里闪一条 `Unknown target 'cleaner'`，之后整晚不再出现** | 插件"先干活、后登记"：`Cleaner.start()` 会立刻重派 `pending_clean.json` 的延迟清理，回包 `target='cleaner'` 发给自己时它还没进 `plugin_dict` → 判未知目标丢弃，连带 `src_video → cleaned` 的状态回写一起丢（要等下次启动对账补回）。已改**先登记再 start()**，并把 cleaner 提到 `enabled_plugins` 最前。`enabled_plugins` 的其余顺序别乱调：downloader 在 render 前、uploader 在 render 后 |
| **开机后某个「已禁用」的启动项被无关程序反复打开（实测：Zed 打开 `Tailscale.lnk.disabled`），每次登录重演** | 资源管理器处理启动文件夹时会对其中**每个文件**做一次 ShellExecute，**不只看 `.lnk`**。把 `Tailscale.lnk` 原地改名成 `.lnk.disabled` 后，未知扩展名落到 `HKCR\Unknown\shell\open\command` = `OpenWith.exe %1`，再叠加 `HKCU\...\Explorer\FileExts\.disabled\OpenWithList` 里记着的 `Zed.exe`，于是无人值守也能被拉起（Zed 日志 `Binary files are not supported`）。**禁用启动项不要原地改名**：移出启动文件夹（现备份在 `C:\ProgramData\Tailscale\keepalive\Startup-backup\`）并删掉对应的 `FileExts\<ext>` 键。**启动文件夹里只应出现 `.lnk` / `.cmd` / `.exe` / `.bat`** |
| **控制台「一大堆 code 400」，翻日志却一条都没有** | 两句都是真的，因为是**两个流**。`main.py` 的 handler 只挂在具名 logger `DMR` 上、**root 是空的** → 第三方库日志冒到 root 没人接 → `werkzeug` 用 `_has_level_handler()` 发现后**自己挂一个写 `sys.stderr` 的 handler** → 只进控制台、永不落盘。已修（`DMR/utils/werkzeuglog.py`）。**通用判据：遇到「控制台有、日志没有」，先查 `logging.getLogger('<那家伙>').handlers` 是否非空**。那些 400 本身是 `16 03 01`（TLS ClientHello 打到**明文端口 5000**）+ 端口扫描，**不影响录制** |
| **DMR 连同控制台窗口一起凭空消失，日志只有 `received signal 15`** | 远程工具用 **Connect**（不是 Reconnect）接管了 session 1 → **重建整套窗口站** → 附着在同一控制台上的 `Start_Render.bat` + DMR 一起收到 `CTRL_CLOSE_EVENT` 被终结。守护与 DMR 共用一个控制台，所以不会 10 秒后重启。**别被"桌面空了"误导**：`explorer` / WorkBuddy 从头到尾没退出，那是不完整视图的错觉。❗注册 `SetConsoleCtrlHandler` **试过三种写法全部 6 秒内死**（它是通知不是询问），别再试。现方案是 `LOGGED_IN_DEAD_GRACE=180` + `launch_in_desktop()` 把窗口搬回用户会话 |
| **日志里成对出现 `[danmaku][error]: 'nickName'` + `弹幕下载线程异常退出，正在重试...`** | `MessageToDict` **只输出已设置字段**，proto3 默认值不会把 `nickName` 补成空串 → 抖音机器人号/带货号（只有 `id`）**必炸**。更关键：`decode_msg` 由收包循环直接调用、没有 try，一条炸 → `dmc_task` 整条连接死 → 退避 15~60 秒，**该场次弹幕全丢**。已修：字段兜底 + **帧循环按消息 try/except**。**教训：给字段兜底 ≠ 修好异常，要同时收窄一条错误能炸多大范围** |
| **成品几乎拖不动 / 关键帧间隔离谱** | `ffprobe` 的 `r_frame_rate` 在抖音 TS 上不可信（无逐包时长 → 退回 SPS 声明的 `2000/1`，而该 SPS 又写 `fixed_frame_rate_flag=0`，2000 无意义）。旧 `get_fps()` 无条件优先 `r` 把 2000 放出去 → `-g 8000`。**更坑的是「补 -r 修帧率」也用它取值 → `-r 2000` 必被 QSV 拒 → 白等 120 秒降级软编**（历史 21 次，一次都没救回硬件）。**教训：同一函数既做"诊断"又取"修正值"时，必须确认它不会返回诊断出的那个坏值** |

---

## 6. 待办 / 未验证（下一个可以接着做的）

> 2026-11-29 更新：一轮全仓复审提的 19 条已修（`@7677ba4`），**代码层没有已知未修缺陷**；
> 复审里判"暂不修"的 12 条（未启用的 WebUI、性能优化、非主力下载器等）见
> `docs/TODO.md` 第 0 节，都有"为什么现在不修"的理由。

1. ~~**端到端未验证**：目录新布局（`原视频/` + `弹幕版/`）~~ **✅ 2026-11-04 已验证**：
   同一主播两个目录已成对（`原视频/SHU SDO温州店/` 12 文件 ↔ `弹幕版/SHU SDO温州店/` 7 成品），
   新录像落原视频、成品落弹幕版，上传按文件走、Cleaner 按 `（弹幕版）` 文件名判据，均无影响。
2. **`hevc_qsv` 本身不稳定**（与 10-20 Intel Arc 蓝屏 `0x113` 可能同源）。
   DMR 有"qsv 失败降级 libx265"兜底，但每次都要先炸一次。**下一步：更新 Intel Arc 驱动**
   （本机 `32.0.101.9150`，比官网 WHQL 还新；可试 DDU 干净卸载后装官方版）。
3. **Server酱³ 的 key 必须重置**：旧 key 曾硬编码在 `notify.py` 里并进了 git 历史
   （公开仓库可见）。代码已改成从 `.login_info/notify_key.txt` 读，但**历史里那份
   仍有效** —— 去 Server酱³ 后台重置，把新 key 写进那个文件（第一行 key、第二行 uid）。
   **这是唯一必须由用户本人完成的事项**（安全项）。⚠️ 2026-11-09 用户明确表态：
   "serve酱不急，那个几乎没有额度啥的，安全的很，我那小仓库肯定想让人看到都难" ——
   **按用户判断不急，别催**；但重置动作本身仍只能由用户本人在后台完成。
4. **Windows 更新改成不自动重启**（蓝屏根因链条 = 更新→重启→18 分钟后显卡驱动炸）。
5. **Linux 移植**：用户暂缓。障碍全在启动层（bat/计划任务/COM），依赖层有 manylinux 轮子。
   清单见 `docs/跨平台.md`。**不建议仅为"更稳"重装** —— 实测 45 天仅 1 次蓝屏，且是 GPU 驱动。
6. `tools/resync_state.py` 未建（状态库把已归档产物标 `missing` 终态，若需重建索引可做）。
7. **11-16 修复项里"需要真实开播才能验证"的部分**（当前无主播开播，只能静态+单测覆盖）：
   实时上传/渲染全链路、L-14 判重、L-17 孤儿 ffmpeg 竞态。下次有分段落盘时对着日志
   确认三件事：`livesegment` 每段只出现一次、停止后 `streamgears/ffmpeg` 进程归零、
   弹幕版上传后源视频按时清理。
8. **旧孤儿文件待人工确认**：`[正在录制]掉了颗兔牙-20261103-002037-Part001.ass`（0 字节，
   11-03 遗留）、`直播回放/[正在录制]test-20261128-221610-Part000.flv`（0 字节，test 任务
   残留）。两个都是 0 字节无内容，建议直接删；`rename_orphans.py` 会把它们登记成待渲染，
   对 0 字节文件没意义。守护脚本已改成忽略这类死文件（0 字节或 15 分钟没动），
   不会再因为它们永远等不到"空闲"。
9. ~~等一次重启~~ **✅ 2026-11-29 01:02 已完成**：`restart_when_idle` 判到空闲后自动重启，
   启动日志 `代码版本: 2026.05.01 @ 29663b5`，切段容差与静默切段已生效。
10. ~~删 vvu 508MB 坏 ts~~ **✅ 用户已删**（11-28 16:52 清空目录），状态库那条已随对账
    标 `lost`。
11. **记录期守护的长期观察**：11-28 首日切了 4 段全部正确（自信饼饼子 2 次真降档、
    uu萌 2 次 8px 抖动误切，已在 `d4c00ac` 修）。重启生效后留意 `切段` 日志频率，
    正常预期是每天 1~3 次；若某任务频繁切，说明该路流抖动大，可把
    `advanced_video_args.segment_on_resolution_change` 单独关掉，交给渲染端缩放兜底。
12. **11-29 复审修复的观察点**（下次开播/渲染时顺手对一眼）：
    - 接口抖动时日志应出现 `Onair 查询抛异常` / `直播状态查询失败`，而**不再**紧跟
      `liveend` 与新的 sess_id（一场直播不该被切成两场）；
    - 渲染失败留下的半截弹幕版应停在 `failed`，不再每次重启在 `failed`/`rendered`
      之间跳（`状态已对齐：xxx 早前判定失败，保持 failed`）；
    - 开录 5 分钟内换档会打 `暂不切段（录满 5 分钟后再切）`，之后应看到一次
      `清晰度换档` 而不是"什么也没发生"。
13. **插件注册时序修复要等下次重启才生效**（`@99a5782` 只改了代码，当前进程是 21:46
    起的旧代码）。下次重启后看启动日志：`Unknown target 'cleaner'` 应该**彻底不再出现**，
    且 cleaner 会是第一个 `Plugin cleaner started.`。若仍有，说明 `_rearm_pending`
    还有别的入口绕过了登记。


---

## 7. 命令速查

```bat
:: 启动 / 停止 / 重启（改完代码用重启）
Start_DMR.bat          :: 启动（守护循环，崩溃自动重拉）
Stop_DMR.bat           :: 优雅停止（ffmpeg 写完当前段并改名）
Restart_DMR.bat        :: ★ 一键重启：停守护→优雅停→清残留标志→拉起→验证
Doctor.bat             :: 体检（--export 出诊断包）
Check_After_Reboot.bat :: 重启后自检
Add_Room.bat           :: 加主播（读剪贴板，自动取名）
Watch_DMR_Log.bat      :: 看实时日志
```

```bat
:: 工具（都在 .venv\Scripts\python.exe 下跑）
python tools\purge_task_state.py --apply     :: 停用主播后清状态库（默认预览）
python tools\rename_orphans.py --apply       :: 孤儿 [正在录制] 分段登记（下次启动自动改名+渲染+上传）
python tools\clean_sources.py [--apply]      :: ★ 清滞留源视频（默认预览；24h 队列保护 + 24h 后悔期）
python tools\fix_stuck_artifacts.py [--apply]:: ★ 修"卡在 rendering/uploading"的产物记录（按磁盘事实对账）
python tools\fix_state_payload.py [--apply]  :: ★ 修状态库载荷的非法 JSON 转义
python tools\restart_dmr.py --dry-run        :: 看重启将影响什么
python tools\restart_when_idle.py --status   :: 查"等录制结束自动重启"守护状态（--dry-run 只看判定）
python tools\audit_cloud.py                  :: 云端 vs 本地对账
python tools\build_index.py                  :: 重建录播索引页 index.html
python tools\push_all.py [--apply]           :: ★ 一条命令推两个仓库（默认预览）
python -m DMR.notify                         :: 实测通知链路
python -m unittest discover -s unit_tests -t .   :: 670 个测试
python tools\check_imports.py                :: 模块导入完整性
python tools\check_undefined_names.py        :: 未定义名字
```

**停止某个主播**：① 配置挪进 `configs/temp/`（DMR 不递归加载它）
② 跑 `tools/purge_task_state.py --apply`（自动备份 .db，只删状态库行，**不碰磁盘录像**）。

---

## 8. 外部依赖与账号

| 依赖 | 用途 | 备注 |
|---|---|---|
| ffmpeg / ffprobe | 录制、渲染、探测 | `C:\User Program Files\FFmpeg\bin\`（不在 PATH，走 toolsmgr 找） |
| rclone | 上传 | `cd2:` = CD2 的 WebDAV（→百度网盘）、`123pan:` = 123云盘。配置在 `%APPDATA%\rclone\rclone.conf`（含密码，别提交） |
| CD2 (`clouddrive.exe`) | WebDAV 网盘通道 | **以 Windows 服务运行**。若它挂掉上传会失败（进 `failed_uploads.json`，不丢文件），修好后重试补传 |
| biliup | B 站投稿 | 可选 |
| stream-gears | B 站流下载 | 依赖 wheels，注意平台匹配 |
| Server酱³ | 微信通知 | **key 不在代码里**（2026-11-03 起）：`.login_info/notify_key.txt`（第一行 key、第二行 uid）或环境变量 `DMR_SCT_KEY` / `configs/global.yml` 的 `notify.sct_key`。该目录已 gitignore |
| 桌面快捷方式 8 个 | 启动/重启/停止/日志/加主播/重启后检查/体检/推送 | `tools\install_desktop_links.py` 幂等重建 |

> ⚠️ **Server酱 key 曾硬编码在 `notify.py` 里并进了 git 历史**（公开仓库可见）。
> 代码已改成读配置，但**旧 key 必须去 Server酱³ 后台重置**才作废。

**本机实测版本（2026-11-29 核对，换机器/升级后请刷新这张表）**

| 组件 | 版本 | 备注 |
|---|---|---|
| Python | **3.11.9**（`.venv`） | `requirements.txt` 故意不钉版本，实测 3.9~3.13 可用 |
| ffmpeg | **n9.0.2**-22-g46d8f462ee（2026-10-01，gcc 16.2.0） | 要带 `hevc_qsv`（Intel QSV）—— 渲染端 `vencoder: hevc_qsv` 依赖它 |
| rclone | **v1.75.1** | `cd2:` / `123pan:` 两个 remote |
| stream-gears | 0.2.4 | B 站流下载 |
| biliass | 2.3.1 | 弹幕 XML → `.ass` |
| streamlink / yt-dlp / yutto | 8.1.0 / 2025.12.8 / 2.1.1 | 备用流源 |
| requests / aiohttp | 2.32.5 / 3.13.3 | 通知走 requests（Windows 自带 curl+Schannel 握手会失败，别换回去） |
| PyYAML / lxml / protobuf | 6.0.3 / 6.0.2 / 6.33.3 | 配置、解析、弹幕协议 |
| quickjs / jsengine | 1.19.4 / 1.0.7.post1 | 抖音 webmssdk 签名 |
| biliup | **本机未安装** | 可选；B 站投稿走内置 `DMR/Uploader/biliwebapi.py`，不依赖它 |

---

## 8b. 想把项目"交给"别人 / 另一个 AI 时怎么做

生产目录持续在涨（2026-11-09 实测 **F 盘用 123 GB / 14%**，原视频约 46G、
弹幕版约 76G），不能直接打包发。三种方式：

| 方式 | 命令 | 说明 |
|---|---|---|
| **瘦身包（推荐）** | `python tools\make_handover_bundle.py` | 出 `F:\DanmakuRepo-交接-<时间戳>.zip`，约 **4.2 MB / 505 文件**，含完整 git 历史、全部文档、源码、工具脚本、脱敏后的任务配置。自动自检"包内无明文 key" |
| 直接给文件夹 | `python tools\make_handover_bundle.py --out-dir D:\handover` | 同上但解压成目录，本地给 AI 读更方便 |
| 只给仓库 | clone `github.com/SylvanLee205/DanmakuRepo` | 只有代码，**不含 configs/**（用户配置不入库）、不含状态库 |

**接手方的第一句话**（不管是哪个 AI）：

> 接手 DanmakuRepo 项目。先读仓库根的 `HANDOVER.md` 和 `AGENTS.md`，
> 再读 `docs/maintainer-log.md`。改代码前看完 HANDOVER.md 第 4 节的铁律
> 和第 5 节的坑速查表。

`AGENTS.md` 是给 AI 工具的入口约定（Codex / Cursor / Claude Code / Cline 等
会自动读仓库根的 AGENTS.md），`HANDOVER.md` 是给人看的完整交接文档。


---

## 9. 禁止事项（红线）

- ❌ 不要 `rm` / `rmtree` 删用户的录像、配置、状态库
- ❌ 不要把 `configs/`、`rclone.conf`、Server酱 key 提交进 git
- ❌ 不要改 `DMR/` 包名或日志前缀 `DMR-*.log`
- ❌ 不要在无人值守路径里用 `input()`（会挂死）
- ❌ 不要删 `直播回放/弹幕版/**` 下的任何文件
- ❌ 不要用 `except: pass` 掩盖错误
- ❌ 不要硬编码盘符/绝对路径（新代码一律走 `DMR/paths.py`）

---

## 10. 怎么把这次改动推上去

```bat
python tools\push_all.py            :: 预览（默认）
python tools\push_all.py --apply    :: 实推：公开 main + 私有完整副本快照
```

`main` 有未提交改动时它会拒绝推。网络不稳时 GitHub 推送可能被代理掐断（TLS eof），
**重试即可**；提交在本地是安全的。验证：`git status -sb` 看 ahead/behind。

---

*本文件由上一位维护者（AI 助手）在 2026-11-03 凌晨交接时写就。
后续维护请在 `docs/maintainer-log.md` 续写，并同步更新本文件的"当前状态快照"。*
