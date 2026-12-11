# AGENTS.md · DanmakuRepo

> **给 AI 助手的入口文件**（Codex / Cursor / Claude Code / Cline / Windsurf 等
> 工具约定会自动读取仓库根目录的 `AGENTS.md`）。
> 人类维护者请看 [`HANDOVER.md`](HANDOVER.md)，那才是完整交接文档。

## 你接手的是什么

**DanmakuRepo（DMR）**：Windows 上的无人值守直播归档系统。
自动发现 B 站/抖音开播 → 录制 → 拉弹幕转 `.ass` → ffmpeg 渲染"弹幕版" →
推百度网盘 → 微信通知。7×24 跑着，45 个主播（2026-11-29 实盘）。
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
python -m unittest discover -s unit_tests -t .   :: 769 个测试
python tools\check_imports.py                     :: 模块导入完整性（不会触发真实清理）
python tools\check_undefined_names.py             :: 未定义名字
python tools\doctor.py                            :: 体检（--export 出诊断包）
```

> **别忘了干净克隆也要能过**。测试里不许硬编码 `F:\DanmakuRepo`、不许读
> `configs/global.yml`（那是用户配置，公开仓库里只有 `global.example.yml`，
> 首次跑 `Setup.bat` 才生成）。2026-12-11 就栽了这两条，本地全绿、克隆一跑就挂。
> 自查方法：临时把 `configs/global.yml` 移走再跑全量。

## 当前状态（2026-12-11 23:20 快照，细节看 HANDOVER.md 第 2 节）

- DMR + 守护进程运行中（12-11 **23:12 重启**过，瘦身后的新 PID 见 `tools/check_dmr_alive.py`）
- 任务配置 49 个启用 + 110 个停用（`configs/temp/`）；状态库 `logs/dmr_state.db` 1.2MB
- 录制目录：`直播回放/原视频/<主播>/` + `直播回放/弹幕版/<主播>/`
- 计划任务：`DMR_Boot` / `DMR_SessionWatch` / `DMR_Desktop` / `DMR_云端上传审计` / `DMR_配置快照`
- `enabled_plugins` = `['cleaner', 'downloader', 'render', 'uploader', 'webservice']`
  —— 顺序=启动顺序，cleaner 必须在前（纯消费者），downloader 在 render 前、uploader 在 render 后
- **WebUI 已启用**：`0.0.0.0:5000`，强口令（见 `configs/global.yml`，不入库）。
  手机经 Tailscale 访问 `http://<本机 Tailscale IP>:5000`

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
