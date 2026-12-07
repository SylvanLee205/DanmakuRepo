# 更新说明

> 面向使用者。相关文档：
> [项目当前状态](project_state.md) ·
> [维护记录（技术明细）](maintainer-log.md) ·
> [待办清单](TODO.md) ·
> [返回 README](../README.md)

---

## 审查修复批次：任务丢失、清理中断与孤儿进程（2026-12-07）

一轮运行态体检 + 全仓代码审查后，**确认并修复 6 条**、**判定误报 2 条**。
全部改动通过 **691** 个单元测试（基线未变）。

修复的 6 条：

- **空文件列表不再静默丢任务** —— 上传任务若 `files` 为空，原来会抛 `IndexError`
  被消息线程吞掉：任务既不进上传队列、也不进"待重试"清单，那些产物**永远不会被重传、
  也永远不会被清理**，只是悄悄占着磁盘。现在显式判定并打 error 日志，标明来源与请求号。
- **任务启动失败会回滚登记** —— `engine.add_task` 原来在 `task.start()` 抛异常时
  仍把任务留在 `task_dict` 且标记为已启动，于是这个任务名会一直是个"可达目标"，
  发给它的消息被投进一个永远没人消费的队列（比直接丢弃更难查）。现在与 `add_plugin`
  一样回滚。
- **清理规则缺字段不再拖垮全局** —— `_check_for_clean` 是全量遍历所有分组的，
  原来 `arg['method']` / `arg['delay']` 是裸下标，**任何一个分组配置写漏字段就会
  KeyError 中断整轮清理**，后面的分组全部不再清理。现在缺字段按默认值兜底并打警告。
- **引擎停止时的遍历竞态** —— `engine.stop()` 遍历 `plugin_dict.keys()` 未做快照，
  并发 `add_plugin` 会 `RuntimeError: dictionary changed size during iteration`
  （上传器一侧同类问题早已修过，这里漏了）。改为快照遍历。
- **上传子进程不再变孤儿** —— `call_subprocess` 的 `finally` 原来只注销登记、不管子进程，
  当 `wait()` 抛的是超时以外的异常（线程被中断、上层放弃）时，rclone 会继续跑成孤儿：
  继续占带宽，而 DMR 已判它失败并可能重试 → 重复上传。现在统一 kill 并 wait 回收句柄。
- **状态库备份回退路径补上 WAL** —— `tools/fix_stuck_artifacts.py` 与
  `tools/fix_state_payload.py` 优先用 SQLite 在线备份 API（这条路径本来就安全），
  但回退到 `shutil.copy2` 时只拷 `.db`：WAL 模式下最新数据在 `-wal` 里，
  拿到的是上次 checkpoint 的旧状态。现在回退会连 `-wal`/`-shm` 一起拷，**拷不齐就中止，
  不带着坏备份去改库**。

判定误报的 2 条（不改，留档以免后人重犯）：

- **`src_video_pre` 的重复清理不是 bug** —— 曾照搬 `src_video` 的写法给它加
  `status != 'cleaned'` 防重，**这是错的**：单测
  `test_w_srcpre_cleans_replaced_original_when_cleaning_src_video` 明确要求
  「已标 cleaned 也要随 `src_video` 一并清理」，因为它是**被替代**的原始流，
  跳过就会永久滞留磁盘（与历史上 42.9 GB 源视频滞留同一类）。代价是同一路径可能被
  重复提交删除，Cleaner 侧幂等、仅产生日志噪音，属既定取舍。
- **「生产环境缺 fontTools / 双实例僵死」是误判** —— `.venv\Scripts\python.exe`
  在 Windows 上是 launcher stub，会再拉起基础解释器，**stub + 真身是同一个实例的
  两个进程**（内存小、零 CPU 属正常等待）。主进程加载的模块全部来自
  `.venv\Lib\site-packages`，环境正常。**判断 Python 环境要看模块实际加载路径，
  不能看命令行里的 exe 路径。**

---

## 启动噪音修复：`Unknown target 'cleaner'`（2026-11-29 晚）

开机日志里会闪一条 `Unknown target 'cleaner' ... 消息已丢弃`，之后整晚不再出现。
真因是插件"**先开始干活、后登记成可达目标**"：`Cleaner` 启动时立刻重派
`pending_clean.json` 里挂着的延迟清理，清理完成的回包 `target='cleaner'` 是发给自己
的，而那一刻它还没进 `plugin_dict`，于是被判成未知目标丢掉 —— 连带的产物状态回写
（`src_video → cleaned`）也一起丢，要等下次启动对账才补回来。

改法：登记提前到 `start()` 之前；`enabled_plugins` 把 cleaner 提到最前（它是纯消费者，
只删文件、只记延迟队列，不依赖其他插件）。同时加固两处：未知插件名不再往下走
（原来会拿未定义的变量去 `start()`），插件启动抛异常时回滚登记。

新增 2 个回归用例，测试总数 **684 → 686**。

---

## 审查修复批次：状态对账、录制守护与工具脚本（2026-11-29）

一轮全仓只读复审提出约 20 条问题，逐条回源码核验后**确认并修复 19 条**、
**判定误报 3 条**。全部改动通过 684 个单元测试与 `doctor` / 静态检查。

**最要紧的三条（都会造成实际损失）**

1. **残缺弹幕版在重启间来回翻**：渲染被杀后留下的半截 mp4（<30MB）被判
   `FAILED`，同一轮里又被"磁盘上有文件"改回 `RENDERED`，下次重启再翻回来 ——
   永远走不到重新渲染，日志每轮重复。现在库里是 `FAILED` 就保持 `FAILED`
   （文件按你的要求留着，等人处理），已上传（`UPLOADED`）的也不会因为
   24 小时待删清单里查不到而被打回重传。
2. **接口超时被当成"已下播"**：`Onair()` 在风控/超时时返回 `None`，原代码
   `if not Onair()` 把它当确认下播 —— 清零重试计数、累计下播等待，到点就把
   一场直播切成两场。现在三态区分：`True` 在播 / `False` 确认下播 /
   `None` 状态未知（等下一轮，不切场次）。
3. **跑一次导入检查可能删掉线上源视频**：`tools/check_imports.py` 会实例化
   Cleaner 做"真实清理测试"，而 Cleaner 构造时会把 `logs/pending_clean.json`
   里到期的条目重新提交删除。现在构造支持 `rearm_pending=False`，该脚本已改用。

**录制侧**

- 坏流体检（解码 45 秒）移到后台线程：原来同步阻塞主循环，期间不消费 ffmpeg
  输出，15 秒无输出判定可能误伤；现在 `poll()` 只查结果。
- 开录 300 秒内检测到的换档原来被"暂不切段"直接吞掉（SPS 已去重，过了 300 秒
  也不会再报）。现在挂起，录满 5 分钟立刻切。
- `restart_interval` 配成 `[最小, 步长, 最大]` 时不再被硬编码覆盖成 `(0,10,60)`。
- 行缓冲加锁，`_log_lines.remove()`（O(n) 且值重复时删错行）改成 `popleft()`。
- TS 解析支持失步重对齐、剥离 H.264 防竞争字节（`00 00 03`）。
- `min_video_size` 丢弃过小分段时，同时删掉状态库里那条"进行中"记录
  （原来会留下指向已删文件的残留）。

**状态库与对账**

- `dm_video` 的 `UPLOADING` 降级到 `RENDERED`（而不是 `RECORDED`）：
  后者会豁免磁盘校验，无 moov 的残缺成品永远查不出来。
- `set_artifact_path()` 不传 `part_path` 时沿用旧值（显式传 `None` 才清空）——
  原来每次同步弹幕路径都会把 `.part` 记录抹掉。
- 重试映射（`retry_requests.json`）写盘改为「加锁 + 与磁盘合并 + 记录删除项」：
  45 个任务共用一份文件，原来谁后写谁覆盖。顺带修掉一个死代码 ——
  初始化成空 dict 导致**从未从磁盘读回**，"跨重启认领重试"其实没生效。
- `onRenderEnd` 的分组找不到时也先做一次重试认领（原来提前 return，兜底永远走不到）。
- `encode_video_info(str)` 返回可 JSON 化的 dict（原来返回带 `datetime` 的 dict，
  调用方 `json.dumps` 直接 TypeError）。
- 清理前检查槽位 `wait` 是否为空（还有未完成子任务时不删源）。

**工具与配置**

- `audit_cloud.py` 用**脱敏后**的云端目录名查清单（`鱼子🔅` → `鱼子`），
  含 emoji 的主播不再被判成"云端没有文件"跳过。
- `clean_sources.py` 的 `.ass` 现在能对上状态库（用同名视频路径回查），
  不再永远"状态库无该分段的记录"。
- `Push_All.bat` 改回 CRLF（原来纯 LF，违反批处理铁律）。
- `DMR-蓝羊羊不懒.yml` 修正缩进：`dm_template` / `advanced_dm_args` 原来挂在
  `dm_filter` 下面，导致"隐藏用户名前缀"和 `dm_auto_restart: 300` 从未生效。
- `source_health_check` 现在真的能关：它写在 `render_args.dmrender` 顶层，
  会落进 `**kwargs` 而不是 `advanced_render_args`，开关一直是默认值 True。
- `default.yml` 的 `upload_args.custom` 去掉重复的 `realtime`，
  把被写进注释行尾的 `retry: 3` 恢复正常键。
- 抖音 `Onair` 不再重复传 `web_rid` 参数；`stream_type` 恢复可配置（原来写死 flv）。
- B 站上传 `submit()` 处理 `code=10010` 时不再裸 `raise`（必报
  "No active exception to reraise"）。

**判定为误报（未改）**

- `source_health_check` 不是"层级写错导致读不到"，而是它压根不在
  `advanced_render_args` 里（见上，已按真实原因修）。
- `_is_valid()` 的 `-1` 时长：`_probe_size_duration` 已把异常收敛成 `None`，
  且生产配置是 `on_interrupted_file: keep` / `on_unusable_file: skip`，
  不存在"探测失败就删文件"的路径。
- 坏流分段仍会登记并派发渲染：这是**有意为之**的双保险 —— 文件留在磁盘可人工
  核对，渲染端的源体检会再拦一次。现在日志会明说"本段已判定为坏流，仍登记"。

---

## 录制质量守护：整段花屏与局部"画中画"（2026-11-28，未发布）

**背景**：成片里出现过两种画面事故，成因完全不同 ——

- **整段花屏**：取流重试"成功"但拿到的是无效流。源 ts 1088x1920 共 8160 个宏块，
  其中 7632 个（93.5%）损坏，而 TS 容器本身完好（不是录制写坏）。
- **局部"画中画"/接缝**：直播中途换清晰度档，一个 ts 里出现两种分辨率。
  渲染时编码器按首帧尺寸初始化，libx264 直接崩，hevc_qsv 会把小图写进大画面
  左上角、其余留旧帧 —— 成品码流合法，所有探测都通过，只有人眼看得出。

**现在的行为**

| 环节 | 做什么 | 默认 |
|---|---|---|
| 录制中 | 开录 75 秒后解码 45 秒体检，宏块错误 ≥15 次就结束本段、立即重连（只丢约 30MB 垃圾） | 开 |
| 录制中 | 每 10 秒扫 SPS，发现分辨率换档就结束本段，用新分辨率重录（一次断 1~2 秒） | 开 |
| 渲染前 | 解码头 40 秒 + 中 30 秒 + 尾 30 秒，坏源直接判失败，不产出成品也不上传 | 开 |
| 渲染时 | `output_resize` 留空时统一到源首帧尺寸（不再用 `-noautoscale`），杜绝尺寸错乱 | 开 |

**新增配置**（不写则用默认值，可单独关）

```yaml
download_args:
  advanced_video_args:
    discard_bad_stream: true            # 坏流体检 → 切段重连
    segment_on_resolution_change: true  # 换清晰度档 → 切段重录
render_args:
  dmrender:
    source_health_check: true           # 渲染前源体检
```

**要知道的副作用**

- 换档切段会让该场直播**多出一个分段**（每个分段仍是一次独立渲染/上传）。
- 段长不足 5 分钟不切、一小时内切满 6 次就不再切（交给渲染端缩放兜底），
  避免平台抖动时产生大量碎片。
- 宽高差 ≤16 像素（一个宏块）视为同一档 —— 1088x1920 与 1080x1920 只是 SPS
  裁剪标志不同，画面一样，不会白切。
- 渲染统一尺寸的代价是每帧一次 swscale；源尺寸没变时基本直通。
- **要重启才生效**（`DMR/` 下代码无热加载）。

**实战验证**：上线后 reconciler 补派的 vvu 11-27 17:08 坏源被渲染前体检当场拦下
（190 次宏块错误），产物落 `failed` 不再重试；正常分段同期 0 次错误。

---

## 状态持久化与可靠恢复（重点）

**解决的核心问题**：程序重启后，"哪些分段录完了、传没传、清理没有"不再丢失。

- **新增状态库**（`logs/dmr_state.db`，SQLite）。录制场次、每个分段的产物、上传组
  归属都会落库。首次运行自动创建，默认配置无需修改。
- **重启后自动继续处理**：上次没上传、没渲染完的分段会在启动时被重新送回处理链
  （渲染 → 上传 → 清理），不再需要人工翻找。
- **录到一半的文件不再无人认领**：进程中途退出留下的 `[正在录制]xxx-Part000-*.mkv`
  会在重启时自动**改名**并继续上传。
- **同一场直播仍进同一稿件**：重启后复用已记录的稿件 id，新分段追加为分 P，
  不会把一场直播拆成多个稿件。

**安全边界**

- 已上传 / 已清理的产物**永不重跑**，不会重复投稿。
- 校验未通过的中断产物**不自动处理**，避免上传不完整文件。
- 判定不依赖 ffprobe：文件名带 `[正在录制]` 标记 **且** 大小达标（默认 30MB）即视为正常。
- 若状态库中存在当前配置里没有的任务，程序会**拒绝启动**并给出指引 —— 防止误删历史进度。

**新增配置**（不写则用默认值）

```yaml
state:
  db_path: logs/dmr_state.db

recovery:
  on_interrupted_file: ask      # 录到一半的文件：ask(默认) / keep / discard
  resume: true                  # 重启后是否自动继续处理未完成的产物
  on_unusable_file: skip        # 不满足恢复条件时：skip(默认，保留文件) / discard / ask
  min_valid_size_mb: 30         # 「录到一半的文件是否可信」的大小阈值（MB）
  stale_after: 604800           # 非终态产物超过此时长无进展则抛弃（秒）
```

---

## 修复

### 上传成功却"记不上账"、清理不触发（重要）

B站稿件**已上传成功**，但状态库里大量产物停在"已录制/上传中"，自动清理不再执行。

根因：上传器回包的消息目标缺少 `replay/` 前缀，被引擎**静默丢弃**，
导致"上传完成"事件从未被处理。现已改为**不再依赖该前缀**，并顺带修复：

- 任务名含 `/` 时会被截断；
- 插件名可能被同名任务遮蔽；
- 路由失败时日志缺少发送方与事件名（现可定位）。

### 其他

- **cookies 过期导致上传失败**：上传器实例长期复用，期间重新登录后实例内旧 cookies
  会失效。现改为**每次上传前重新读取** cookies 文件；读取失败保留原 cookies 继续尝试。
- **非实时上传崩溃**：所有分段都短于 `min_length` 时抛 `IndexError`，中断整个事件处理。
- **未清理的文件被当作已清理**：清理状态被无条件设置，导致状态提前释放。
- **引擎在未启动时调用 `stop()` 崩溃**。

---

## 优化

**下载引擎内存占用**（实测数据）

- `Popen` 的管道缓冲参数导致每个子进程多占 **约 190MB** 内存 —— 改为行缓冲。
- ffmpeg 输出队列无上界，生产快消费慢时 10 秒可积压 150 万行、内存 **+800MB** —— 加上界。
- streamlink 日志文件整体读入（56MB 日志峰值 170MB）—— 改为只读尾部，峰值降到 **0.13MB**。

---

## 新增

- **斗鱼登录态取流**：新增 `douyu_watch_cookies`，可获取**长期有效的原画流**
  （不再 5 分钟后失效）。cookies **只用于取流**，开播判断与房间信息始终匿名。
- **XML 弹幕支持**：渲染器与虚拟录制可直接处理 B站格式的 `.xml` 弹幕
  （需额外安装 `dmconvert`；本程序自行录制的 `.ass` 不受影响）。
- **测试基座**：新增 `unit_tests/`（**430+ 用例**，仅用标准库，零新增依赖）。

运行测试：

```bash
python -B -m unittest discover -s unit_tests -t .
```

---

## 配置基准补齐（`DMR/Config/default.yml`）

配置基准（`default.yml`）此前**缺少若干代码已支持的键**，导致这些功能**无法通过配置文件设置**
（键不在基准里就无法被用户配置覆盖）。现已补齐：

- **`download_args.virtual`**：虚拟录制的完整参数段（此前基准里根本没有这一段）。
- **`upload_args.custom.realtime`**：自定义上传**必须启用**，此前基准里缺失，
  照文档配好也会因为该键为空而不生效。
- **`upload_args.bilibili`**：补充 `charging_pay` / `is_only_self` / `hires` /
  `open_subtitle` / `no_disturbance` / `sort_videos` / `epid` / `credits` / `extra_args`
  （主要供 `biliwebapi` 引擎）。
- **`webservice_kernel_args`**：补充 `port` / `host` / `force_login` / `username` / `password`。
  ⚠️ `host` 默认取 **`127.0.0.1`（仅本机）**，而不是 `0.0.0.0`：默认凭据是 `admin/admin`，
  绑定到 `0.0.0.0` 会把管理界面暴露给同网段所有人。如需外部访问请先改密码。
- **`download_args.live.advanced_video_args`**：补充 `max_fn_length` / `min_video_size` /
  `min_video_duration` / `restart_interval` / `streamlink_quality` / `bili_force_origin`。
- **`download_args.live.dm_filter.dm_type`**、**`download_args.live.sync`**。
- **修正键名**：`dmr_engine_args` 曾写 `dynamic_config_path`，而代码读取的是 `config_path`
  —— 按基准改这一项**不会生效**。现已改为 `config_path`。

`configs/global.yml` 与 `default.yml` 现在内容一致，可作为完整配置参考。

---

## 升级注意

1. **无需修改配置**：新增的 `state` / `recovery` 段都有默认值。
2. **首次运行会创建状态库**（`logs/dmr_state.db`）。它记录未完成的进度，
   **删除等同于放弃全部未完成工作**。
3. **旧版本遗留的 `[正在录制]` 残file**：新版会在重启时自动改名并继续上传，无需人工处理。
4. **旧版本因上述路由缺陷卡在"上传中"的记录**：超过 7 天无进展后自动标记为跳过，
   其场次随后回收，同样无需人工干预。
5. **若你改过 `dmr_engine_args.dynamic_config_path`**：该键从未生效，请改用 `config_path`。

---

## 项目更名为 DanmakuRepo（2026-11-02）

项目名从 `DanmakuRender-AutoUp` 改为 **DanmakuRepo**（Danmaku Media Repo，
弹幕媒体归档库）。**缩写仍是 DMR**，因此绝大部分标识符刻意保持不变，
升级不需要改任何配置。

**改了**

- README / 文档叙事、GitHub 仓库名
- Python 类名 `DanmakuRender` → `DanmakuRepo`（17 处引用，纯机械替换）
- 计划任务：`DanmakuRender_Boot` → `DMR_Boot`，`DanmakuRender_SessionWatch` →
  `DMR_SessionWatch`，`DanmakuRender_Desktop` → `DMR_Desktop`，
  `DanmakuRender_云端上传审计` → `DMR_云端上传审计`，
  `DanmakuRender_配置快照` → `DMR_配置快照`
- 登录启动项：`DanmakuRender_AutoUp.cmd` → `DMR_AutoUp.cmd`

**刻意没改**（为了不动生产路径、也为了保留上游合并基准）

| 保留项 | 原因 |
|---|---|
| 代码包名 `DMR/` 与全部 `from DMR...` import | 缩写巧合，改了要动 363 处 import 和 120 个文件 |
| 配置键 `dmr_engine_args` | 三层配置合并的顶层键，改了偏离上游基准 |
| 日志前缀 `DMR-*.log`、桌面脚本 `DMR-*.bat`、任务配置 `DMR-*.yml` | 同上，且都只是缩写 |

> 当时还保留了项目目录 `F:\DanmakuRender_AutoUp`。**同日晚些时候已一并改名**，
> 见下面《项目目录改名为 `F:\DanmakuRepo`》。

**升级注意**

- 如果你**手工**创建过 `DanmakuRender_*` 计划任务，需要按上表改名，
  否则 `Fix_Boot_Task.bat` 会新建一个 `DMR_Boot`，两个开机任务并存会双启动。
- 已有安装的旧任务不会自动迁移，脚本也不会去找旧名字。

---

## 项目目录改名为 `F:\DanmakuRepo` + 分支整理（2026-11-02）

### 目录改名

生产目录从 `F:\DanmakuRender_AutoUp` 改为 **`F:\DanmakuRepo`**，
代码里最后一个旧名字也清掉了。

改了这些地方（漏一个就跑不起来，逐项都验证过）：

| 位置 | 内容 |
|---|---|
| 代码与脚本 | **205 处**硬编码路径，涉及 **133 个文件**（`tools/*.py` 的 `UP` 常量、`*.bat`、`*.ps1`、文档） |
| 计划任务 ×5 | `DMR_Boot` / `DMR_Desktop` / `DMR_SessionWatch` / `DMR_云端上传审计` / `DMR_配置快照` 的动作与工作目录 |
| 登录启动项 | `DMR_AutoUp.cmd` 里的 `cd /d` |
| 开机任务模板 | `tools/boot_task.xml`（UTF-16，`<Command>` 路径） |
| git worktree | 两个 worktree（`-prodsync` / `-full`）迁移到新路径后重建 |
| 桌面脚本 | 7 个 `DMR-*.bat` 里的 `cd /d` |

**操作顺序**（关键是先停守护，否则 30 分钟后会话 0 会从旧路径把 DMR 拉起来）：
优雅停止 DMR → 停 session 0 开机守护 → 移除 worktree → 移目录 → 批量替换 →
重建 worktree → 改计划任务 → 改启动项 → 启动验证。

**踩坑**：PowerShell 变量名不区分大小写，`$new` 和 `$NEW` 是同一个变量。
循环里用 `$new = $xml.Replace($OLD, $NEW)` 会把 `$NEW` 覆盖成 XML，
下一次迭代就拼出畸形 XML（报"任务 XML 格式错误"）。改用 `$oldPath` / `$newPath`。

### 分支整理

- `prod-sync` → **`main`**（并设为默认分支）。`prod-sync` 是内部术语，
  `main` 才是任何人/AI 打开仓库时的默认落点。
- `v5` 保留不动：它是 fork 锚点，删了只会失去"上游原样长什么样"的参照。
- 打 **tag `v6.0.0`**：标记"改名 + 文档重构 + 目录改名"这一版。
  ⚠️ **该 tag 已作废**：它误打在 `master` 上，源码包里完全没有
  `configs/global.example.yml` 等示例配置，下载下来不知道怎么配。
  请改用 **v6.1.0**（tag 打在 `main`），见 `docs/RELEASE-v6.1.0.md`。

### 推送方式

新增 `tools/push_all.py`：一条命令推两个仓库（公开脱敏 + 私有完全体），
默认预览。桌面 `DMR-推送全部.bat`。详见 README 第九节。

---

## 代码不再依赖固定路径：克隆到任何目录都能跑（2026-11-02）

**解决的问题**：原来 117 个 `tools/*.py` 里写死 `UP = r'F:\DanmakuRepo'`。
把仓库克隆到别处时，这些脚本会去操作 `F:\DanmakuRepo` ——
那儿没有项目就报错，**那儿恰好有另一个副本就是静默操作错对象**。

实测复现（改之前）：在克隆目录里跑 `tools/stop_dmr.py --dry-run`，
它列出的是 `F:\DanmakuRepo` 那个真实实例的进程。

改法：

| 位置 | 做法 |
|---|---|
| `tools/*.py`（117 个） | 顶部插入 `_PROJECT_ROOT = dirname(dirname(abspath(__file__)))`，字面量改用它 |
| 兄弟目录（`-full` / `-prodsync`） | `_PROJECT_ROOT + '-full'` |
| `Start_Render.bat` / `Install_Boot_Task.bat` | `cd /d "%~dp0"`、`%~dp0Run_DMR.bat` |
| `Fix_Boot_Task.bat` | 把 `boot_task.xml` 里的项目根改写成**当前实际路径**再导入（写临时文件，不动仓库里的模板） |
| `dmr-status.ps1` / `install_session_tasks.ps1` | `$root = Split-Path -Parent $PSScriptRoot` |
| 生成 bat 的工具（3 个） | 内嵌模板改用 `%~dp0`（那里不能塞 Python 变量） |

**注意**：进程发现仍然是全局的（按命令行匹配 `main.py` / `Start_Render`），
所以同一台机器上跑两个副本时，`stop_dmr.py` 会看到两边 —— 这是设计如此
（它本来就是"停掉这台机器上的 DMR"）。

验证：克隆到 `F:\_porttest` 后，5 个工具报告的 `_PROJECT_ROOT` 全是
`F:\_porttest`；`clean_skipped_backlog.py` 找的是克隆目录自己的状态库。
全项目只剩 1 处绝对路径，是 `Fix_Boot_Task.bat` 里"要替换的搜索串"，本就该在。

---

## README 成为唯一入口，文档收敛（2026-11-02）

**目标**：即使生产机报废，从 GitHub 克隆下来读一份 README 就能完整接手 ——
知道它干什么、怎么跑、哪些坑会咬人、出事了怎么救、为什么代码长成这样。

- **README 重写为完整交接文档**（11 节）：名称约定 / 功能 / 架构与目录 /
  从零部署（含灾难恢复）/ 日常操作 / **十个必须知道的坑** / 急救表 /
  运维工具 / 测试与改动纪律 / 已知未修问题 / 历史沿革。
  不再与上游逐项对比"优势"，只讲本项目自己的功能与事实。
- **删除 `docs/交接.md`**：内容已并入 README，避免两份文档各自漂移。
- **`docs/与上游的差异.md` → `docs/archive/`**：降级为溯源材料，
  正文只在 README 历史一节保留一段结论。
- **新增 `docs/archive/README.md`**：22 篇归档的逐篇清单（GitHub 打开目录即可见）。
- 结果：仓库根目录只有 1 个 md；`docs/` 从 10 篇降到 7 篇；
  接手要读的入口从"README + 交接"两份变成 README 一份。

---

## 弹幕字符导致整场渲染失败：三个真凶与字形安全清洗（2026-11-02）

**解决的核心问题**：弹幕里出现某些字符时，整场渲染会失败，日志只有一条
`Assertion ((dst_linesize) >= 0 ? (dst_linesize)) >= bytewidth failed at
libavutil/imgutils.c:351`。DMR 自带的「硬件编码失败就降级软件编码」救不了它
—— 根因不在编码器。

排查发现**三个互不相干**的真凶（详见
[排查记录-20261102-渲染崩溃三个真凶.md](排查记录-20261102-渲染崩溃三个真凶.md)）：

1. **无字形字符**：如注音符号「ㄓ」U+3103。系统里一个覆盖它的字体都没装，
   libass 找不到字形就输出异常帧。
2. **彩色 emoji 字体**：国旗指示符 U+1F1E8、🐈🎂🌈 等会回退到 Segoe UI Emoji
   （COLR 彩色字体），libass 对彩色字形位图处理有缺陷，同样触发断言。
3. **源视频损坏帧**：录制的 ts 有丢包时，libass 输出帧的 stride 会算错
   （`width 720 > stride 640`），任何编码器都会拒绝。

**改动**

- 新增 `DMR/Downloader/Danmaku/glyphs.py`：扫系统字体建「可渲染码位表」+
  「彩色字体黑名单」，写 `.ass` 前把危险字符剔掉。判据是
  **主字体没有、彩色字体才有**的码位（主字体有字形就不会触发回退）。
  检测不可用时**原样放行**，不会把弹幕全删。
- `requirements.txt` 增加 `fonttools`（纯 Python）。**升级后需要重新
  `pip install -r requirements.txt`**，否则字形清洗不生效（会打 warning 并跳过）。
- 新增工具 `tools/rename_orphans.py`：把 `[正在录制]` 孤儿分段登记进状态库，
  让启动对账自动改名、渲染、上传。默认只预览，`--apply` 才写库，
  写前自动备份 `.db`。
- `tools/stop_dmr.py` 默认改为**优雅停止**：先请求 DMR 收尾（ffmpeg 收到 `q`，
  写完当前段并改名），最多等 180 秒，超时才硬杀。`--force` 可跳过。

**升级注意事项**

- 改的是 `DMR/` 下代码，**必须重启 DMR 才生效**（配置热加载不覆盖代码）。
- 首次运行会扫一遍系统字体建表（约 5 秒），结果按字体目录指纹缓存到
  `.temp/glyph_coverage.json`；装/删字体会自动重建。
- 已写坏的 `.ass` **不会**回溯清洗。要救某一场，需对该文件跑一次清洗后重渲
  （源 `.ts` 通常还在）。

---

## 已知问题（尚未修复）

| 问题 | 影响 |
|---|---|
| B站弹幕 `uid` 解析后未写入注册包 | 登录态弹幕功能未生效 |
| B站弹幕改写类级共享 `headers` | 跨任务可能污染 |
| `bili_dm_cookies` 无法通过配置设置 | 只能硬编码 |
| `huya_mobile_api` 参数不可配置 | 代码仍透传，配置无此键 |
| 事件注册会覆盖既有处理器 | 多处理器场景静默失效；`render/error` 等键不可达 |
| 清理链路无完成回调 | 无法得知清理是否成功；`auto_clean` 单独开启时清理不执行 |
| **hevc_qsv 硬件编码不稳定** | 长视频渲染有概率失败（2026-11-02 发现）。`-f null`/libx265 均正常，只有它崩；可能与 Arc 蓝屏 `0x113` 同源，**建议更新显卡驱动** |
| 渲染前无「有效内容占比」预检 | 源视频只录到少量内容时仍会白烧时间渲染，最后才被时长校验拒掉 |
| `DMREngine.start()` 非幂等 | 预注册插件后再次启动会抛异常（当前主流程不触发） |
