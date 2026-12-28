# AGENTS.md · DanmakuRepo

> **给 AI 助手的入口文件**（Codex / Cursor / Claude Code / Cline / Windsurf 等
> 工具约定会自动读取仓库根目录的 `AGENTS.md`）。
> 人类维护者请看 [`HANDOVER.md`](HANDOVER.md)，那才是完整交接文档。

## 你接手的是什么

**DanmakuRepo（DMR）**：Windows 上的无人值守直播归档系统。
自动发现 B 站/抖音开播 → 录制 → 拉弹幕转 `.ass` → ffmpeg 渲染"弹幕版" →
推百度网盘 → 微信通知。7×24 跑着，**52 个任务配置**（2026-12-14 实盘；`configs/temp/` 另有 110 个停用）。
录制期还会自查坏流与清晰度换档，坏源不在渲染上白烧。

**生产目录**：`F:\DanmakuRepo`（本机）· Python 3.11 venv · 主入口 `main.py`

## 动手之前，按这个顺序读

1. **`HANDOVER.md`** —— 状态快照、架构地图、**14 条铁律**、坑速查表、待办、命令速查
2. **`docs/maintainer-log.md`** —— 完整历史：每处改动的原因与踩过的坑（末尾是最近的大改）
3. **`docs/project_state.md`** —— 设计取舍
4. **`tools/README.md`** —— 58 个工具脚本按用途分组（找东西按"我要干什么"翻）

读完后你必须能回答：*这项目在干什么 / 现在什么状态 / 哪些事不能做 / 出事查哪*。
答不上来就别改代码，先继续读。

## 绝对不要做的事

| ❌ 禁止 | 原因 |
|---|---|
| 删 `直播回放/弹幕版/**` 任何文件 | 成品，用户要求永久保留（判据：文件名含 `（弹幕版）`） |
| `rm` / `rmtree` 删录像、配置、状态库 | 不可恢复的数据丢失 |
| 把 `configs/`、`rclone.conf`、Server酱 key 提交进 git | 泄露（`.gitignore` 已排除，别绕过） |
| 改 `DMR/` 包名 / `DMR-*.log` 前缀 / `configs/DMR-*.yml` 前缀 | 缩写 DMR 是有意保留的，改包名要动 363 处 import |
| 在无人值守路径里用 `input()` | 会挂死（session 0 无控制台） |
| 用 `except: pass` 掩盖错误 | 会静默死（开播通知曾因此死两周） |
| 硬编码盘符或绝对路径 | 一律走 `DMR/paths.py` |
| 改 bat/cmd 不用 Edit 工具后不做 CRLF 校验 | 编辑器会把 CRLF 换成 LF → cmd 静默失败 |
| 绕过 `DMR/utils/toolsmgr.py` 直接找 ffmpeg/rclone | 本机工具不在 PATH 里，要读注册表 PATH |
| 提交 `logs/` `.temp/` `直播回放/` `.venv/` | 运行时产物，不入库 |

## 改代码的规矩

- 路径：`from .paths import p, CONFIGS, LOGS, TEMP, system32, powershell_exe`
- 外部工具：`from .utils.toolsmgr import find_tool` → `find_tool('ffmpeg')`
- 写文件（配置/状态）：**原子写**（temp + `os.replace`）
- 多实例共用一份 JSON（如 `.temp/retry_requests.json`）：**读-合并-写 + 进程级锁**，
  不能各持一份内存副本整份覆写（45 个任务共用，谁后写谁抹掉别人）
- 构造函数里**不要有写副作用**（清理、删除、重投任务）。需要的话做成显式参数，
  默认关闭（例：`Cleaner(..., rearm_pending=False)` 给只读脚本用）
- 异常：一律 `logger.warning(...)`，不吞
- **`DMR/` 下代码不热加载** —— 改完必须重启：`python tools\restart_dmr.py`
  （桌面「DMR-重启」）。别手打 Stop+Start，会留下孤儿分段。

## 验证

```bat
python -m unittest discover -s unit_tests -t .   :: 838 个测试
python tools\check_imports.py                     :: 模块导入完整性（不会触发真实清理）
python tools\check_undefined_names.py             :: 未定义名字
python tools\doctor.py                            :: 体检（--export 出诊断包）
```

> **别忘了干净克隆也要能过**。测试里不许硬编码 `F:\DanmakuRepo`、不许读
> `configs/global.yml`（那是用户配置，公开仓库里只有 `global.example.yml`，
> 首次跑 `Setup.bat` 才生成）。2026-12-11 就栽了这两条，本地全绿、克隆一跑就挂。
> 自查方法：临时把 `configs/global.yml` 移走再跑全量。

## 当前状态（2026-12-28 · v6.2.0 快照）

- DMR + 守护进程运行中（实查 `tools/check_dmr_alive.py`；Batch 3 后空闲内存从 ~239 MB 降至 **~75–81 MB**）
- 任务配置 **51 个**启用 + 停用归档（`configs/temp/`）；状态库 `logs/dmr_state.db` 已启用 `journal_size_limit=8MB` 与启动/关闭/每 6 小时自动 `wal_checkpoint(TRUNCATE)`
- 发行版 **`v6.2.0`**（tag 打在 `public` 分支）；测试 **920+ 全绿**
- 桌面快捷方式新增 **`DMR-打开WebUI.lnk`**（调用 `Open_WebUI.bat` → `tools/open_webui.py`，动态读取端口与 Tailscale HTTPS 域名，重启通知自动附带 WebUI 链接）
- 2026-12-28 三批升级要点：① 抖音弹幕 ACK 帧与礼物连击 TTL 聚合修复 + 心跳传播异常 + 看门狗改用 `last_ws_time`；② WebUI 禁用 `/api/put_message`、拦 `global.yml`、修 XSS/CSRF/线程锁、`Render`/`Uploader` 重试去重、`ffprobe.get_duration`、`dmrender` 跳重试与软编去 `hwaccel_args`、`emergency_clean` fail-closed、`Cleaner` 目录硬保护；③ `FFprobe` 缓存、流式早期退出 `mediahealth`、`PlatformCoordinator` 共享连接池/令牌桶/快照缓存、`AssWriter` 持久缓冲句柄、WebUI KPI 指标条 + `/api/metrics` + SSE 实时控制台 + ETag 304。
- **WebUI 已启用**：`0.0.0.0:5000`（Tailscale Serve HTTPS 反代 `https://win-xxx.tailXXXX.ts.net/`，仅 tailnet 内可达）；会话密钥持久化在 `.temp/webui_secret.key`（已 ignore）

### 2026-12-13 凌晨：手机打不开的真因 + 路由器侧 Tailscale 体检

**「去掉 `https://` 就好了」不是证书问题，是把明文端口套了 TLS：**

| 地址 | 结果 |
|---|---|
| `https://100.x.x.x:5000` | 000（5000 是**明文** HTTP，服务端不说 TLS） |
| `http://100.x.x.x:5000` | 200 |
| `https://100.x.x.x/`（裸 IP，443） | 000（443 反代靠 **SNI** 选证书） |
| `https://win-e462mto1sb0.tail506a91.ts.net/` | 302 → 登录页 |

**记法：443 + 域名走 HTTPS；5000 永远是 `http://`。**

路由器（ImmortalWrt 25.12.2，tailscale `1.104.1-r1` → **`1.106.4-r1`**）实测：

- ✅ `advertise_routes=192.168.10.0/24`、`accept_routes=1`、`exit_node_allow_lan_access=0`、独立 `tailscale` firewall zone
- ⚠️ **`disable_magic_dns=1`** → `100.100.100.100:53` **没监听**，`.ts.net` 在 LAN 上解析不了；**不能**把解析指到 `100.100.100.100`（黑洞）
- 根因：dnsmasq 上游 `127.0.0.1#5053`（阿里 DoH）+ `noresolv=1`，**公共 DoH 不认识 `.ts.net`**
- 已加单条静态解析（`/etc/config/dhcp`，备份 `.bak-20261213`）：
  `dhcp.cfg01411c.address='/win-e462mto1sb0.tail506a91.ts.net/100.x.x.x'`
  —— **只解决这一台**，其他主机名仍解析不了；整体支持要开 MagicDNS，会改变整个 LAN 的 DNS，暂不动
- 手机上的 Loon 自带 Tailscale 客户端（`loon-ios-0e5c23`），**自己就是 tailnet 节点**，
  走 IPv6 P2P，**不改子网路由也不依赖路由器 DNS** —— 所以 MagicDNS 没开也照样能连
- **升级坑**：`apk add --upgrade tailscale` 要跑 ~4m45s，期间新版 CLI 配旧版 daemon
  （`client version != tailscaled server version`），**必须 `/etc/init.d/tailscale restart`**
  才算切换完（state 不变，不用重新认证）

### 2026-12-13 深夜：UU远程 一 Connect，DMR 就跟着控制台一起没了

用户描述：手机 UU远程 不顺手 → 改用手机 RDP 连了一下 → 电脑 UU远程 要求解锁 →
解锁后"好像看到终端窗口一会儿就没了" → WorkBuddy/UU/终端眼里全空 →
再用 RDP 连，DMR 自己起来了。

**根因**：`session 1` 是唯一交互会话。UU 用 **Connect**（`GameViewerServer.exe`
的事件 59 `RpcConnectImpl`）重建窗口站，不是 RDP 那种 **Reconnect** 附着。
重建 → 附着在同一控制台上的 `Start_Render.bat` + DMR 一起收到 `CTRL_CLOSE_EVENT`
被终结（日志只有 `received signal 15`，**没有**「优雅停止完成」）。
`explorer` / WorkBuddy **从未退出** —— "桌面空了"是那个不完整视图的错觉。
DMR 是 20:44:27 RDP 连入**产生解锁事件**、`DMR_SessionWatch` 发现没进程才拉起的。

**已验证走不通**：「注册 `SetConsoleCtrlHandler` 优雅收尾」。实测三种写法
（不注册 / `return TRUE` / handler 内 `FreeConsole`）进程**全部 6 秒内死**。
`CTRL_CLOSE_EVENT` 是通知不是询问。要彻底免疫只能让 DMR 不依附控制台
（`pythonw` + 日志），代价是丢掉那个控制台窗口 —— 未采纳。

**已做**：
- `LOGGED_IN_DEAD_GRACE` 1800 → **180**（原值意味着纯 UU 场景裸奔半小时）
- 新增 `launch_in_desktop()`：backstop 先 `schtasks /run /tn DMR_Desktop`
  借任务计划程序把窗口搬回用户会话，失败才退 session 0 前台启动
- 测试 **827 → 834**，新增 `TestBackstopDelivery` 6 条

**⚠️ 测试写法红线**：`m.time` / `m.subprocess` 是全局模块对象，
直接 `m.time.sleep = ...` 会污染同批 15 个无关用例（实测踩到）。
一律用 `unittest.mock.patch.object(...)`。

**运维口径**：尽量只用一种远程工具。UU ↔ RDP 交替每次都会重新锁定会话 →
每次都要重输密码（`fSingleSessionPerUser=1`，安全设计，无解）。

### 2026-12-13：`push_all.py` 把「没推上去」报成「无变化」

TLS 断线推成半截（本地 `public` 有 `2b241f3`、远端 `origin/main` 停在 `e61b893`），
重跑脚本时因 worktree 干净直接 `return 'nochange'`，**压根没查远端**。

**判别法**：`git status` 干净 + 脚本说无变化，**都证明不了远端已同步**。
必须 `git ls-remote origin main` 比 sha。

**已修**：新增 `settle_nochange()`，本地干净时再核远端 sha，不一致就补推；
查不到远端（离线）时打印提示但不推、不抛。两条 nochange 分支（公开/私有）都改走它。
`unit_tests/test_push_all.py` 4 条，其中一条直接读源码断言 `settle_nochange(`
出现 3 次（1 定义 + 2 调用）—— 防止有人改回直连 return。测试 834 → **838**。

**推送走哪个代理**：`git push` 会用 env 里的 `HTTPS_PROXY=127.0.0.1:14388`，
那是 WorkBuddy 沙箱自己的代理（只放行白名单域名，github 会被 TLS 掐断）。
GitHub 要用 Clash 的 `7890`：

```bash
env -u HTTPS_PROXY -u HTTP_PROXY git -c http.proxy=http://127.0.0.1:7890 push ...
```

### 2026-12-13：控制台「一堆 code 400」日志里查不到 —— 找错流了

用户报告的原话值得原样保留：「**我当时确实在控制台看到了一堆 400，然后翻了日志，
好像确实没看到控制台显示的那些**」。两句都是真的，因为**它们本来就是两个流**。

**根因：handler 只挂在具名 logger `DMR` 上，root 是空的。**

- `main.py`：`logger = logging.getLogger('DMR')` + `addHandler(...)`，root 没有 handler
- `webapi.create_app()`：`logging.getLogger('werkzeug').setLevel(ERROR)`，**没挂 handler**
- werkzeug 的 `_internal._log()` 首跑时用 `_has_level_handler()` 沿 parent 查到 root，
  发现一个都接不住 → **自己挂一个写 `sys.stderr` 的 `_ColorStreamHandler`**

于是 werkzeug 的输出只进 stderr（控制台），**永远不进 `logs/DMR-*.log`**；
`Start_Render.bat` 把 stderr 并进同一个控制台，所以"看得见、查不到"。

**那些 400 是什么**：`16 03 01` 是 TLS ClientHello 记录头 —— 就是**把 `https://`
打到明文端口 5000**（12-12 修 HTTPS 那次踩的坑在服务端的投影）。werkzeug 拿它当
HTTP 请求行解析 → `Bad request syntax` → 400。其余来源是端口扫描。
**不影响录制，不需要处理。**

**顺带发现的真实盲区**：root 空着意味着 `urllib3` / `aiohttp` / `requests` /
`websockets` 的 WARNING、ERROR **从来没进过日志**（重连失败只在一闪而过的控制台里）。

修法（`DMR/utils/werkzeuglog.py` 新增 + `main.py` 一行调用）：

| 组件 | 要点 |
|---|---|
| `install()` | 摘掉 werkzeug 自挂的 stderr handler，换「落盘 relay + 控制台聚合器」，`propagate=False` |
| `_NamedRelayHandler` | 落盘前把 `record.module/name` 改成 `werkzeug` |
| `_AggregateHandler` | 4xx 按「状态码 + 60 秒窗」聚合，**5xx 不聚合** |
| `_NotOwnedFilter` | root 那份 file_handler 排除 `DMR*`/`werkzeug`，避免写两遍 |

**两个必踩的细节**：

1. **`%(module)s` 取的是打日志的文件名**。werkzeug 在 `werkzeug/_internal.py` 里
   创建日志，不改 `record.module` 会写成 `[_internal][ERROR]:`，事后认不出是谁。
2. **root 挂 handler 后 `DMR` 必须 `propagate=False`**，否则 `DMR.engine` 的日志
   先经 `DMR` 的 handler、再冒到 root，文件里出现两遍。

测试 `unit_tests/test_werkzeug_log.py` 16 条（不起 Flask、不联网），
总数 **811 → 827**。端到端实测：5 个 TLS 握手包 → 控制台 1 条聚合提示、
日志 5 条原始行、`GET /` 仍 200。

### 2026-12-13：抖音弹幕 KeyError 'nickName'（真 bug，已修）

日志里成对出现的 `[danmaku][error]: 'nickName'` + `弹幕下载线程异常退出，正在重试...`。

**根因不是"少个字段"，是异常逃逸路径太短**：`decode_msg` 被 websocket 收包循环
直接调用，任何一条消息解析失败 → `KeyError` 冒到 `fetch_danmaku` →
`asyncio.gather` → `dmc_task` 整条连接挂掉 → **退避 15~60 秒**，
这期间该场次弹幕**全丢**。所以修的时候补默认值只是第一步，重点是
**帧循环里兜一层**（`_decode_one` 单条 try/except），坏消息丢一条、其余照收。

- 三处 `data['user']['nickName']` → `_nick(data)`：昵称 → 短号 → 数字 id → 空串
  （抖音的机器人号/带货号常常只有 `id`；`MessageToDict` 只输出**已设置**字段，
  所以 proto3 默认值不会替你把 `nickName` 补成空串 —— 这也是硬取必炸的原因）
- 礼物：`data['gift']['name'/'diamondCount']`、`data['repeatCount']` 全部 `.get()` 兜底
  （「粉丝团灯牌」「互动礼物」这类无实物礼本来就没有这些字段）
- `if 'combo' in gift and not 'repeatEnd' in data` → `'repeatEnd' not in data`
  （原写法依赖 proto3 默认值不出现在 dict 的巧合，语义相同但别再靠巧合）
- 无身份的入场消息（连 id 都没有）直接不产出，否则渲染出来只有「来了」
- 实测 12 次 KeyError 集中在 `<房间号A>`（忧郁敏）与 `<房间号B>`
- 测试 `unit_tests/test_douyin_decode.py` 13 条（构造 protobuf+gzip 帧，不联网），
  总数 **798 → 811**；核心用例是 `test_one_bad_message_does_not_kill_the_frame`

**顺带澄清一个误读**：用户报"一堆 code 400"。全量日志正则扫
`(code|status|errno)[\"']?[:=][\"']?400\b` 命中 **0**。日志里所有 `400` 来自
① 毫秒时间戳 `,400][`（35 处）② 配置里的 `86400` 秒（769 处）
③ `frame=240027` / 文件大小 / UUID 片段。

**真正的两类错误**（都不是代码 bug）：

| 现象 | 次数 | 性质 |
|---|---|---|
| `HTTP error 404 Not Found`（抖音 CDN 签名地址失效） | 123 行 | 自动重连范畴 |
| `KeyError: 'nickName'` | 12 | 本篇修的真 bug |

404 进一步拆：**61 次是开场即 404**（拿到的流地址已过期），
50 次流中断里 18 次录到 <20 秒、17 次录到 >30 分钟才断 —— 说明退避逻辑
（`_attempt_secs >= 60` 就立即重连、不浪费退避）工作正常，不是录制器的问题。

### 2026-12-12 深夜：WebUI 接上 Tailscale HTTPS

手机上的 `http://100.x:5000` 顶「不安全」提示、iOS 不给钥匙串填充。
现在多一条 `https://win-e462mto1sb0.tail506a91.ts.net`（Let's Encrypt 免费证书，
serve 模式自动续期）。**四条必须记住的：**

1. **HTTPS 不是安全加固**。Tailscale 本来就是 WireGuard 端到端加密，
   浏览器那条警告只是因为它不认 WireGuard。开 HTTPS 的收益是
   「消掉警告 + 钥匙串可用 + URL 里没端口」，攻击面基本没变 ——
   真正的门始终是 tailnet 登录态 + WebUI 强口令。
2. **Funnel ≠ Serve**。控制台引导会把 Funnel 一起勾上（默认勾选），
   但 `serve` 只在 tailnet 内、`funnel` 是**公开到整个互联网**。
   录播机绝不能走 Funnel。`tools/webui_https.py` 现在会检测并报警。
3. **`tailscale serve --bg` 在 Serve 未启用时退出码是 0**，只打印一句
   `Serve is not enabled on your tailnet`。只看 returncode 必然误判 ——
   判断外部命令成败要读输出，不能只看状态码（这条在项目里已经踩过第二次）。
4. **证书会把机器名写进 Certificate Transparency 公开日志**。域名删不掉
   就是因为 tailnet 名字由 Tailscale 生成（防止暴露组织名）。
   所以**机器名不要起真名/公司名**再签证书；`win-e462mto1sb0` 是默认随机名，
   安全。

配置存放：`C://ProgramData//Tailscale//server-state.conf`，由 Tailscale 服务
（Automatic 开机自启）恢复，**不依赖 DMR 进程** —— DMR 重启不影响 HTTPS。
回滚：`tailscale serve reset`。

---

### 2026-12-12 上午：全量展示靠排序 + 状态不再像按钮 + 登录长期有效

用户看了凌晨那版之后又提三条：不要「收起未开播」、状态看着像按钮、
登录能不能几乎永久。**最重要的五条经验：**

1. **状态 ≠ 动作，视觉上必须分开**。`.status-badge` 的绿底白字圆角块和
   `button.mini` 的「停用」是同构的，用户直接读成「两个按钮错开了」。
   状态用**左侧色条 + 小圆点**（颜色承担语义），动作才用按钮；
   状态不要单独占一列 —— 占列就会和操作列各自成行，看着就错位。
2. **「最后开播」这类字段先算覆盖率再写排序**。状态库 `sessions` 表只有
   31 行 / 12 个任务，任务是 49 个 —— 只读状态库时 3/4 的任务都显示
   「很久没开播」，排序等于没排。**双路合并取较大值**（状态库 + 目录
   文件名里的 `{CTIME}`）才覆盖得全。同类教训：任何「拿不到就退化」的
   降级路径，上线前先量一下降级比例。
3. **文件名里的时间戳比 mtime 准**。一场 6 小时的直播，mtime 是**结束**
   时刻；`{CTIME}` 模板给的是开播时刻。认不出的文件才退回 mtime。
   代价要一起算：56 个目录 `scandir` 2ms，再加 30 秒缓存兜住每秒轮询。
4. **名字列用 `1fr` 会把后面的列推到屏幕正中**。三列网格里第一列必须
   **封顶**（`minmax(0, 18em)`），中间 `1fr` 只作弹性留白，才能把动作
   钉在最右边缘。这是「房间号离名字很远」的直接原因。
5. **默认值要按真实分布定**。49 启用 + 110 停用，全列出来页面高 15230px；
   「隐藏已停用」默认勾上 → 4907px。但概况页**反过来**：用户要求
   全部展示、只靠排序，别自作主张再收起一次。

**登录那块**：用户说「甚至不用密码，我觉得都还行」，但**没有**关掉
`force_login` —— 它是 tailnet 里唯一挡住「别的设备误操作」的门。
改成 `session.permanent` + 3650 天 + 密钥持久化，等价于「登录一次管十年」。
要收紧在 `webservice_kernel_args` 加 `remember_days: 30`。

---

### 2026-12-12 凌晨：概况页排序 + 管理页行式网格 + 登录自动填充

用户第二轮截图提了四件事：概况页看不到谁在播、每张卡片太占空间、
登录页不弹钥匙串、管理页「编辑·删除」独占一行左边空一大片。

**这一轮最值得记住的五条：**

1. **排序要放后端**。`/api/tasks` 是共用接口，只在前端排只能救概况页；
   而且必须有**稳定的二级键**（这里是名字），否则每秒全量重建 DOM 时
   卡片会在两次轮询之间换位置，看起来像在闪。
2. **`<table>` 在窄屏没有活路**。要么整张压窄（列被挤成竖条）、
   要么横向滚动（必须右滑）。要卡片布局就用 `div` + CSS grid，
   一套模板桌面 4 列 / 手机 2 列，不用 JS 也不用重复标记。
3. **默认值要按真实分布定**。49 启用 + 110 停用，全列出来页面高 15230px。
   「隐藏已停用」默认勾上 → 4907px。（概况页「收起未开播」已在同日上午
   被用户推翻，改成全部展示靠排序 —— 见下一节。）
4. **模板产出 + JS 读取的字段是契约**（这里是 `data-disabled`）。
   两边少写一处，功能静默失效且不报错 —— 必须有断言卡住。
5. **iOS Safari 的钥匙串自动填充只在 HTTPS 生效**，明文 HTTP 被系统
   主动屏蔽，任何前端写法都绕不过去。`tailscale cert` 返回
   `your Tailscale account does not support getting TLS certs` 是因为
   tailnet 没在管理控制台启用 HTTPS 证书（`CertDomains: None`，CLI 改不了）。
   退路是「持久化会话密钥 + 30 天 Cookie」，正常只需输一次口令。
   体检/配置工具：`python tools/webui_https.py`（`--serve` 才会真执行）。

**顺手改的**：`DMR.utils` 是星号重导出的集中地，但它只导 `utils/` 下的
子模块，**不含 `DMR.paths`** —— `TEMP` 从来没进过 utils。
`from DMR.utils import *` 拿不到它，必须显式 `from DMR.paths import TEMP`，
否则 `.temp/` 那套持久化直接 `NameError`（这个坑本轮真踩了一次，
靠 `python -c "from DMR.utils import *; 'TEMP' in dir()"` 才验出来）。

### 2026-12-11 晚：手机端三个页面显示异常

用户从手机截图报了三处：概况页状态徽章怪、任务管理页有大空行 + 后三列离得远 +
要右滑、配置文件页「编辑/删除」排版怪。

**根因不是某一行 CSS，是「CSS 写好了、模板没接线」** —— 上一轮加的卡片化规则
依赖 `<td data-label="…">` 和 `td.cell-actions`，四个模板一处都没加。

修的四件事，都是以后改 WebUI 必须守住的：

1. **`data-label` 要给两处**：静态模板 **和** JS 重建表格用的模板字符串。
   只改静态的话，概况页/任务页首屏正常、一秒后全部退回无标签状态。
   `TestMobileLayoutWiring` 里有断言卡住这个（每个标签要求出现 2 次）。
2. **内联 `white-space:nowrap` 会压过媒体查询** —— 操作列那处内联样式
   就是"必须右滑"的直接原因。间距一律走样式表（`td.cell-actions`），
   模板里不写内联样式。
3. **`tr` 变 block 后要补 `box-sizing: border-box`** —— 否则 padding + border
   加在 100% 之外，卡片比容器宽 20 多 px，还是会有一点点横向滚动。
4. **`data-label` 用 grid 不用 flex + space-between** —— 后者把值顶到卡片最右边缘，
   四个字横跨 400px 就是"离得很远"。`4.5em + 1fr` 固定标签列，
   且子元素要 `grid-column: 2`（一格多个元素时后面的会掉进标签列）。

顺手还改了：状态徽章 `nowrap` + `inline-block`；`.status-stopped` 从纯黑
改成 `#2f2f2f` 底（纯黑压在 `#232323` 卡片上几乎看不见）；
未开播时「时长」列给 `—` 而不是重复写「未开播」；
`.table-scroll` 补 `overflow-x: auto`（720~900px 中等宽度表格会撑破页面）；
Flask 开 `TEMPLATES_AUTO_RELOAD` + `SEND_FILE_MAX_AGE_DEFAULT = 0`
（否则改完样式刷新还是旧的，白绕一圈）。

### 2026-12-11 这一轮做了什么

`/add` + `/tasks/*` 上线一天后做了一次地毯式复查，修掉 8 个真问题
（详见 `docs/CHANGELOG.md` 顶部「修复与加固」一节）。最值得记住的三个：

1. **`config_edit` 原来只查 `configs/`** —— 任务管理页给停用任务也生成了「编辑」
   链接，一点就 File not found。现在两个目录都查，保存回原目录。
2. **停用撞名的时间戳后缀，启用时没摘** → 任务名变了，`dmr_state.db` 里
   按任务名记的进度全丢。现在识别 `-\d{14}$` 并恢复原名。
3. **主播名里的 ` #` 会截断 `output_dir`**（YAML 注释）→ 两个主播产物叠进
   同一目录。现在走 `yaml_squote()`，WebUI 和命令行统一用 `build_task_yaml()`。

**排查这类问题的抓手**：`os.path.join` 拼出来的路径没加引号就进 YAML、
文件名直接当任务名用（改了名 = 新任务）、两个入口各写一份相同的生成逻辑。

## 未验证 / 待办（别当成已完成）

1. ~~目录新布局（`原视频/` + `弹幕版/`）未经端到端验证~~ **✅ 2026-11-04 已验证通过**
2. `hevc_qsv` 硬件编码不稳定（与 Intel Arc 蓝屏 0x113 可能同源）—— 建议更新显卡驱动
3. Server酱³ 的 key 曾在代码里硬编码并进了 git 历史 → **已外置到 `.login_info/notify_key.txt`，
   旧 key 仍可去后台重置**（历史里的那份要作废）。⚠️ 但用户 11-06 明确表态
   "serve酱不急，几乎没有额度，安全的很" —— **不要催用户做这件事**
4. Linux 移植未做（启动层是 bat/计划任务/COM），清单见 `docs/跨平台.md`
5. 录制期守护 / 渲染体检是 2026-11-28 新增的，判据在 `docs/maintainer-log.md` 里；
   改它之前先读那三节，阈值都是拿真实坏源（vvu 17:08）和正常源（0 次宏块错误）标定的
