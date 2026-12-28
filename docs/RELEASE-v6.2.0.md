# v6.2.0 —— 弹幕礼物修复、实时 WebUI 控制中心与全链路性能优化

> 发布日期：2026-12-28
> 基线：v6.1.1（2026-12-07）
> 适用范围：Windows 无人值守长期运行。配置**完全向后兼容**，无需修改 `configs/`。

---

## 一句话

完成全仓四路代码审计与三批连续升级：根治抖音弹幕频繁超时与**礼物弹幕失效**、将 WebUI 升级为带 **SSE 实时控制台与 KPI 指标条**的安全暗色控制中心、引入 **PlatformCoordinator 共享连接池**（空闲内存从 ~240 MB 降至 ~80 MB），并补齐 SQLite WAL 自动截断、动态 WebUI 入口与 920+ 单元测试。

---

## 重点一：抖音弹幕超时与礼物失效根治

- **修复 ACK 帧写错字段**：原先将 `obj.payloadType` 覆盖为 `internalExt` 且 `obj.payload` 留空，导致服务端约 10~30 分钟后断开推送。现改为 `payloadType='ack'` + `payload=internalExt.encode('utf-8')`。
- **修复礼物弹幕失效**：新增 `GiftComboAggregator`（TTL 4s），按 `(groupId, userId, giftId)` 聚合连击数量。抖音 `webcast5` 缺失 `repeatEnd=1` 时不再整条丢弃，而是在连击停止 4 秒后自动结算输出。
- **心跳与看门狗修正**：`heartbeats()` 遵循平台 `heartbeatInterval`（10s），发送失败立即抛出重连，并每秒触发礼物连击 TTL 刷新；`fetch_danmaku()` 正确处理 `CLOSE`/`CLOSING`/`PING`/`PONG`；看门狗改用 `last_ws_time`（收到任意 WS 帧即刷新），冷清房间不再每 5 分钟误超时；重连前 `await` 取消的旧任务防止会话泄漏。
- **radio 语音线路跳过**（12-20 已落地合并）：自动识别路径 `/radio/` 的纯语音占位流并跳过，每 60 秒复查视频线路是否恢复。

---

## 重点二：WebUI 实时控制中心、安全加固与动态入口

- **安全封堵**：
  - 禁用无校验的任意总线注入接口 `POST /api/put_message`（返回 403）。
  - 禁止通过 `/config/edit/global.yml` 与 `/config/delete/global.yml` 读写删全局配置（返回 403）。
  - 修复 `tasks.html` 动态 `.innerHTML` XSS 与 `tasks_manage.html`/`config_list.html` 内联 JS 引号逃逸；补同源 `Origin`/`Referer` CSRF 校验；修复 `/api/check_config` 非 JSON 500。
  - 补全 `Downloader` / `Render` / `Uploader` 与缓存读写的线程锁，并为 `Render.retry_task` / `Uploader.retry_task` 加上队列去重。
- **实时观测与体验升级**：
  - 新增 `DMR/WebService/metrics.py`（`/api/metrics`），汇总磁盘水位、24 小时产出/场次、SQLite WAL 大小与待清理队列。
  - 概况页新增 **4 项 KPI 指标条**与**主播实时筛选**；`/api/tasks` 支持 **ETag `304`** 与前端指纹比对避免无变化重绘。
  - 控制台升级为 **SSE 实时日志流**（`/api/events/console`，支持 10 类事件着色筛选，断线自动回退轮询），并缓存心跳扫描结果。
  - 全面打磨扁平暗色控制室视觉（深曜石底 `#090b10`、等宽数字、细暗色滚动条、毛玻璃顶栏，零渐变）。
  - 修复登录后 `next` 相对路径回跳；WebUI 改用 `make_server` 支持真正优雅关闭。
- **动态入口**：新增 `tools/open_webui.py` 与 `Open_WebUI.bat`（及桌面快捷方式 `DMR-打开WebUI.lnk`），自动读取端口与 Tailscale Serve HTTPS 域名；重启微信通知自动附带当前 WebUI 链接。

---

## 重点三：性能提速与架构升级

- **平台请求协调器**（`DMR/LiveAPI/coordinator.py`）：51 路监控共享 `requests.Session` 连接池（16/32）、令牌桶限速（抖音 2.5 req/s）、REST 与弹幕 WS 共享房间快照（开播瞬间 5→1 次请求）、空响应全局节流刷新 `ttwid`；`webmssdk.js` 内存缓存；轮询增加 ±15% 随机抖动。**实盘空闲内存由 239 MB 降至 ~75–81 MB**。
- **媒体探测与体检提速**：`FFprobe.run_ffprobe` 按 `(abspath, size, mtime_ns)` 缓存；渲染前体检改用容器时长估算偏移（省掉每次 15 秒全量扫包）；`mediahealth` 重构为流式读取 stderr 并达阈值提前终止（按实际分辨率算宏块阈值），配合整片顺序解码复核消除 seek 假阳性。
- **弹幕写入与上传优化**：`AssWriter` 改用持久缓冲句柄 + 全流程持锁，`open()` 先关旧句柄避免 Windows 改名冲突；`RawFFmpegRender` 改用定长 deque 流式读取尾部防止坏源刷爆内存；`StreamgearsDownloader` 对 FLV 关闭 TS SPS 扫描。

---

## 重点四：数据安全与 7×24 长跑稳定性

- **SQLite WAL 自动截断**：开启 `journal_size_limit=8MB`，新增 `checkpoint('TRUNCATE')` 并在关闭与每 6 小时维护中执行（实盘 `-wal` 从 4.1 MB 归零）。
- **渲染与上传修复**：修复 `FFprobe.get_duration()` 误减 `start_time` 的公式；帧率不可修或补 `-r` 仍失败时真正跳过硬件重试；软编降级清空 `hwaccel_args`；删除 `out_dur <= 0` 的坏产物；`SubprocessUploader` 剔除全部非 BMP 字符、缺失文件秒失败、增加按大小动态保底超时防 CD2 永久挂死；`Uploader` 失败队列去重并启动清理僵尸记录。
- **防删与优雅停止加固**：`maintenance.emergency_clean()` 改为 fail-closed 并修复 `failed_uploads.json` 去后缀/`（弹幕版）` 匹配；`Cleaner.is_dm_video_path()` 同时保护 `弹幕版/` 目录与逐文件检查，清单写入补 `fsync`；修复 `DMREngine.stop()` 消息顺序、`FFmpegDownloader.stop()` `'q'` 竞争、`RecordGuard.stop()` 取消后台体检、`ReplayTask` 启动竞态、`Config` 瞬态读取锁；修复 `LiveEvents` 7×24 内存累积、重启后重试认领与 `Reconciler` `stale_after` 重置问题。

---

## 升级说明

直接拉取最新代码或下载发行版源码包即可，**不需要修改现有配置**。
首次使用或更新桌面快捷方式可运行 `Setup.bat` / `Open_WebUI.bat`。
