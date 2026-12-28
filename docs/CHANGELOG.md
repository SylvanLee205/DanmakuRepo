# 更新说明

> 面向使用者。相关文档：
> [项目当前状态](project_state.md) ·
> [维护记录（技术明细）](maintainer-log.md) ·
> [待办清单](TODO.md) ·
> [返回 README](../README.md)

---

## v6.2.0 —— 弹幕礼物修复、实时 WebUI 控制中心与全链路性能优化（2026-12-28）

基于 v6.1.1 完成四路全量审计与三批连续升级（详见 [RELEASE-v6.2.0.md](RELEASE-v6.2.0.md)）：

- **抖音弹幕与礼物全面修复**：修复 ACK 帧写错 `payloadType` 导致的 10~30 分钟超时断流；新增 `GiftComboAggregator`（TTL 4s）解决缺失 `repeatEnd` 时礼物弹幕被整条丢弃的问题；心跳遵循 `heartbeatInterval` 并传播异常；看门狗改用 `last_ws_time` 避免冷清房间误重连；radio 语音线路自动跳过（此前已落地）。
- **WebUI 安全加固与控制室升级**：禁用 `/api/put_message`、禁止读写删 `global.yml`、修 `tasks.html` XSS 与内联 JS 拼接、加同源 CSRF 校验与共享 dict 锁、补 `Render`/`Uploader` 重试去重；新增 `/api/metrics`、`/api/events/console`（SSE 实时日志流，自动回退轮询）、`/api/tasks` ETag `304`、概况 KPI 指标条与主播实时筛选、登录 `next` 回跳修复；升级扁平暗色控制室视觉（零渐变）；新增 `Open_WebUI.bat` / `tools/open_webui.py` 与桌面快捷方式 `DMR-打开WebUI.lnk`，重启通知自动附带 WebUI 链接。
- **性能与架构升级**：新增 `DMR/LiveAPI/coordinator.py`（51 路共享连接池、令牌桶限速、REST+WS 房间快照复用、节流刷新 `ttwid`）及 `webmssdk.js` 内存缓存，空闲内存从 ~239 MB 降至 **~75–81 MB**；`FFprobe.run_ffprobe` 按 stat 缓存、体检流式读取并提前退出（动态分辨率宏块）；`AssWriter` 改用持久缓冲句柄；轮询增加 ±15% 随机抖动。
- **数据安全与长跑稳定性**：修复 `FFprobe.get_duration()` 误减 `start_time`；`dmrender` 帧率不可修真正跳过硬件重试、软编降级清空 `hwaccel_args`、删除 `out_dur<=0` 坏产物；`SubprocessUploader` 剔除全部非 BMP 字符、缺失文件秒失败、动态保底超时防 CD2 挂死；`emergency_clean` 改为 fail-closed 并修 `failed_uploads.json` 保护匹配；`Cleaner` 同时保护 `弹幕版/` 目录并补 `fsync`；SQLite WAL 启用 `journal_size_limit=8MB` 与关闭/定期 `TRUNCATE` checkpoint；修复优雅停止消息顺序、FFmpeg `'q'` 竞争、`ReplayTask` 启动竞态、`Config` 瞬态读取锁、`LiveEvents` 内存回收与重启后重试认领。
- **文档与测试**：全面刷新 `README.md` / `HANDOVER.md` / `AGENTS.md`，新增三批回归测试（**920+ 全绿**）。

## 优化：「已启用」天青实色 vs 「已停用」灰虚线 + 控制台事件分类着色与筛选（2026-12-24）

**反馈**：上一版把「已启用」改中性灰后和「已停用」分不清了；控制台日志输出希望按渲染、事件、状态做颜色区分。

**改动**（改了 `console_tail.py`，为让后端分类生效重启过 DMR，录制已自动恢复）：
- **启用/停用强对比**（`style.css` + `tasks_manage.html` 图例）：
  「已启用」= **天青 `#38bdf8` 实色胶囊 + 实心圆点**（和「编辑」靛紫链接、绿色「录制中」色相差开）；
  「已停用」= **透明底 + 灰色虚线边框胶囊 + 空心圆点 + 灰字**，行左色条用天青/透明；图例同步更新。
- **事件分类后端统一判定**（`DMR/WebService/console_tail.py` 新增 `classify_event`）：
  每条日志带 `cat` / `cat_label` 字段。共 10 类：`record` 录制（绿）、`render` 渲染（紫）、`upload` 上传（天青蓝）、
  `danmaku` 弹幕（粉）、`monitor` 监控巡检（暗灰蓝，专门收纳「下载任务已启动 / 直播已结束」等高频低信息量事件，避免满屏误报绿）、
  `maint` 维护（清理/状态库/断点恢复）、`sys` 系统（心跳/启动/自检）、`warn` 警告（琥珀整行淡底）、`error` 错误（红整行淡底）、`other` 其他。
- **控制台 UI**（`console.html`）：`<pre>` 改为结构化 flex 行（`HH:MM:SS` 时间 + 40px 宽分类胶囊 + 正文），
  上方新增一排彩色圆点筛选按钮（全部/录制/渲染/上传/弹幕/监控/维护/系统/警告/错误），点击即筛、右侧显示「筛选出 X / Y 条」；
  全部用 `textContent` 渲染防 XSS，「清屏」同步清空当前缓冲。
- 新增 `classify_event` 与页面断言单测，全量 **892 全绿**；无头 Chrome 实测桌面/手机截图、筛选点击、无横向溢出、零 JS 异常。

## 修正：标签页图标缓存问题 + 扁平化去渐变 + 「已启用」与链接主色解耦（2026-12-24）

**反馈**：
1. 标签页 favicon 仍是旧的「D + 下横杠」（网页内 logo 已是新的）；
2. 弹幕气泡图标像聊天软件，且网页渐变元素显老气；
3. 管理页「已启用」胶囊和「编辑」链接、主题色一样都是靛蓝，不好区分。

**根因（favicon 不换）**：Chrome / Safari 会按 **favicon 的 URL 路径**长期缓存图标，只在 HTML 加 `?v=4` 对
`<link rel="icon">` 或浏览器自动请求的 `/favicon.ico` 不一定生效（之前 `/favicon.ico` 路由还没有禁缓存头）。

**改动**（改模板/CSS/静态图标；为让 `/favicon.ico` 路由禁缓存头生效重启过一次 DMR，已自动恢复录制）：
- **图标挪到全新路径 `static/appicon/`**（旧的 `static/icon-*.png`、`static/favicon.ico` 删除），
  模板里 `rel="icon"` / `apple-touch-icon` 全部指向新路径；`/favicon.ico` 与 `/manifest.webmanifest`
  路由改从 `appicon/` 读取并返回 `Cache-Control: no-store, max-age=0`。**以后换图标就换子目录名（appicon2…），彻底绕开 URL 缓存。**
- **新图标**：纯平靛蓝 `#6366f1` 底 + 三条错落滑动的圆角横条（两白一浅青 `#a5f3fc`），象征弹幕流；
  无渐变、无气泡、无播放三角、无字母。
- **全站去渐变**：`style.css` 中所有 `linear-gradient` / `radial-gradient` 清零（含按钮、登录页背景、在播卡片底色、顶部径向光晕），
  在播卡片改为纯色 `#15262b`，登录页 logo 去掉蓝色发光阴影改中性阴影。
- **「已启用」胶囊改中性石板灰**（`.task-tag.is-on`：`rgba(148,163,184,0.13)` 底 + `#cbd5e1` 字 + 灰色小点），
  行左色条也改中性灰；靛蓝只留给「按钮 / 编辑链接 / 当前页选中态」，绿色只留给「正在录制」。
- `.gitignore` 白名单同步改为 `!DMR/WebService/static/appicon/*.png`；`test_webui_icons.py` 更新断言并新增路径/扁平化检查，全量 **891 全绿**。

## 优化：WebUI 现代深色改版 + 「已启用」与「录制中」语义分色 + 新图标（2026-12-24）

**需求**：整套设计偏老气；任务管理里绿色的「启用」标记容易和概况页绿色的「正在录制」混淆；
图标像播放器（要更贴「弹幕」且和配色协调）。

**改动**（只改 CSS / 模板 / 静态图标，**无需重启 DMR**）：
- **现代深色设计系统**（`style.css` 末尾追加）：中性炭黑底 `#0b0d13` + 细半透明边框 + 极简阴影；
  主色靛蓝 `#6366f1`、辅色天青 `#38bdf8`；输入框改深底聚焦靛蓝光圈；表头小号灰字；
  导航 8px 圆角胶囊 + 当前页靛蓝高亮；按钮去重阴影、次级按钮/迷你按钮改中性灰。
- **语义分色**：绿色 `#10b981` **只**用于「正在录制 / 运行中」（概况页、控制台状态徽章）；
  任务管理页的「已启用」改为**靛蓝胶囊 + 文字**（`.task-tag.is-on`，带靛蓝小点），
  「已停用」为灰色胶囊 + 空心点，行左侧色条也改靛蓝/透明；图例补充说明「配置启用≠正在直播」。
- **新图标**（`static/icon-*.png` / `favicon.ico`）：靛蓝→天青渐变底 + 白色气泡 + 两条镂空「弹幕条」
  （去掉上一版的播放三角，不再像播放器）；HTML 里图标链接带 `?v=4` 破缓存。
- 全量 890 测试通过；无头 Chrome 实测桌面/手机截图核对；本次仅模板/样式/图标变更，未重启进程、未中断录制。

## 优化：WebUI 视觉改版（蓝色系）+ iPhone 桌面/书签图标（2026-12-24）

**需求**：橙色强调不好看，整体性和美观度再优化；iPhone 书签与「添加到主屏幕」都是黑色 T 占位块，要显示图标。

**视觉改版**（`DMR/WebService/static/style.css`）：
- 配色改为深石板蓝底（`#0e131d` / 卡片 `#161d2b`）+ 蓝色主强调（`#5b8cff`）+ 青绿次强调（`#2dd4bf`），去掉橙色主色调；
- 顶栏改为半透明毛玻璃吸顶，导航项改为胶囊样式并**高亮当前页**（`.nav-links a.active`），左上角加应用图标；
- 卡片圆角统一 14px、细边框柔阴影；按钮改为蓝色渐变主按钮 + 深灰蓝次级按钮（修正 `background-image` 渐变盖色问题）；
  输入框统一圆角与聚焦光圈；状态徽章、直播卡片、状态圆点、行式网格配色统一为青绿（在播/启用）；
- 配置编辑页的橙色内联提示改为 `.note-info` 蓝色提示框；登录页加应用图标与渐变按钮。
- 移动端那套 `data-label` 卡片化、`tr` 的 `border-box`、行网格列宽全部未动。

**图标与主屏幕**（`DMR/WebService/static/`）：
- 新增图标：`icon-180.png`（apple-touch-icon）、`icon-192.png`、`icon-512.png`（manifest/PWA）、`icon-64.png`（页头 logo）、
  `icon-32.png`、`favicon.ico`（16/32/48 多尺寸）；`manifest.webmanifest`（`short_name: DMR`、`display: standalone`）。
- `base.html` 与 `login.html` 都加：`rel="icon"`、`rel="apple-touch-icon"`、`rel="manifest"`、`apple-mobile-web-app-capable`、
  `apple-mobile-web-app-title: DMR`、`theme-color` 等。
- `webapi.py` 新增**不要求登录**的 `/favicon.ico` 与 `/manifest.webmanifest` 路由（图标与 static 文件同样公开可读）。
- 新增 `unit_tests/test_webui_icons.py`（6 例），全量 890 例全绿；并用无头 Chrome 实测桌面/手机/登录截图确认。

## 新增：WebUI「控制台」页 —— 看终端输出 + 运行状态 + 一键优雅重启（2026-12-23）

**需求**：DMR 跑在服务层（session 0，没有控制台窗口）时，也想在管理界面里看到终端在打什么、
判断程序是不是还在启用，并能做点控制。

**做了什么**：
- 新增页面 `/console`（导航「控制台」）：
  - **运行状态**：PID / 运行时长 / 启动时间 / 版本 / 内存 / 正在录制路数 / 渲染·上传队列 /
    失败渲染·失败上传 / 当前日志文件与大小 / **日志最后写入距今** / **上次 [心跳] 时间**。
    判断「在启用」看三处：页面能开（WebUI 线程活着）、最后写入时间、上次心跳（空闲时最长 30 分钟一条）。
  - **控制台输出**：实时滚动显示终端会打印的内容（INFO 及以上、过滤 engine 消息字典，
    规则同 `main.py::_ConsoleNoiseFilter`）；可切「详细（DEBUG 全量）」；自动滚动（往上翻自动暂停）、清屏。
    数据源是磁盘上的日志文件（增量 tail，半行/截断/轮转都能处理），**不依赖进程内 handler**，
    所以服务层、重启后历史照样能看。
  - **重启 DMR**：按钮触发 `tools/restart_dmr.py`（脱离本进程后台拉起，优雅停止→重新拉起），
    60 秒内防连点；页面自动检测新进程（PID/启动时间变化）并重载控制台。
- 新增 `DMR/WebService/console_tail.py`（日志 tail / 过滤 / 心跳扫描 / 文件名校验）；
  `webapi.py` 新增 `/console`、`/api/runtime/status`、`/api/console/tail`、`/api/runtime/restart`；
  `console.html` + `style.css` 新增样式；`base.html` 导航加「控制台」。
- 新增 `unit_tests/test_webui_console.py`（20 例）。

---

## 修复：渲染前体检的「末尾宏块错误」假阳性（2026-12-23）

**现象**：城堡为爱守着秘密 12-23 19:56 那段 46 分钟的录制，渲染前体检报
`源视频解码异常，跳过渲染：末尾宏块错误 23 次，累计掩盖 0 个宏块`，整段跳过渲染并标 failed。

**原因**：源文件其实是好的。从头到尾顺序解码全片：只有 1.4 秒里 21 次宏块错误、0 掩盖，
其余 46 分钟零错误。但该 TS 有多处回跳的时间戳（解码时 539 条 `non monotonically increasing dts`
警告），体检的中段/末尾取样用 `ffmpeg -ss` 跳转，遇到这种文件会落错位置，把 seek 造成的解码报错
算到源头上（同一文件换 seek 点 1000s→10 次、2400s→10 次、2690s→22 次，顺序解码这些位置 0 错误）。

**改动**：
- `DMR/utils/mediahealth.py`：新增 `probe_full_decode_errors()`（整片顺序解码，不带 seek）与
  `is_bad_full()`（全片阈值：宏块错误 ≥ 60 次或掩盖 ≥ 3 帧才算坏）。
- `DMR/Render/dmrender.py`：`_probe_source_health` 的取样判坏不再直接判死，先整片顺序解码复核；
  复核干净则记一条 info 放行（「判为 seek 假阳性」），复核也坏才判失败；复核超时按"不据此判死"放行。
  开头 40 秒的顺序取样不变（它本来就不带 seek）。
- 新增 `unit_tests/test_source_health_gate.py`（16 例）。

---

## 修复：抖音 radio（语音直播）线路直接跳过，不再录 256x256 白底占位流（2026-12-20）

**现象**（2026-12-19 晚 TG家里蹲）：主播切到语音直播后，日志反复刷
`直播流下载速度过慢, 请保证网络带宽充足.` → `流中断（本次录到 15~141 秒）` → 重连，
一夜 39 次；分辨率被探成 `256x256`，产出的「弹幕版」是白底占位画面 + 音频。

**原因**：接口给的是 radio 线路 `pull-flv-l1.douyincdn.com/radio/stream-<id>_or4.flv` ——
256x256 纯白占位视频轨 + AAC 音频，源站时钟只有实时 ~0.78x，正好卡在 0.8x 慢速熔断线下面。

**改动**：
- `DMR/LiveAPI/douyin.py`：新增 `is_radio_url()`（只看路径 `/radio/`，**不能**看 `_or4` 后缀——
  那是 origin 画质的正常后缀）；`get_stream_urls()` 过滤 radio 线路，全被过滤光时抛
  `RadioOnlyStreamError`。
- `DMR/LiveAPI/BaseAPI.py` / `__init__.py`：新增并原样透传 `RadioOnlyStreamError`
  （不吞成 `None`，否则会被当成"取流失败"进入报错重连循环）。
- `DMR/Downloader/stream_downloader.py`：`start_helper` 在发 `livestart` 之前预取地址，
  遇到 `RadioOnlyStreamError` 只记一条 info（「跳过本次，不录制；每 60 秒复查一次」），
  不建场次、不发 `liveerror`；视频线路恢复后自动开录。
- 新增 `unit_tests/test_douyin_radio_skip.py`（10 例）。

---

## 修复：推送脚本会把「没推上去」报成「无变化」（2026-12-13）

推私有仓库时 GitHub 的 TLS 连接中途断了（`unexpected eof while reading`），
公开仓库那次也一起失败。可它**不是每次都报错**：

- 第一次：私有 `push: fatal: ... TLS connect error` → 明确失败 ✅
- 修好网络后重跑：公开仓库打印 **「无变化」，直接跳过** ❌

问题在于脚本判断「要不要推」只看**本地** worktree 有没有未提交改动：

```python
changed = git(WT_PUBLIC, 'status', '--porcelain')
if not changed:
    print('  无变化')
    return 'nochange'        # ← 远端落后也照走这里
```

worktree 干净 ⇒ 提前 return，压根没检查远端。那次的实际状态是：
本地 `public` 已有 `2b241f3`、远端 `origin/main` 还停在 `e61b893`。
于是本地 `git log` 有提交、`git status` 干净、脚本说无变化，
**三方全都"正常"，只有代码没上去**。

### 改了什么

新增 `settle_nochange()`：本地干净时**再核一次远端 sha**（`git ls-remote`），
不一致就补推。

| 本地 vs 远端 | 行为 |
| --- | --- |
| 相同 | 打印「无变化」 |
| 不同 | 打印「本地 xxxx 与远端 yyyy 不一致 → 补推已有提交」并 push |
| 查不到远端（离线） | 打印「无变化（远端状态查询失败，未补推）」 |

离线时**不**把本地判成"要推"，也不抛异常 —— 网络烂的时候报错要准，
不能因为查不到就臆测。

`sync_public` / `sync_full` 两条 `nochange` 分支都改走它。
新增 `unit_tests/test_push_all.py` 4 条，其中一条直接读源码断言
`settle_nochange(` 出现 3 次（1 定义 + 2 调用），防止有人图省事改回直连 return。

测试 834 → **838**。

---

## 修复：远程工具切换后 DMR 消失、要等半小时才回来（2026-12-13）

用户报：手机上先用 UU远程，觉得不顺手改用 Windows RDP 连了一下；
之后在电脑上用 UU远程，进去要求解锁，解锁后好像看到控制台窗口、一会儿就没了，
WorkBuddy 和 UU 视角里也一片空。再用 RDP 连进去，DMR 自己起来了。

### 到底发生了什么

`session 1` 是这台机器**唯一**的交互会话，所有远程工具都在抢它（`qwinsta` 永远只有
`console`，`quser` 的登录时间从 12-02 至今没变）。两种接管方式后果完全不同：

| 时间 | 谁 | 方式 | DMR |
|---|---|---|---|
| 16:42:25 | RDP（iPhone） | **Reconnect**（附着回原桌面） | 毫发无损 |
| 20:43:56 | UU远程 | **Connect**（切换，重建窗口站） | 20:44:08 消失 |

`Connect` 会重建整套窗口站/桌面对象，附着在那个控制台上的
`Start_Render.bat`（守护）与 DMR **一起收到 CTRL_CLOSE_EVENT 直接终止** ——
所以既没有「优雅停止完成」的日志，也不会像崩溃那样 10 秒后自动重启。
`explorer` 和 WorkBuddy 进程**从头到尾没死**，「桌面一片空」是那个不完整视图的错觉。

DMR 是 20:44:27 那次 RDP 连入产生了**解锁事件**，被 `DMR_SessionWatch`
（登录 + 解锁触发）发现"没有进程"才拉起来的 —— 不是 RDP 帮了忙。

### 本次改动

| 改动 | 说明 |
|---|---|
| `LOGGED_IN_DEAD_GRACE` 1800 → **180** | 有人登录但 DMR 死了，原先要干等 30 分钟才兜底。纯 UU 场景（不再解锁）就是裸奔半小时 |
| 新增 `launch_in_desktop()` | 兜底**先进用户会话**：触发 `DMR_Desktop` 计划任务（由任务计划程序投递到已登录会话），失败才退 session 0 前台启动（无窗口，录像优先）|
| 守护循环日志 | 启动横幅写明三条策略，backstop 分支会记「先试搬窗口」 |

### 一个走不通的方案（已实测，别再试）

「注册 `SetConsoleCtrlHandler`，关窗口时优雅收尾」——**无效**。
实测三种写法（不注册 / 注册并 `return TRUE` / 注册并在 handler 里 `FreeConsole`），
用 `PostMessage(hwnd, WM_CLOSE)` 模拟点 ×，**三者进程全部 6 秒内死亡**。
`CTRL_CLOSE_EVENT` 是通知不是询问，handler 返回后系统照样终结进程。

想彻底不受窗口影响，只能让 DMR 不依附控制台（`pythonw` + 日志文件）——
代价是那个熟悉的全黑窗口不再存在，需要另行确认。

### 运维口径

- **尽量只用一种远程工具**。UU ↔ RDP 交替会反复触发 Connect → 每次都要重输密码
  （会话被夺走后 Windows 主动锁定，`fSingleSessionPerUser=1`，属安全设计，无解）。
- 判断"是不是真的新开了会话"只看 `quser` 的登录时间；`DWM-2/UMFD-2`、
  `DWM-3/UMFD-3` 是 RDP 传输层的图形栈，**不是**新的用户会话。
- 判断"是被优雅停还是被硬杀"只看两行：有 `[q] command received` +
  `优雅停止完成，退出。` = 优雅；只有 `received signal 15` 且日志戛然而止 = 窗口被杀。

### 验证

单元测试 **827 → 834** 全绿。新增 `TestBackstopDelivery` 6 条，锁死：
grace 必须是 180、backstop 必须先搬窗口、搬窗口成功不得再进 session 0、
搬窗口失败才回退 session 0、dry-run 不发 `schtasks`。

---

## 修复：控制台「一堆 code 400」日志里却查不到（2026-12-13）

用户报：控制台一直刷 `code 400`，翻 `logs/` **一条都找不到**。

### 结论一：那些 400 不是程序出错

它们是 WebUI 的 HTTP 服务器**拒绝了不合法的请求**。最常见的一种正是我们自己
踩过的坑 —— **把 `https://` 打到明文端口 5000**：浏览器先发 TLSClientHello
（`16 03 01 …`），werkzeug 把它当 HTTP 请求行解析 → `Bad request syntax` → 回 400。
其余来源是端口扫描器。**不影响录制，不需要处理。**

### 结论二：日志里确实没有，因为两边是两个流

根因是 Python logging 的层级，不是日志被谁删了：

1. `main.py` 把 handler 挂在**具名 logger `DMR`** 上，**root 一个 handler 都没有**；
2. `webapi.create_app()` 把 `werkzeug` 设成 `ERROR`，它自己**没有 handler**、`propagate=True`；
3. werkzeug 第一次打日志时检查「整条链上有没有 handler 能处理这个级别」，
   root 是空的 → 判定没有 → **自己挂一个写 `sys.stderr` 的 handler**。

于是它的全部输出只进 stderr（＝控制台窗口），**永远不进 `logs/DMR-*.log`**。
`Start_Render.bat` 里 stderr 和 stdout 指同一个控制台，所以"控制台看得见、
日志查不到"完全对得上。

> 同一个根因还藏着一件事：**所有第三方库**（urllib3 / aiohttp / requests /
> websockets）的 WARNING、ERROR **一直都没进日志**，只是没人注意到。

### 改动

| 文件 | 改动 |
|---|---|
| `DMR/utils/werkzeuglog.py`（新增） | werkzeug 日志接进 DMR 体系：原始行落盘 + 控制台按状态码聚合降噪 |
| `main.py` | handler 建好后立刻 `install()`；root 也挂一份只收第三方库的 file_handler |

控制台不再逐条刷屏，改成**每个状态码每个 60 秒窗只提示一次**，并直接给排查方向：

```
[2026-12-13 11:47:09][WARNING]: WebUI 400 来自 127.0.0.1：请求语法不合法：
最常见的是把 https:// 打到明文端口（5000 不收 TLS，浏览器发来的是 TLS 握手包），
其次是端口扫描。已忽略，不影响录制。
```

日志文件里则是**原始行一条不少**（含对端 IP 与原因短语），模块名显示为
`[werkzeug]` 而不是 `[_internal]` —— 后者是 `%(module)s` 取到文件名导致的，
翻日志时会认不出是谁打的。

**5xx 不聚合**：那是真问题，一条一条留着。

### 验证

新增 `unit_tests/test_werkzeug_log.py`（16 条，不联网、不起 Flask，直接驱动 handler）：
400 落盘 / 模块名归一 / 重复 install 不叠加 / 窗口内聚合且合并数如实 /
不同状态码分别计数 / 5xx 不聚合 / `--quiet=error` 时不打扰 / 第三方库告警落盘 /
`DMR` 自己的日志不被写两遍。测试总数 **811 → 827**，全绿。

端到端也实测过：真实 Flask + 5 个 TLS 握手包 → 控制台只出 1 条聚合提示，
日志文件里 5 条原始记录，正常 `GET /` 仍回 200。

---

## 修复：抖音弹幕「线程异常退出，正在重试」（2026-12-13）

日志里每过一会儿就出现一对：

```
[danmaku][error]: 'nickName'
[danmaku][error]: https://live.douyin.com/<房间号> 弹幕下载线程异常退出，正在重试...
```

### 根因

`DMR/LiveAPI/danmaku/douyin/__init__.py` 里三处都写死了 `data['user']['nickName']`。
抖音下发的 `User` 并不总带昵称（部分机器人号/带货号只有 `id`，个别消息整个
`user` 字段都没有），`json_format.MessageToDict` 只输出**已设置**的字段，于是：

`KeyError` → `decode_msg` 抛出 → `fetch_danmaku` → `asyncio.gather` →
`dmc_task` 整个挂掉 → **退避 15~60 秒重连**。

代价不是"少一条弹幕"，而是**这段时间该场次所有弹幕全丢**。本次核对：
全量日志里 `KeyError: 'nickName'` 共 12 次，集中在房间 `<房间号A>`
（忧郁敏，4 次）与 `<房间号B>`（1 次）。

### 改动

| 位置 | 原写法 | 现写法 |
|---|---|---|
| 聊天 / 入场 / 礼物 | `data['user']['nickName']` | `_nick(data)`：昵称 → 短号 → 数字 id → 空串 |
| 聊天正文 | `data['content']` | `data.get('content', '')` |
| 礼物 | `data['gift']['name'/'diamondCount']`、`data['repeatCount']` | `_gift_field(...)` + `.get()` 兜底 |
| 整帧循环 | 一条异常打死全帧 | `_decode_one()` 单条 try/except，**跳过坏的那条，其余照常收** |

另外两处顺带收紧：

- **combo 判断修正**：原 `if 'combo' in data['gift'] and not 'repeatEnd' in data`
  里的 `not 'repeatEnd' in data` 依赖「proto3 默认值不出现在 dict」这个巧合。
  改为 `'repeatEnd' not in data`，语义一致但不再靠巧合。
- **无身份入场消息丢弃**：连 `id` 都没有的入场消息渲染出来只有「来了」两个字，
  纯噪音，直接不产出。

### 为什么不是"只加个 .get() 就完事"

真正的坑在**异常逃逸路径**。`decode_msg` 由 websocket 收包循环直接调用，
只要有一条消息解析失败，毁掉的是**整条连接**。抖音随时会上新消息类型、
加字段，这类变化永远防不完；所以除了补默认值，更要在**帧循环里兜一层**，
让未知的变化只损失一条消息。

### 验证

新增 `unit_tests/test_douyin_decode.py`（13 条，不联网，直接构造 protobuf + gzip 帧）：
缺 `nickName` / 缺 `shortId` / 整个 `user` 缺失 / 缺 `content` / 缺 `gift` /
缺 `diamondCount` / combo 未结束 / 未知 method / **同帧一条坏消息不影响其它消息** /
`needAck` 回包。测试总数 **798 → 811**，全绿。

---

## 修复：「手机打不开」的真因与路由器侧 Tailscale 体检（2026-12-13 凌晨）

HTTPS 配好之后手机上打不开，去掉 `https://` 就好了。这不是证书问题，
也不是 Tailscale 的问题，**是把明文端口套了 TLS**：

| 地址 | 结果 | 原因 |
|---|---|---|
| `https://100.x.x.x:5000` | 000（握手失败） | **5000 是明文 HTTP 端口**，服务端不说 TLS |
| `http://100.x.x.x:5000` | 200 | 正常 |
| `https://100.x.x.x/`（裸 IP，443） | 000 | 443 反代靠 **SNI** 选证书，IP 无 SNI |
| `https://win-e462mto1sb0.tail506a91.ts.net/` | 302→登录页 | 正常 |

**记法**：加了 HTTPS 的反代走 **443**，且**只能用域名**；
`5000` 永远是明文，要么写 `http://…:5000`，要么走 443 的域名。

### 路由器侧体检（ImmortalWrt 25.12.2）

| 项 | 实测值 | 结论 |
|---|---|---|
| 版本 | `1.104.1-r1` → **`1.106.4-r1`**（本次升级） | `BackendState: Running`，`Health: []` |
| `advertise_routes` | `192.168.10.0/24` | ✅ 正确 |
| `accept_routes` | `1` | ✅ |
| `exit_node_allow_lan_access` | `0` | ✅ 内网不出网，安全 |
| `disable_magic_dns` | **`1`（关）** | ⚠️ 这就是 MagicDNS 在 LAN 上不生效的根因 |
| 防火墙 | 独立 `tailscale` zone，`input=ACCEPT` | ✅ |

**MagicDNS 为什么「好像没开」——因为你确实关了它。**
`disable_magic_dns=1` + `CorpDNS=false`，`netstat` 里 `100.100.100.100:53`
**根本没有监听**。所以不能把 `.ts.net` 的解析指到 `100.100.100.100`，
那是个黑洞。

### 那 LAN 客户端怎么解析 tailnet 域名

路由器的 dnsmasq 上游是 `127.0.0.1#5053`（`https-dns-proxy` → 阿里 DoH）
且 `noresolv=1`，**公共 DoH 不认识 `.ts.net`**（实测 223.5.5.5 TIMEOUT、
119.29.29.29 SERVFAIL、1.1.1.1 TIMEOUT、8.8.8.8 SERVFAIL）。

解法是给 dnsmasq 加一条静态解析（`/etc/config/dhcp`，已备份 `.bak-20261213`）：

```sh
uci add_list dhcp.@dnsmasq[0].address='/win-e462mto1sb0.tail506a91.ts.net/100.x.x.x'
uci commit dhcp && /etc/init.d/dnsmasq reload
```

验证：`nslookup win-e462mto1sb0.tail506a91.ts.net 192.168.10.1` → 本机的 `100.x.x.x`。
**注意这只是单条记录**，其他 tailnet 主机名仍然解析不了；
要整体支持得开 MagicDNS，但会改变整个 LAN 的 DNS 行为，暂时不动。

### 手机并没有走子网路由

手机上的 Loon 自带 Tailscale 客户端（`loon-ios-0e5c23`，`100.119.228.13`），
**它自己就是 tailnet 里的一个节点**，走 IPv6 P2P 直连。
所以它根本不经过路由器的子网路由，也就不依赖路由器的 DNS —— 这也是
「路由器 MagicDNS 没开但手机照样能连」的原因。

### 升级过程的一个坑

`apk add --upgrade tailscale` 花了约 **4 分 45 秒**（`OK: 61.8 MiB in 235 packages`），
期间 `tailscale` CLI 已是新版而 `tailscaled` 还是旧版，`tailscale status` 会报
`client version "1.106.4-1" != tailscaled server version "1.104.1-1"`。
**要 `/etc/init.d/tailscale restart` 才算真正切换完成**（state 不变，不需要重新认证）。

---

## 新增：WebUI 有了 HTTPS 地址（2026-12-12 深夜）

手机上的 `http://100.x.x.x:5000` 老是顶一条「不安全」，iOS 也因此不给
钥匙串自动填充。现在多了一条正式地址：

```
https://win-e462mto1sb0.tail506a91.ts.net
```

证书由 Tailscale 用 Let's Encrypt 免费签发（`Let's Encrypt YE1`，
2027-03-12 到期，`tailscale serve` 模式下由 tailscaled 自动续期，不用管）。
**不用买证书、不用配 nginx、不用开 80 端口**。

### 一、澄清一个误解：这不是「安全加固」

Tailscale 本身是 WireGuard，链路早就是端到端加密的 —— 浏览器那条「不安全」
提示是因为它只认 TLS 证书，看不到 WireGuard 的加密层。所以开 HTTPS 的收益是：

| 收益 | 说明 |
|---|---|
| 消掉浏览器警告 | 手机不再每天顶一条「此网站不安全」 |
| iOS 钥匙串生效 | Safari 只在 HTTPS 站点提供自动填充 |
| 端口从 URL 里消失 | 不用再记 `:5000` |

**它换来的是「看起来正常」，不是「更难被攻破」**。真正的门一直是
Tailscale 的登录态 + WebUI 的强口令。

### 二、Funnel ≠ Serve，这是最容易踩错的一步

控制台引导时会把 **Funnel** 一起勾上（默认勾选），但两者完全不是一回事：

| | 谁能访问 | 用途 |
|---|---|---|
| `tailscale serve` | **只有你自己的 tailnet** | 内网服务加 HTTPS |
| `tailscale funnel` | **整个互联网** | 对外发布网站 |

录播机和配置管理页绝不该出现在公网。这次实测确认当前是
`(tailnet only)`、serve 配置里也没有 `AllowFunnel` —— 即 **Funnel 没有生效**，
留在 tailnet 内。若哪天误开，`tools/webui_https.py` 会在体检输出里直接报警，
并给出 `tailscale funnel --https=443 off`。

### 三、关于那个域名「删不掉」的提示

`win-e462mto1sb0.tail506a91.ts.net` 这个 tailnet 域名一旦被用于签发证书，
名字会进 **Certificate Transparency 公开日志**（所有 HTTPS 证书都这样，
不是 Tailscale 的特殊行为）。控制台提示「不能删除」说的是：

- tailnet 名字由 Tailscale 生成，**本身不能改**（就是为了不暴露你的
  组织名/邮箱/GitHub 用户名）；
- 只有真正跑过 `tailscale cert` / `serve` 的机器，它的机器名才会被登记。

风险可以忽略：这台机器叫 `win-e462mto1sb0`（默认随机名），不含任何个人信息；
公开日志里只有「这个域名有一张证书」，不含内网 IP、端口、内容。
**真正需要做的是不要给机器起 `张三家-录播机` 这种名字**再签证书。

### 四、稳定性

- `tailscale serve --bg` 的配置存在 `C:/ProgramData/Tailscale/server-state.conf`，
  由 **Tailscale 服务**（`Automatic` 开机自启）恢复，不依赖 DMR 进程；
- DMR 重启 → 不影响 HTTPS（反代打的是 `127.0.0.1:5000`，DMR 起来就通）；
- 证书 90 天一轮，serve 模式自动续，不用做计划任务。

实测：`https://…/login`、`/`、`/tasks`、`/tasks/manage`、`/config`、`/add`
六个页面全部 200，`/api/tasks` 返回 49 个任务，Cookie 有效期到 2036 年。

### 五、脚本同步升级

`tools/webui_https.py` 这轮补了两处（都是实机踩出来的）：

- **不看退出码，看输出**：Serve 未启用时 `tailscale serve --bg` 打印
  `Serve is not enabled on your tailnet` 却返回 **0**，只看 returncode
  会误判成成功；
- **识别 Funnel**：输出里 `(tailnet only)` 和 `(Funnel on)` 是同一份配置的
  两种状态，现在会把「已暴露到公网」单独报出来并给出关闭命令。

---

## 改进：全部展示靠排序 / 状态不再像按钮 / 登录一次长期有效（2026-12-12 上午）

凌晨那版改完之后用户又看了一遍（手机截图），提出三条：

1. **「收起未开播」不要了** —— 「不用把未开播的收起来，只要把正在播的
   顺序排在前面就可以了，我又一眼能看到谁在播」；并且要求**未开播的也按
   开播时间排**：最近开播的在前，最久没开播的沉到最后；
2. **「启用中」那个状态长得像按钮** —— 「感觉和这个停用都是按钮……就会感觉
   这两个应该是在同一行的，但现在错开了」，并建议用**左侧标记色**承担状态语义；
3. **登录能不能几乎永久** —— 「只能通过 Tailscale 访问，密码这个安全风险
   非常低……只要登录过一次，就可以几乎永远不用再重新登录」。

全部改动通过 **798** 个单元测试（原 783 + 新增 15）。

### 一、概况页：取消收起，排序改成三级键

模板里的 `hide-idle` / `toggle-idle` / `_showIdle` 全部删除，**所有任务都渲染**。
排序键从两段变三段：

```python
return (0 if t.get('status') == 1 else 1,   # 1. 在播的永远最前
        -ts,                                 # 2. 组内按最后开播时间倒序
        name)                                # 3. 稳定兜底键，防卡片跳动
```

**三级键不是凑数**：前两键相同的任务之间必须有确定顺序，否则每秒全量重建
DOM 会看到两张卡片来回换位（这就是「看起来在闪」）。

### 二、「最后开播时间」原来只覆盖 1/4 的任务

真机上验证才发现：状态库 `sessions` 表只有 **31 行 / 12 个任务**，
而任务是 49 个、录制目录 56 个。剩下三十多个一律显示「很久没开播」，
排出来的顺序等于没排 —— 但实际上它们当中不少昨晚还在录。

`直播回放/原视频/忧郁敏/` 里最新文件是 **4 小时前**，而状态库里她最后的
场次是 **26 天前**。因为状态库 2026-11 才落地，历史场次根本没进去。

所以 `get_last_live_map()` 改成**双路合并，取较大值**：

| 来源 | 拿到什么 | 覆盖情况 |
|---|---|---|
| 状态库 `sessions.started_at` | 精确的开播时刻（程序自己落的账） | 12 / 49 |
| 录制目录文件名里的 `{CTIME}` | `主播-2026年12月12日07点32分.ts` 里的时刻 | 34 / 49 |

**为什么解析文件名而不是用 mtime**：一场 6 小时的直播，mtime 是**结束**时刻，
用它会把开播时间说晚 6 小时。文件名里的 `{CTIME}` 是开播时刻，语义正确。
认不出格式的文件（用户手改名、别的下载器产物）才退回 mtime。

成本：56 个目录 `scandir` 实测 **2ms**，另有 30 秒缓存兜住每秒轮询。

改完之后线上实际输出（`/api/tasks`，49 个任务）：

```
忧郁敏      4 小时前开播        锦江女主    8 小时前开播
困困兔2     6 小时前开播        猫不懒     10 小时前开播
妲己崽崽    8 小时前开播        ...
```

28 个任务仍显示「还没有开播记录」—— 它们的 `output_dir` 目录是**空目录**，
确实一次都没录成，不是数据丢了。

### 三、状态从「填充徽章」改成「左侧色条 + 小圆点」

用户说的「启用中像个按钮」，根因是视觉同构：`.status-badge` 的**绿底白字圆角块**
和右边 `button.mini` 的「停用」几乎一样 —— 一个表示状态、一个表示动作，
却长得像一对按钮，再加上状态自己占一列、动作在另一列，看上去就是「错开的两行」。

改法按用户的思路来，**用颜色承担状态**：

- 每一行/每张卡片左侧加 `3px` 色条，绿色 = 启用/在播，深灰 = 停用/未开播；
- 名字前加 7px 小圆点：实心绿带淡光晕 = 启用中，空心灰 = 已停用；
- **状态列整列删除**（`tasks_manage.html`），右侧只剩「停用 / 编辑 / 删除」
  三个动作，永远在同一行同一基线上；
- 列表底部加一行图例说明圆点含义。

### 四、桌面端「房间号被推到屏幕正中」

改成行式网格后出现新问题：名字列用 `minmax(0, 1fr)` 会**吃掉全部剩余宽度**，
房间号被挤到屏幕中间，和名字之间隔一大片空白。名字列必须封顶：

```css
/* 名字列封顶 18em；中间 1fr 只作弹性留白，把三个动作压到最右边缘 */
grid-template-columns: minmax(0, 18em) minmax(0, 1fr) auto;
```

### 五、登录：一次登录管 10 年，重启不掉

用户明确说「甚至不用密码，我觉得都还行」。**没有**关掉密码校验 ——
仍然是 `force_login: True`，这是 tailnet 里唯一挡住「别的设备误操作
删配置/停录制」的一道门。改为：

- `session.permanent = True` + `PERMANENT_SESSION_LIFETIME = 3650 天`，
  **无条件长期有效**（原来那个「保持登录 30 天」勾选框已删除，因为它
  既多余又容易被误解成"必须勾才记住"）；
- 想收紧就在 `configs/global.yml` 的 `webservice_kernel_args` 里加
  `remember_days: 30`；
- 会话密钥仍持久化在 `.temp/webui_secret.key`，**重启不掉登录**；
- 想立刻失效：右上角「退出」清 Cookie。

真机验证：登录后 Cookie 过期时间是 `2036-12-09`。

### 六、踩到的坑

`from DMR.utils import *` **拿不到 `TEMP`**。`DMR/utils/__init__.py` 只星号
重导出 `utils/` 下的子模块，不含 `DMR/paths.py` —— 实测
`python -c "from DMR.utils import *; 'TEMP' in dir()"` → `False`。
必须显式 `from DMR.paths import TEMP, ROOT`，否则会话密钥持久化直接
`NameError`，WebUI 起不来。

---

## 改进：概况页排序 / 手机端操作贴右 / 登录可记住（2026-12-12 凌晨）

> ⚠️ **部分内容已被上午那一版推翻**：概况页不再「默认收起未开播」（改为全部
> 展示、靠排序），排序键也从两段变三段；登录的「保持 30 天」勾选框已删除，
> 改成无条件长期有效。看「全部展示靠排序」那一节为准，本节保留作历史记录。

上一轮修完"显示异常"后，用户又从手机截了图，提了四件事：

1. **概况页没按开播排序**，看不出谁在播，"基本上必须得翻完"；
2. **每个任务占空间太多**，横向也大段空着没用上；
3. **登录页没被识别成密码输入界面**，iPhone 钥匙串不弹，每次手打 16 位口令；
4. **管理页 / 配置页的「编辑 · 删除」不和任务同一行**，左边空一大片。

全部改动通过 **783** 个单元测试（原 769 + 新增 14）。

### 一、概况页：开播的排最前，未开播默认收起

排序放在**后端**（`sort_recording_tasks()`），不只在模板里排：

```python
def _key(t):
    # 第一键：正在录的排前面
    # 第二键：名字。没有二级键的话，每秒重排会看到卡片来回跳
    return (0 if t.get('status') == 1 else 1, str(t.get('name', '')))
```

`/api/tasks` 是共用接口，只在前端排的话，别的页面照样拿到乱序；
而且前端 `renderTasks()` 每秒全量重建一次 DOM，没有稳定的二级键
会让卡片在两次轮询之间换位置，看起来像在闪。
前端仍保留一份同样的排序做兜底（`status` 判断 + `localeCompare('zh-CN')`）。

列表改成两行式卡片，**未开播默认 `display:none`**，底部给一个
「显示未开播（46）」按钮。49 个任务里通常只有 3 个在播，
全列出来要翻七八屏才看得见——这正是用户说的"必须得翻完"。

宽屏（≥860px）用 `repeat(auto-fill, minmax(300px, 1fr))` 排成多列：
原来一张卡片横跨 970px，里面只有「名字 + 时长 + 平台 + 链接」
四个短字段，右边大半是空的（用户原话"右半部分大部分空间没用得上"）。
1280px 屏现在是 3 列，展开 46 个未开播从 46 行降到 16 行。

### 二、管理页 / 配置页：操作贴到同一行的右侧

`<table>` 换成 `div.rows > div.row`（CSS grid）。
表格在窄屏只能"整张压窄"或"横向滚动"，改不成卡片；
grid 一套模板就能桌面 4 列、手机 2 列切换，不用 JS 也不用重复标记。

| 断点 | 任务管理 | 配置文件管理 |
|---|---|---|
| 桌面 | `1fr 9em 6.5em auto`（名字·房间号·状态·操作） | `1fr 1.1fr auto`（名字·文件名·操作） |
| 手机 | 左列「名字 / 房间号」，右列「状态 / 操作」 | 左列「名字 / 文件名」，右侧居中「编辑 删除」 |

手机上操作不再单独占一行，整张卡片两行高，左边不留空位。

### 三、110 个已停用的任务默认藏起来

任务管理页原来把 159 行（49 启用 + 110 停用）全列出来，
展开后页面高 **15230px** —— 真正在跑的任务被埋在一千多屏之后。
现在默认勾选「隐藏已停用（110）」，页面降到 4907px。

`data-disabled` 是模板产出、JS 读取的契约，两边少写一处勾选框就是死的
（而且不会报错，最难发现那种）。`test_disabled_rows_can_be_hidden` 卡这一条。

### 四、登录页：让 Safari 认出来 + 重启不掉登录

三件事一起做，缺一件都不够：

1. **表单语义补齐** —— `name` + `autocomplete="username" / "current-password"`
   \+ `<label for>` + `type="password"`。
   少任何一个，Safari 都只会当成普通输入框，不给钥匙串建议。
2. **会话密钥持久化** —— 原来每次启动 `secrets.token_hex(32)` 随机生成，
   **程序一重启所有会话就失效**，手机必须重新输一遍。现在读写
   `.temp/webui_secret.key`（已在 `.gitignore`）。
3. **「保持登录 30 天」勾选框真正生效** —— 加了 `PERMANENT_SESSION_LIFETIME`
   和 `session.permanent`。之前模板里有这个框、后端没落地，
   是个"看起来能用实际没有"的开关。

**关于 HTTPS 的实话**：iOS Safari 只在 HTTPS 站点提供钥匙串自动填充，
明文 HTTP 会被系统主动屏蔽 —— 这是系统行为，任何前端写法都绕不过去。
本机 `tailscale cert` 目前返回 `500 your Tailscale account does not
support getting TLS certs`，因为 tailnet 没在管理控制台启用 HTTPS 证书
（`CertDomains: None`，这一步 CLI 改不了）。

所以本轮做了两件事：
- 登录页把这条限制写在页面上，不然用户会以为是程序写错了；
- 新增 `tools/webui_https.py`：体检 tailnet 的证书能力，
  条件满足后一条命令 `tailscale serve --bg 5000` 就把 WebUI 变成
  `https://<机器名>.ts.net`（证书由 tailscaled 自动续期，不用管 90 天过期）。
  前提是去 https://login.tailscale.com/admin/dns 点开
  MagicDNS + HTTPS Certificates。

**不做 HTTPS 也够用**：密钥持久化 + 30 天 Cookie 之后，
手机上正常只需输一次口令。

---

## 修复：手机端三个页面显示异常（2026-12-11 晚）

用户从手机截图报了三处问题：

1. **概况页**的「状态」列徽章显示很怪；
2. **任务管理页**有一大块空行，后面三列离得很远，还要往右滑才能看完；
3. **配置文件管理页**的「编辑 / 删除」排版很怪。

排查下来根因不在某一行 CSS，而是**「CSS 写好了、模板没接线」**——
上一轮加的卡片化规则依赖 `<td data-label="…">` 和 `td.cell-actions`，
但四个模板里一处都没加，所以小屏下还是被当成普通表格压缩。

全部改动通过 **769** 个单元测试（原 761 + 新增 8 个布局接线断言）。

### 一、三个问题的各自成因

**1. 状态徽章「显示很怪」**

`.status-badge` 没有 `white-space: nowrap`。窄列里浏览器把
「录制中」折成「录制/中」两行，再被 `.status-badge` 的 padding 包一层，
在 #1e1e1e 的卡片上就是一个看不出内容的黑块。
「未开播 / 已停用」更糟：底色是纯黑 `#000`，压在 `#232323` 的卡片上
几乎只剩一圈极暗的边框。

修复：

- `.status-badge` 加 `display: inline-block` + `white-space: nowrap`；
- `.status-stopped` 改成 `#2f2f2f` 底 + `#a8a8a8` 字 + `#454545` 边框，
  既能看出是个标签，又保持"非活动"的视觉重量。

**2. 任务管理页「一大块空行 + 后三列离得很远 + 必须右滑」**

三个原因叠在一起：

- 操作列带**内联** `style="white-space:nowrap"`。内联样式优先级高于媒体查询，
  三种按钮永远排一行，把整张表撑到 500px 以上 → 只能横向滑；
- `.card table` 要占满 100%，浏览器只能把其余列压到极窄 →
  「主播 / 任务」那列折成三四行，行高被撑成一大块空白；
- 上一轮的卡片化规则虽已写好，但模板没有 `data-label`，
  `td[data-label]::before` 一条都不生效，"标签：值"退化成裸值。

修复：

- 操作列改为 `class="cell-actions"`，内联 `white-space:nowrap` 全部删掉；
  桌面端的间距移到样式表里（`td.cell-actions > * + * { margin-left: 12px }`），
  小屏由媒体查询改成 `flex` + `gap` 靠右；
- 四个模板的 `<td>` 全部补 `data-label`，
  **包括 `index.html` / `tasks.html` 里由 JS 每秒重建表格用的模板字符串**
  —— 只改静态模板的话，首屏正常、一秒后全部退回无标签状态；
- 「标签：值」从 `flex + space-between` 改成 `grid`：
  标签列固定 `4.5em`、值紧跟其后左对齐。
  `space-between` 会把值顶到卡片最右边缘，四个字的内容横跨 400px，
  这就是用户说的"离得很远"。
- 卡片 `tr` 加 `box-sizing: border-box`：`tr` 变 block 后是 content-box，
  `padding: 10px 12px` + `border-left: 3px` 会额外加到 100% 之外，
  整张卡片比容器宽 20 多像素 —— 这就是"还得往右滑一下"的残余原因。

**3. 配置文件管理页「编辑 / 删除排版很怪」**

同样是操作列没有 `cell-actions`，两个 `<a>` 在窄列里被压得各占一行、
位置还不齐。加了 `cell-actions` 后独占一行靠右排，
两个链接间距统一由 `gap` 控制，不再靠 `margin-left`。

### 二、顺带修的四处

- **长文件名撑破卡片**：`DMR-xxx-20261211190000.yml` 这种没有空格的字符串，
  浏览器不会主动断行。给 `td` 内的 `code` / `a` / `span` 加
  `overflow-wrap: anywhere`。
- **多子元素单元格被挤成竖线**：`data-label` 用 grid 后，
  一格里有多个子元素（比如徽章 + 下面一行说明文字）时，
  后面的子元素会掉进 4.5em 宽的标签列。加 `> * { grid-column: 2 }` 固定。
- **中等宽度仍会撑破页面**：`.table-scroll` 之前只在媒体查询里出现，
  720~900px（平板竖屏、手机横屏）表格溢出时会把整页撑宽。
  给它补上 `overflow-x: auto`，小屏再改回 `visible`（那时已是卡片布局）。
- **模板 / 静态文件热更新**：`debug=False` 下 Flask 会缓存已编译模板，
  改完样式刷新还是旧的，排查界面问题时白白多绕一圈。
  开 `TEMPLATES_AUTO_RELOAD` + `SEND_FILE_MAX_AGE_DEFAULT = 0`。

### 三、新增的 8 个防回归断言

`TestMobileLayoutWiring`（`unit_tests/test_webapi_add_room.py`）。
这些断言的价值不在"测样式"，而在**防止下次改模板又把标签摘掉**：

| 断言 | 防的是什么 |
|---|---|
| `test_index_static_template_has_data_labels` | 概况页四个 `data-label` 齐全，且任务名不当标签 |
| `test_index_inline_js_keeps_data_labels` | 每个标签在静态模板 + `refreshTasks()` 里**各出现一次** |
| `test_tasks_page_js_keeps_data_labels` | 任务页四张表同样两处齐全 |
| `test_tasks_manage_has_data_labels_and_actions` | 管理页有标签、操作列带 `cell-actions` |
| `test_config_list_has_data_labels_and_actions` | 配置页同上 |
| `test_disabled_task_row_also_wired` | 停用任务行走同一段模板，也要接线 |
| `test_stylesheet_has_card_rules` | 卡片化四条关键规则存在 |
| `test_status_badge_does_not_wrap` | 徽章 `nowrap` + `inline-block` 不被改掉 |

另外每个页面都断言 `html` 里**没有** `white-space:nowrap` ——
内联样式一旦回流，媒体查询就失效了。

---

## 修复与加固：WebUI 上线后的一轮代码审查（2026-12-11）

WebUI 用了一天之后做了一次地毯式复查，找出 8 个真问题。
全部改动通过 **761** 个单元测试（原 749 + 新增 12）。

### 一、真 bug（会直接让功能失效或数据出错）

**1. 已停用的任务点「编辑」必然报 File not found**

`/tasks/manage` 给每个任务都生成了「编辑」链接（包括已停用的），
但 `config_edit()` 只在 `configs/` 里找文件。停用任务在 `configs/temp/`，
所以**这一类任务的编辑入口是坏的** —— 用户必须先「启用」才能改，很反直觉。

修复：两个目录都查，并且**保存回原目录**。编辑一个停用中的任务不会把它
偷偷启用；页头会显示橙色提示条说明这一点。

**2. 改名保存会留下两份配置 → 同一场直播录两遍**

原实现保存到新文件名后不删旧文件。DMR 的任务名就是文件名，
于是 `DMR-旧名.yml` 和 `DMR-新名.yml` 变成两个任务，同一个房间录两份。

修复：改名成功后删除旧文件；改名目标已被占用时**拒绝**保存（两个文件都不动）。

**3. 停用撞名加的时间戳后缀，恢复时没摘掉 → 历史进度全丢**

停用时若 `configs/temp/` 已有同名文件，会存成 `DMR-xxx-20261211190000.yml`
（不覆盖是对的）。但「启用」时直接把这个名字移回去，任务名就变成了
`xxx-20261211190000`，`logs/dmr_state.db` 里按任务名记的录制进度、
待上传队列全部对不上，表现为"任务重新开始了"。

修复：启用时识别 `-` + 14 位数字的后缀并去掉，恢复原名；
摘掉后若撞上正在跑的任务则拒绝并说明原因。

**4. 主播名里的 ` #` 会截断 output_dir，两个主播产物叠进同一目录**

YAML 里 `#` 前有空格就是注释。生成模板时 `output_dir` 是**裸拼**的：

```yaml
output_dir: ./直播回放/原视频/{name}     # name = "APEX #1 哥"
```

解析出来变成 `./直播回放/原视频/APEX` —— 所有带 `#` 的主播共用一个目录。
冒号、以 `-` 开头的名字同理。

修复：新增 `yaml_squote()`，把路径塞进 YAML 单引号标量（内部 `'` 转义成 `''`）。
WebUI 和命令行统一走 `build_task_yaml()`，不会再出现两个入口生成不同配置。

**5. 主播名被 sanitize 成空时写出 `DMR-.yml`**

`name = item['name'] or rid` 只在 `name` 是空串时兜底。如果名字是一串
纯符号（例如全角符号被清空），`sanitize()` 返回 `''` 但变量里是非空字符串，
于是文件名变成 `DMR-.yml` —— 第二个这样的任务会覆盖第一个。

修复：`sanitize(name) or rid`，并且写盘前再校验一次文件是否已存在。

### 二、健壮性与安全

- **登录不再 500**：`request.form['username']` 在字段缺失时抛 KeyError。
  手机自动填充、代理改写都可能漏字段，改用 `.get`。
- **口令恒定时间比较**：`secrets.compare_digest`，不再靠 `==` 的短路特性
  泄露「前几位对不对」。
- **挡住开放重定向**：`login_required` 会把 `next=` 带过来，原来登录后
  无条件跳回该值，`?next=//evil.com` 就是可用的钓鱼跳板。现在只接受站内
  相对路径。
- **Cookie 加固**：`SESSION_COOKIE_SAMESITE='Lax'` + `HTTPONLY`。
  所有写操作都是 POST，Lax 下跨站 POST 不带 Cookie，等于挡住了 CSRF。
- **WebUI 启动失败不再静默**：端口被占用时 `app.run()` 抛 `OSError`，
  这个函数跑在 daemon 线程里，异常只会往 stderr 吐一段 traceback，
  主程序照常跑、日志里也没记录 —— 用户只看到"网页打不开"。现在留一条
  明确的 ERROR，写明端口和可能原因。
- **登录失败记日志**：带用户名和来源 IP，便于发现爆破。

### 三、手机端体验

- **停用/启用加了确认弹窗**：这两个按钮改运行态，手机屏幕小、误触概率高。
- **任务多于 8 个时出现搜索框**：纯前端过滤，不打请求。
- **`<a href="javascript:...">` 改成 `<button>`**：iOS Safari 对锚点上的
  `javascript:` 有拦截倾向，且 button 天然有键盘可达性。
- **表格容器补 `.table-scroll`**：`index.html`、`tasks.html`、
  `config_list.html` 的表格原来没包，手机上会撑破页面。之前只改了新增的两页。
- **切到后台停止轮询**：`/` 和 `/tasks` 每秒 `fetch` 一次，手机锁屏后
  仍在跑（耗电 + 白算 JSON）。改用 `visibilitychange` 控制定时器。
- **`button.mini` 样式**：表格操作列的按钮在桌面端不该占满一整行。

### 四、顺带清理

- `_taskname_of()` 统一处理 `DMR-xxx.yml → xxx`。原来到处写
  `fn[len('DMR-'):-len('.yml')]`，`DMR-.yml` 会切出空串、`abc.yml` 会切出 `c`。
- `_list_task_files()` 挡掉 `.tmp` 残file。
- 删除任务时顺手清掉 `xxx.yml.tmp`（崩溃/断电后的残骸）。
- 坏配置在任务管理页显示**具体错误**，不再只说"解析失败"。
- 加主播失败时汇总成一条 error flash，不再静默吞掉。

---

## 新增：WebUI 加主播 / 任务管理（2026-12-09）

手机上加主播原来是「分享 → 打开浏览器 → 找到主播 → 复制链接 →
双击 `DMR-添加主播.bat`」，六步。现在一句粘贴就行。

全部改动通过 **749** 个单元测试（原 714 + 新增 35）。

### 首先修掉的一个真 bug：分享链接会误报 5 个假房间号

实测一条真实抖音分享文本：

```
8- #在抖音，记录美好生活#【yan🐑】正在直播，来和我一起支持Ta吧。
复制下方链接，打开【抖音】，直接观看直播！ https://v.douyin.com/fRTxTA9pTtI/ 2@3.com :9pm
```

`parse_room_ids()` 吐出 **5 个**结果，一个真的都没有：

| 误报 | 真实身份 |
|---|---|
| `7717316281631804175` | 短链跳转后的 **reflow 分享页 id**，不是房间号 |
| `227717319130612973833` | `bcm_share_id`，前面粘上了 `%22`（URL 编码的引号） |
| `2220261209225941` | `from_request_id` 前缀，同样被 `22` 污染 |
| `67558840` / `1796828389836` | `ug_share_id` 被从中间切成两半 |

**根因**：兜底分支用 `(?<!\d)(\d{8,})(?!\d)` 扫全文，短链展开后那一坨
URL 查询参数里全是长数字串，全被当成房间号。照这样跑会往里写 5 个垃圾任务。

**真正的 web_rid 藏在哪**：短链跳到 `webcast.amemv.com/.../reflow/<id>` 后，
页面内嵌 JSON（`\"` 转义过）里有 `"webRid":"536221292683"` 字段 ——
注意是**驼峰** `webRid`，不是 `web_rid`。实测：

```
douyin('536221292683').get_info()
-> ('新疆美人驾到，统统闪开', 'yan🐑', 'https://p3.douyinpic.com/...', None)
```

顺带确认：**移动端 UA 才能拿到这个字段**，桌面 UA 取不到；
未开播主播的 `live.douyin.com/<web_rid>` 页面同样带 `webRid`，
所以不必等开播也能加。

**修复**（`tools/add_room.py`）：

1. 分层提取，**能拿到 URL 就绝不走裸数字兜底**：
   `live.douyin.com/<rid>` → reflow 页抓 `webRid` → 短链展开后再判 → 裸 token
2. 裸数字兜底改为「整段 token 全是数字」且长度 6–15，不再全文扫数字串
3. 短链解析先 `HEAD` 再退回 `GET`（部分 UA 的 HEAD 不跳转）

### 新增页面

| 路由 | 作用 |
|---|---|
| `/add` | 粘贴分享文本 → 预览主播名 → 确认写入 `configs/DMR-<主播>.yml` |
| `/tasks/manage` | 列出启用 + 停用任务，支持停用 / 启用 / 删除 |
| `/tasks/disable/<f>` | **移动**到 `configs/temp/`（不是删除，随时可恢复） |
| `/tasks/enable/<f>` | 从 `configs/temp/` 移回 |
| `/tasks/remove/<f>` | 永久删除配置，要求 `confirm=yes` 二次确认 |

安全与稳健性：

- 预览与写盘分开（`action=preview|write`），粘错一个字不会多出任务
- 所有文件名走 `safe_config_name`，路径穿越（`..%5C`）已挡
- 写盘原子（`.tmp` + `os.replace`），避免半份 YAML 让任务从运行态消失
- 重复房间号不重复写；撞名（两个主播同名）自动追加房间号后 4 位
- 停用撞名时加时间戳另存，**绝不覆盖** temp/ 里的旧文件
- 已停用的任务也参与查重，不会被悄悄复活

「停用 = 移进 `configs/temp/`」是复用项目既有约定 —— `Config.check_update()`
只对 `configs/` 做**非递归** glob，temp/ 里的不会被加载。实测该目录已积累
108 个手工移走的文件，说明这套做法早就在用，这次只是做成按钮。

### 启用方式（需重启 DMR 才生效）

`configs/global.yml` 三处改动：

```yaml
dmr_engine_args:
  enabled_plugins: ['cleaner', 'downloader', 'render', 'uploader', 'webservice']
webservice_kernel_args:
  host: 0.0.0.0        # 原来只有 web_api: True，端口根本没监听
  password: '<强口令>'  # 默认 admin/admin 会被程序强制收窄回 127.0.0.1
```

**为什么以前 WebUI 从来没起来过**：`webservice_kernel_args.web_api: True`
只是个参数，插件不在 `enabled_plugins` 里就根本不会实例化，5000 端口
从未监听。

`enabled_plugins` 属于启动期读取，改完必须重启进程（配置是热加载的，
但只有 `global.yml` 变更时会打「需要重启」横幅）。

Windows 防火墙已加规则（仅放行 Tailscale 网段 `100.64.0.0/10` 到 5000 端口，
不暴露局域网/公网）。实测经本机 Tailscale 地址访问 `/login` 返回 200。

手机端访问地址就是本机的 **Tailscale 地址**（或它的 MagicDNS 名）：

```
http://<本机 Tailscale IP>:5000
http://<主机名>.<tailnet>.ts.net:5000     ← MagicDNS，IP 变了也不怕
```

> 具体 IP 与主机名属于部署环境信息，不写进公开文档；在
> `configs/global.yml` 所在机器上跑 `tailscale ip -4` 即可看到。

### 启用的实际结果（2026-12-09 23:46 已重启生效）

`tools/restart_dmr.py --timeout 120` 优雅重启后：

```
[webapi][info]: DanmakuRepo started at http://0.0.0.0:5000
[engine][debug]: Plugin webservice started.
```

- 5000 端口由**主进程本身**监听（PID 10436），随 `Start_Render.bat` 看门狗
  自动存活，重启机器也在 —— 不再需要任何额外进程
- 4 个正在录制的主播**全部自动重新开录**（分段号重开），0 ERROR
- 帧率修复同时生效（`GOP_MAX_SECONDS = 30.0` + `get_fps(..., strict)` 新签名）
- 经 Tailscale 实测 `/`、`/tasks/manage`、`/add`、`/api/tasks` 全部 200；
  `/api/tasks` 返回全部任务列表与渲染中队列

### 独立控制台（现在就能用，不必重启 DMR）

`tools/webui_standalone.py` —— 同一份 `WebApi` 代码，只是 `engine=None`：

```bat
.venv\Scripts\python.exe tools\webui_standalone.py
.venv\Scripts\python.exe tools\webui_standalone.py --port 5002
```

默认监听 `0.0.0.0:5001`（启动时会打印本机所有可用地址）。

**为什么这样也能用**：加主播本质上只是往 `configs/` 写一个 yml，
`Config.check_update()` 会在下个检查周期（约 10 秒）自动热加载 ——
**全程不需要 DMR 主进程参与**。所以录着播不方便重启、甚至主进程挂了，
都照样能加主播。

区别只有一个：「概况」页看不到录制进度（那只有主进程知道）；
加主播 / 任务管理 / 配置编辑 / 失败重试全部正常。

默认端口 **5001**，与主进程的 5000 不冲突，两者可以同时跑。
口令与绑定地址默认复用 `global.yml`；拒绝以空口令或默认 `admin` 启动。

---

## 修复批次：帧率误判导致 GOP/硬件编码双双失效（2026-12-09）

排查一条 12-07 的渲染日志时发现：**用来修 bug 的代码本身取错了值来源**。
三处联动缺陷，原版固有（可追溯到 10-18 基线快照），与 12-07 那轮修复无关。

全部改动通过 **714** 个单元测试（原 691 + 新增 23）。

### 现象

日志里出现自相矛盾的两句：

```
编码器收到的帧率不可用（0/1 或异常值），hevc_qsv 拒绝编码。改用固定 2000fps 重试。
GOP: 源帧率 2000 x 4 = 8000 帧关键帧间隔。
```

"改用固定 **2000fps**"去修"帧率异常"，必然是修不好的。

### 根因

抖音 TS 分段没有逐包时长，ffmpeg 扫完后会丢掉按时间戳量出来的真实帧率（22fps），
改用 SPS 里声明的 `time_scale/num_units_in_tick = 2000/1`；而同一份 SPS 又写着
`fixed_frame_rate_flag=0`（变帧率），所以 **2000 这个值本身没有意义**。

`FFprobe.get_fps()` 旧实现**无条件优先 `r_frame_rate`**，把这个 2000 原样返回。
于是两处一起中招：

1. **`_build_gop_args` 算出 `-g 8000`** —— 24fps 下等于 **333 秒一个关键帧**。
   实测 12-07 鱼子 21:07 那一段，全片只有 12 个关键帧，拖动进度条几乎无法定位。
2. **「补 `-r` 修帧率」的兜底逻辑用 `get_fps` 取修正值** —— 取的正是那个坏的 2000，
   于是 `-r 2000` 必然再被 QSV 拒绝，白等两轮 60 秒后降级软编。
   历史 21 次触发，**一次都没救回硬件**。

### 修复

- **`FFprobe.get_fps()` 增加可信区间校验**（`FPS_SANE_MIN=0.1` / `FPS_SANE_MAX=240`）。
  先试 `r_frame_rate`，超出区间才改用 `avg_frame_rate`；两个都不可信则返回 `fallback`。
  新增 `strict=True` 参数：拿不到可信值就返回 0，**绝不返回垃圾值**
  （供"补 `-r`"这种容错要求极高的场景用）。
  同时抽出了 `_parse_rate` / `_is_sane_fps`，顺带挡掉 `inf` / `nan` / `1/0` 这类脏数据。
- **`_build_gop_args` 增加 `GOP_MAX_SECONDS = 30` 收敛**：无论帧率怎么算错，
  关键帧间隔都不会超过 30 秒。
- **补 `-r` 改用 `strict=True`**：只接受可信区间内的帧率。拿不到可信值时
  **不补 `-r`**、直接说明清楚并走降级，省掉两轮注定失败的硬件重试（每轮 60 秒）。
- **软编降级路径补注释说明**：`vencoder_args` 里可能残留 `-r`，必须清掉
  （否则会把 VFR 源强补成 CFR）；`-g` 由 `render_helper` 每次按可信帧率重算，不会继承坏值。

### 验证

- 新增 `unit_tests/test_fps_sanity.py`（23 个用例）：帧率解析、可信区间判定、
  `get_fps` 取值优先级、`strict` 语义、GOP 收敛、以及"绝不把 2000 喂给编码器"的端到端断言。
- 真实文件实测：SPS 声明 2000 的 TS 现在返回 22.0；GOP 从 `-g 8000` 变成 `-g 88`。
- 真实渲染切片验证：成品关键帧**精确每 4.09 秒一个**（此前 400 秒）。

| 受影响场景 | 修复前 | 修复后 |
|---|---|---|
| 2000fps 假帧率的 TS | `-g 8000`（≈333 秒）+ 补 `-r 2000` 必失败 | `-g 88`（≈4 秒）+ 补 `-r 22` 可救回硬件 |
| 帧率完全不可信 | 补 `-r 2000` → 白等 120 秒 → 降级 | 直接降级，不浪费 120 秒 |
| `gop_multiplier` 配得过大 | 关键帧间隔跟着无限放大 | 收敛到 30 秒上限 |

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
