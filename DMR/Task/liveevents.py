import logging

# 自定义日志级别 PROGRESS(25)：介于 INFO(20) 和 WARNING(30) 之间。
# 目的：控制台既不显示 GOP/engine 字典等噪音，又能看出关键进度。
PROGRESS = 25
if logging.getLevelName(PROGRESS) != 'PROGRESS':
    logging.addLevelName(PROGRESS, 'PROGRESS')
import copy
import json
import os
import threading
import time
from .baseevents import BaseEvents
from ..state import (
    SKIP_RULE_MARK,
    ArtifactKind,
    ArtifactState,
    is_recovered_file_usable,
    make_artifact_key,
    rebuild_video_info,
)
from ..utils import *
from ..paths import DM_MARK, TEMP, danmaku_dir_for

#: 「失败请求 → 槽位」映射的落盘文件。
#: ⚠️ 2026-11-17 修（复审 L-2 的第二半）：这份映射原来只在内存里，
#:    进程一重启就没了 —— 而 WebUI 的「重试失败任务」列表是从状态库/日志
#:    恢复的，重启之后用户照样能点重试，插件也照样用**旧的 request_id** 重投，
#:    于是 2026-11-16 做的兜底认领等于白写：重试成功、状态仍停在 failed、
#:    成品不上传、源文件永不清理。落盘后跨重启也能认回来。
_RETRY_JOURNAL = os.path.join(TEMP, 'retry_requests.json')

#: 重试映射的**进程级**互斥锁（2026-11-29）。
#: 每个主播一个 LiveEvents 实例（当前 45 个），各自在内存里缓存一份映射，
#: 却往同一个文件整份覆写 —— 谁后写谁赢，别的任务刚记下的条目直接消失。
#: 因此所有读-改-写都必须串行，并且以**磁盘内容**为基准合并。
_RETRY_JOURNAL_LOCK = threading.Lock()


class _RetryMap(dict):
    """重试映射的内存副本，额外记住「本实例删掉过哪些 key」。

    为什么需要：``_save_retriable`` 为了不覆盖别的任务写入的条目，要先把磁盘
    内容读回来合并；可合并会把本实例**刚删掉**的条目又复活（重试认领后
    永远删不干净）。删过的 key 记在这里，合并时统一剔除。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.removed = set()

    def pop(self, key, *default):
        value = super().pop(key, *default)
        self.removed.add(str(key))
        return value

    def __delitem__(self, key):
        super().__delitem__(key)
        self.removed.add(str(key))

#: 内存状态槽位（``state_dict`` 的 ``vtype``）到持久化产物种类的映射。
#: 槽位名沿用 ``VideoInfo.dtype`` 的历史命名，产物种类则是持久化层的枚举。
_VTYPE_TO_KIND = {
    'src_video': ArtifactKind.SOURCE,
    'src_video_pre': ArtifactKind.SOURCE_PRE,
    'dm_video': ArtifactKind.DANMAKU_VIDEO,
}

#: 持久化产物种类到内存状态槽位的反查（恢复时用）
_KIND_TO_VTYPE = {kind: vtype for vtype, kind in _VTYPE_TO_KIND.items()}

#: 内存状态到持久化状态的映射。``None``（槽位已预置但尚未产生产物）不写入 ——
#: 已登记的 ``RECORDED`` 不应被"尚未处理"覆盖。
_STATUS_TO_STATE = {
    'ready': ArtifactState.RECORDED,
    'rendering': ArtifactState.RENDERING,
    'uploading': ArtifactState.UPLOADING,
    'uploaded': ArtifactState.UPLOADED,
    'cleaned': ArtifactState.CLEANED,
    # ⚠️ 2026-10-18 补：之前漏了这个映射，导致命中跳过上传规则的文件
    #    只改内存状态、不写库。后果：
    #      1. 每次重启都对同一批文件重新跑 ffprobe 判断（白费 CPU）
    #      2. 状态库里显示的还是 rendered/recorded，看着像"卡住了"
    #    映射到 SKIPPED 后，SKIPPED 不在 RESUMABLE_STATES 里 → 重启不再重跑。
    'upload_skipped': ArtifactState.SKIPPED,
    # 2026-10-19：onTaskError 会把失败槽位置成 'failed'，
    # 之前没有这个映射 → 状态写不进库 → 重启后又变回 recorded。
    'failed': ArtifactState.FAILED,
}


class LiveEvents(BaseEvents):
    def __init__(self, name, config):
        super().__init__(name, config)
        self.state_dict = {}
        self.ended_dict = {}
        self.logger = logging.getLogger(__name__)
        # 状态持久化（P1）：由 DanmakuRepo 注入；缺省时全部同步操作自动跳过。
        # 现有 state_dict 仍是运行时真相，这里只做镜像写入。
        self.state_repo = config.get('state_repo') if isinstance(config, dict) else None
        #: 已创建过占位场次的 group_id（渲染/上传可能先于录制登记发生）
        self._sessions_ensured: set = set()
        #: 开播通知防抖时间戳：key -> 上次发送时间（time.time()）
        #: ⚠️ 2026-11-02 修：这两个属性之前**从未在 __init__ 里定义**。
        #:    后果是 ``_notify_live()`` 每次都在 ``self._notify_last.get(...)``
        #:    抛 AttributeError，又被函数末尾的裸 ``except: pass`` 吞掉 ——
        #:    开播通知从 2026-10-18 起一条都没发出去，日志里也没有任何痕迹。
        #:    新增属性时请一并在这里初始化，并且在 hasattr 之外做兜底。
        self._notify_last: dict = {}
        #: 是否已经见过这场直播的"开始"（供将来恢复下播通知时用）
        self._seen_end: bool = False
        #: 已判失败但仍然可能被"重试"救回来的请求：request_id -> (group_id, vtype, idx)
        #: 2026-11-16 新增（审查报告 L-2）。WebUI 点重试时，渲染/上传插件拿的是
        #: **原来的 task**（request_id 不变），而 onTaskError 早已把它从 wait 里
        #: 摘掉了 —— 重试成功后 onRenderEnd/onUploadEnd 在 wait 里找不到人，
        #: 状态永远停在 failed，也不会触发后续上传/清理（渲染重试成功但成品
        #: 永不上传，DB 永远 failed）。这里留一份映射供结果回调兜底认领。
        # ⚠️ 2026-11-29：这里必须是 None（延迟加载）。原来初始化成空 dict，
        #    于是 ``_retriable_map()`` 永远走不到 ``_load_retriable()`` ——
        #    落盘的映射从来没被读回来过，"跨重启仍能认领重试"等于没实现。
        self._retriable_requests: dict = None
        #: 映射落盘位置（测试可注入到临时目录，避免写生产 .temp）
        self._retry_journal = _RETRY_JOURNAL

    @property
    def event_dict(self):
        return {
            'ready': self.onReady,
            'exit': self.onExit,
            'downloader/livestart': self.defaultEvent, 
            'downloader/livesegment': self.onLiveSegment,
            'downloader/liveend': self.onLiveEnd,
            'downloader/livestop': self.onLiveEnd,
            'render/end': self.onRenderEnd,
            # ⚠️ 2026-10-19 修：这三个之前都指向 defaultEvent，而 onTaskError
            # 定义了却从未被任何键引用（全仓只出现 1 次）。
            # 后果：失败时 wait 里的 request_id 永远清不掉 →　
            # _check_for_clean 的“wait 非空不清理”防线永远挡着，
            # 且状态永远停在 rendering/uploading。
            'render/error': self.onTaskError,
            'render/unrecoverable': self.onRenderUnrecoverable,
            'uploader/end': self.onUploadEnd,
            'uploader/error': self.onTaskError,
            'cleaner/end': self.defaultEvent,
            'cleaner/error': self.onTaskError,
            'default': self.defaultEvent,
        }
    
    def _notify_live(self, kind):
        """发开播通知。在后台线程里做，不阻塞事件处理。

        kind: 'start' 开播 / 'end' 下播

        ⚠️ 2026-10-08 用户要求：**只通知开播，不通知下播。**
            理由："我更关注开播而不关注下播"。
            所以 'end' 直接返回，只保留状态标记（供 _seen_end 判断用）。

        防噪规则：
            60 秒防抖 —— 同一任务的开播事件 60 秒内只发一次
            （网络抖动可能导致重复的 livestart 事件）
        """
        try:
            now = time.time()

            if kind == 'end':
                # 下播不通知。但仍记录状态，便于将来想恢复时使用。
                self._seen_end = True
                return

            if kind == 'start':
                self._seen_end = True   # 开播过

            key = f'{kind}:{self.name}'
            # 兜底：即使某个子类没走 __init__（或被旧代码实例化），也不至于崩
            _last_map = getattr(self, '_notify_last', None)
            if _last_map is None:
                _last_map = self._notify_last = {}
            last = _last_map.get(key, 0)
            if now - last < 60:
                return
            _last_map[key] = now

            import threading as _th

            def _do():
                try:
                    from DMR.notify import send
                    ts = time.strftime('%Y-%m-%d %H:%M:%S')
                    # 只发开播通知（下播在函数开头就 return 了）
                    ok = send(f'🟢 开播：{self.name}',
                              [f'主播：{self.name}',
                               f'时间：{ts}',
                               '',
                               '开始录制...'])
                    if not ok:
                        # ⚠️ send() 失败时**不抛异常**（设计如此，通知不该拖垮录制），
                        #    但必须留日志，否则"没收到通知"永远查不到原因。
                        #    把 notify.last_error 一起打出来 —— 否则只知道"失败了"，
                        #    不知道是超时、额度用完还是服务端报错。
                        try:
                            from DMR.notify import last_error as _le
                        except Exception:
                            _le = '?'
                        self.logger.warning('%s: 开播通知发送失败 —— %s',
                                            self.name, _le)
                except Exception as _e:
                    self.logger.warning('%s: 开播通知异常: %r', self.name, _e)

            _th.Thread(target=_do, daemon=True).start()
        except Exception as _e:
            # ⚠️ 2026-11-02：这里原来是裸 `except: pass`。
            #    正因为如此，_notify_last 未初始化导致的 AttributeError 被
            #    静默吞掉两周，通知一次都没发出、日志里却毫无痕迹。
            #    通知失败不该影响录制，但**必须留痕**，否则无从排查。
            self.logger.warning('%s: 开播通知触发失败: %r', self.name, _e)

    def defaultEvent(self, message:PipeMessage):
        self.logger.log(PROGRESS, f'{self.name}: {message.msg}')
        # 开播通知：只在"直播开始"时发（下播不通知）
        if '直播开始' in str(message.msg):
            self._notify_live('start')

    # ------------------------------------------------------------------ 状态持久化
    #
    # 原则：``state_dict`` 仍是运行时真相，这里只把**关键状态变化**镜像到状态库，
    # 使进程重启后能知道"哪些分段还没渲染/上传/清理"。所有同步失败都只记日志，
    # 绝不影响录制与上传本身。

    def _ensure_session(self, group_id: str) -> bool:
        """确保状态库中有该场次的记录；成功返回 True。

        渲染/上传可能先于录制登记发生（例如手工触发、或库里没有该场次），
        因此这里按需补一条最小场次记录。
        """
        if self.state_repo is None or not group_id:
            return False
        if group_id in self._sessions_ensured:
            return True
        try:
            self.state_repo.create_session(
                group_id, self.name,
                # 录制侧已登记时会保留其写入的元信息（create_session 幂等）
                title=None,
            )
            self._sessions_ensured.add(group_id)
            return True
        except Exception as e:
            self.logger.warning(f'确保场次 {group_id} 存在失败：{e}')
            return False

    def _sync_artifact(self, group_id: str, vtype: str, segment_idx: int,
                       *, path=None, state=None, origin=None,
                       last_error=None) -> None:
        """把某个槽位的状态镜像到状态库。

        - ``state=None`` 时按当前内存状态推导；仍推导不出（``None``）则**不写入**，
          避免把已登记的 ``RECORDED`` 覆盖成"尚未处理"。
        - 产物不存在时按需补建（kind 由 ``vtype`` 映射），保证后续状态能挂上去。
        - ``last_error`` 传字符串时写进载荷：清理闸门靠它区分"按规则跳过上传"
          与"文件太小被跳过"（2026-11-16 复审 N-6），不能只写状态不写原因。
        """
        kind = _VTYPE_TO_KIND.get(vtype)
        if kind is None or self.state_repo is None:
            return
        try:
            if state is None:
                if not isinstance(segment_idx, int) or segment_idx < 0:
                    return
                info = self._lookup_state(group_id, segment_idx, vtype)
                if not info:
                    return
                raw_status = info.get('status')
                state = _STATUS_TO_STATE.get(raw_status)
                path = path if path is not None else info.get('file')
                if path is None and info.get('file') is not None:
                    path = getattr(info.get('file'), 'path', None)
            if state is None:
                return
            if not self._ensure_session(group_id):
                return

            key = make_artifact_key(group_id, kind, segment_idx)
            file_obj = None
            if path is not None and not isinstance(path, str):
                file_obj = path
                path = getattr(path, 'path', None)

            if self.state_repo.get_artifact(key) is None:
                self.state_repo.upsert_artifact(
                    key, group_id, segment_idx, kind, state,
                    path=path, origin=origin, last_error=last_error,
                )
            else:
                # 产物已存在（例如下载器已登记 SOURCE）→ 只更新状态与路径。
                # 路径必须一并更新：渲染/转码完成后成品路径会变，
                # 只写状态会留下一个指向旧文件的记录。
                if last_error is None:
                    self.state_repo.set_artifact_state(key, state)
                else:
                    self.state_repo.set_artifact_state(key, state,
                                                       last_error=last_error)
                if path is not None:
                    self.state_repo.set_artifact_path(key, path=path)
            if file_obj is not None:
                self.state_repo.set_artifact_path(
                    key, danmaku_path=getattr(file_obj, 'dm_file_id', None),
                )
        except Exception as e:
            self.logger.warning(f'同步产物状态失败（{group_id}/{vtype}）：{e}')

    def _lookup_state(self, group_id: str, segment_idx: int, vtype: str):
        """按"第几个分段 + 槽位"取内存状态。

        ``segment_idx`` 从 1 开始（与 ``VideoInfo.segment_id`` 一致），而
        ``state_dict[group]`` 是追加式列表，因此下标为 ``segment_idx - 1``。
        """
        states = self.state_dict.get(group_id)
        if not states:
            return None
        index = segment_idx - 1
        if 0 <= index < len(states):
            return states[index].get(vtype)
        return None

    def _sync_upload_group(self, group_key: str, upload_args: dict) -> None:
        """把上传组的最小信息落到状态库。

        ``remote_id``（bvid）由上传器在上传成功后回写，这里只保证组记录存在并刷新
        活跃时间 —— 上传组的过期判定基于空闲时间，而不是创建时间。
        """
        if self.state_repo is None or not group_key:
            return
        try:
            self.state_repo.get_or_create_upload_group(
                group_key, taskname=self.name,
                target=upload_args.get('target', 'bilibili'),
                account=upload_args.get('account'),
                engine=upload_args.get('engine'),
            )
            self.state_repo.touch_upload_group(group_key)
        except Exception as e:
            self.logger.warning(f'同步上传组失败（{group_key}）：{e}')

    # ------------------------------------------------------------------ 恢复重驱动

    def _dispatch_pending_renders(self, group_id) -> list:
        """给该分组里「已录完但还没有弹幕版」的分段补派渲染任务。

        P1-2（2026-10-19）：``resume_recovered`` 原来只调 ``_check_for_upload``，
        而 ``src_video`` 没有上传规则 → 「录完待渲染」的分段恢复后
        什么都不做（实测日志：「已重新派发 0 个任务」）。

        这里复用与 ``onLiveSegment`` 完全相同的命名与路径规则，
        避免两条路径行为漂移。
        """
        msgs = []
        if not self.config['common_event_args'].get('auto_render'):
            return msgs
        render_args = self.config['render_args']['dmrender']
        for idx, vs in enumerate(list(self.state_dict.get(group_id) or [])):
            sv = vs.get('src_video') or {}
            dv = vs.get('dm_video') or {}
            video = sv.get('file')
            if video is None or not getattr(video, 'path', None):
                continue
            # 已经在流程中或已完成的槽位不重复派
            # ⚠️ 2026-11-29：补上 'skipped'。DB 里的 SKIPPED（按规则跳过/被判不可用）
            #    恢复到内存里就是 'skipped'，不拦的话会绕过 _settle_existing_product
            #    的既有状态判断，把跳过品重新派发渲染。
            if dv.get('status') in ('rendering', 'ready', 'uploading',
                                    'uploaded', 'upload_skipped', 'failed',
                                    'skipped'):
                continue
            if dv.get('wait'):
                continue
            _vp = getattr(video, 'path', '') or ''
            if not os.path.exists(_vp):
                continue
            # ⚠️ 2026-10-19（第一版就踩到的坑）：两个必要前提
            #   1. 「正在录制」的文件不能渲染（还在写，render 会拿到残缺内容）
            #   2. 必须有存在的弹幕文件，否则 render 会直接报
            #      「不存在弹幕文件 None，跳过渲染」
            if os.path.basename(_vp).startswith('['):
                continue
            _dm = getattr(video, 'dm_file_id', None)
            if not _dm or not os.path.exists(_dm):
                continue
            try:
                if render_args.get('output_name'):
                    filename = replace_keywords(
                        render_args['output_name'], video,
                        replace_invalid=True) + f".{render_args.get('format', 'mp4')}"
                else:
                    filename = os.path.splitext(os.path.basename(video.path))[0] + \
                        f"（弹幕版）.{render_args.get('format', 'mp4')}"
                if render_args.get('output_dir'):
                    output_dir = render_args.get('output_dir')
                else:
                    # 新布局：直播回放/原视频/<主播>/ -> 直播回放/弹幕版/<主播>/
                    output_dir = danmaku_dir_for(video.path)
                output = os.path.join(output_dir, filename)
            except Exception as e:
                self.logger.warning(f'计算弹幕版输出路径失败，跳过 {video.path}: {e}')
                continue
            if os.path.exists(output):
                # 2026-11-16 修（本轮重启实测发现）：原来这里直接 continue，
                # 于是「成品已在磁盘、但状态库没有 dm_video 记录」的分段会卡在缝里 ——
                # 每次重启都被判成"待恢复"，却既不补记状态也不补上传。
                # 实测 6 段共 6.6GB（uu萌 11-15 ×3、忧郁敏 11-16 ×3）就这样滞留：
                # 云端其实早就传上去了，库里却停在 src_video=recorded、dm_video 无记录，
                # 日志永远打印「发现 N 个待恢复产物 → 已重新派发 1 个任务」。
                #
                # 现在按「磁盘上确实有成品」这个事实把状态收敛掉：
                #   · 待删清单里已有这一场（cleaner 只在上传确认后才排队）
                #     → 直接标 UPLOADED，不重传；
                #   · 否则标 READY，交给同一轮的 _check_for_upload 补传
                #     （rclone copyto 按 size+mtime 跳过相同文件，代价可控）。
                self._settle_existing_product(group_id, 'dm_video', idx, output,
                                              source_video=video)
                continue
            render_msg = PipeMessage(
                source=self.name,
                target='render',
                event='newtask',
                request_id=uuid(),
                data={
                    'taskname': self.name,
                    'mode': 'dmrender',
                    'video': video,
                    'output': output,
                    'args': render_args,
                }
            )
            dv['status'] = 'rendering'
            dv['wait'] = list(dv.get('wait') or []) + [render_msg.request_id]
            dv['file'] = output
            self._sync_artifact(
                group_id, 'dm_video', self._seg_no(group_id, 'dm_video', idx),
                path=output, state=ArtifactState.RENDERING,
                origin=getattr(video, 'dm_file_id', None))
            msgs.append(render_msg)
            self.logger.info(f'补派渲染：{os.path.basename(video.path)}')
        return msgs

    # ── 「成品已在磁盘、但库里没有记录」的收敛 ────────────────────────────
    #
    # 2026-11-16 实测背景：DMR 从 11-09 连续运行到 11-16，期间状态库实际上
    # 一条 session 都没写进去（库里 sessions 停在 11-03，11-04~11-15 全空白），
    # 于是这 7 天渲染出来、并且**已经成功上传到网盘**的成品，在库里完全没有
    # dm_video 记录，src_video 也停在 recorded。
    #
    # 后果不是数据丢失（云端都在），而是状态永不收敛：每次重启都会把这些分段
    # 当成「待恢复」重新走一遍，打印「发现 N 个待恢复产物」，然后因为成品已存在
    # 而一个都不派发 —— 日志看起来"只派发 1 个"，实际上另外 6 个本来就是做完的。
    # 更麻烦的是没有记录的成品不会被清理流程判定，本地空间只增不减。

    def _confirmed_upload_stems(self) -> set:
        """已经「确认上传过」的源文件 stem 集合。

        ``logs/pending_clean.json`` 是 cleaner 的延迟清理队列，**只有上传确认之后**
        才会把源文件排进去。因此它是"这一场确实传到云端了"的持久化证据，
        重启后用它区分"成品已做完"和"成品刚做好还没传"，避免重复上传 GB 级文件。
        """
        now = time.monotonic()
        cache = getattr(self, '_confirmed_stems_cache', None)
        if cache is not None and isinstance(cache, tuple) and now - cache[0] < 60.0:
            return cache[1]
        stems = set()
        try:
            root = os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__))))
            p = (getattr(self, '_pending_clean_path', None)
                 or os.path.join(root, 'logs', 'pending_clean.json'))
            if os.path.exists(p):
                with open(p, 'r', encoding='utf-8') as f:
                    entries = json.load(f)
                for entry in (entries if isinstance(entries, list) else []):
                    if not isinstance(entry, dict):
                        continue
                    for pair in (entry.get('pairs') or []):
                        items = pair if isinstance(pair, (list, tuple)) else [pair]
                        for item in items:
                            if not item:
                                continue
                            stems.add(os.path.splitext(
                                os.path.basename(str(item)))[0])
        except Exception as e:
            # 读不出来只是少了一个优化，不能影响恢复流程
            self.logger.debug(f'读待删清单失败（不影响恢复）：{type(e).__name__}: {e}')
        self._confirmed_stems_cache = (now, stems)
        return stems

    def _product_video_info(self, output: str, source_video=None):
        """把"成品路径"包成 ``VideoInfo``（槽位里的 ``file`` 必须是它，不能是 str）。

        ⚠️ 2026-11-16 第二轮复审 N-1：settle 原来直接写 ``slot['file'] = output``
        （str）。同轮的 ``_check_for_upload`` 会拿它去 ``_passes_length_gate``，
        那里访问 ``video.path`` / ``video.size`` —— str 上都没有 →
        ``AttributeError: 'str' object has no attribute 'path'``。
        异常一路冒到 ``DMR/__init__.py`` 的恢复循环被 "warning+continue" 吞掉，
        **该任务整轮恢复中止**（其它分段的补派、补传全丢），而且只发生在
        "成品做完但还没传"这条本来要修好的路径上。
        单测当时全用 ``auto_upload=False``，恰好绕开了这条分支。

        字段口径与 ``dmrender.render_one`` 的成功分支保持一致。
        """
        from ..utils import VideoInfo

        info = None
        try:
            info = copy.deepcopy(source_video) if source_video is not None else None
        except Exception as e:                                   # noqa: BLE001
            self.logger.debug(f'复制源视频信息失败，改用最小 VideoInfo：{e}')
        if not isinstance(info, VideoInfo):
            info = VideoInfo(path=output)
        info.path = output
        info.dtype = 'dm_video'
        info.file_id = uuid()
        info.dm_file_id = None
        info.src_video_id = getattr(source_video, 'file_id', None)
        info.upload_group_id = None      # 由上传流程按 group_key 重新挂
        try:
            info.size = os.path.getsize(output)
        except OSError:
            info.size = None
        # 时长留空：闸门会按"未知"走真实探测，别拿源视频的时长冒充
        info.duration = 0
        return info

    def _settle_existing_product(self, group_id, vtype, idx, output,
                                 source_video=None) -> None:
        """成品已在磁盘上：把状态收敛成终态，别让它在每次重启时反复"待恢复"。"""
        seg_no = self._seg_no(group_id, vtype, idx)
        stem = os.path.splitext(os.path.basename(output))[0]
        # 成品名是「源名 + （弹幕版）」；待删清单记的是源文件名，去掉标记再比
        src_stem = stem.replace(DM_MARK, '')
        uploaded = src_stem in self._confirmed_upload_stems()
        group = self.state_dict.get(group_id) or []
        slot = group[idx].get(vtype) if idx < len(group) else None
        # ⚠️ 2026-11-16 第二轮复审 N-7：待删清单里**既有"上传确认后排队"，
        #    也有"命中跳过上传规则、源照删、成品留本地"**两种来源。
        #    只凭 stem 命中就判 uploaded，会把从未上传过的跳过品标成已上传 ——
        #    状态库与界面永久显示假"已上传"，以后关掉跳过规则也不会补传。
        #    以库里的既有状态为准：它是 SKIPPED 就保持 SKIPPED。
        existing_state = None
        try:
            if self.state_repo is not None:
                _rec = self.state_repo.get_artifact(
                    make_artifact_key(group_id, _VTYPE_TO_KIND[vtype], seg_no))
                existing_state = str(_rec.state) if _rec is not None else None
        except Exception as e:                                   # noqa: BLE001
            self.logger.debug(f'读取产物 {seg_no} 既有状态失败：{e}')
        was_skipped = existing_state == str(ArtifactState.SKIPPED)
        # ⚠️ 2026-11-29：库里已经是 UPLOADED 的成品，不能再按"待删清单里有没有"
        #    反推。待删清单是 24h 延迟队列，清理完就没了；文件被移到别处/手工清过
        #    都会让它查不到。原来只认 SKIPPED、其余一律重判，于是：
        #      dm_video 已 UPLOADED、src 仍 RECORDED（源已被删）→ 被写回 RENDERED
        #      → 下轮 resume 重新渲染 + 重新上传 GB 级文件。
        #    库里的 UPLOADED 是"确实传过"的持久证据，优先级高于待删清单。
        was_uploaded = existing_state == str(ArtifactState.UPLOADED)
        # FAILED 是终态，且弹幕版按用户要求**永不删除**（坏文件会留在原地）。
        # 这里若按"磁盘上有文件"把它改回 RENDERED，就会出现每次重启
        # FAILED →（派发）→ RENDERED →（恢复时又太小）→ FAILED 的来回翻，
        # 而且永远走不到重新渲染。保持 FAILED，等人工处理。
        was_failed = existing_state == str(ArtifactState.FAILED)
        if was_skipped or was_failed:
            uploaded = False
        if was_uploaded:
            uploaded = True
        file_info = self._product_video_info(output, source_video) \
            if vtype == 'dm_video' else output
        if slot is not None:
            if was_skipped:
                slot['status'] = 'upload_skipped'
            elif was_failed:
                slot['status'] = 'failed'
            else:
                slot['status'] = 'uploaded' if uploaded else 'ready'
            slot['file'] = file_info
        if was_skipped:
            self._sync_artifact(group_id, vtype, seg_no, path=output,
                                state=ArtifactState.SKIPPED)
            self.logger.info(
                f'状态已对齐：{os.path.basename(output)} 早前按跳过上传规则处理'
                f'（从未上传），保持 skipped。')
            return
        if was_failed:
            self.logger.info(
                f'状态已对齐：{os.path.basename(output)} 早前判定失败，'
                f'保持 failed（不自动重试，文件保留）。')
            return
        self._sync_artifact(
            group_id, vtype, seg_no, path=output,
            state=(ArtifactState.UPLOADED if uploaded else ArtifactState.RENDERED))
        if uploaded:
            # 源视频自己也收敛到 UPLOADED：它的"处理完成"就是弹幕版进了稿件。
            # 不收敛的话 src_video 会一直是 RECORDED，每次重启仍被 resume 选中，
            # 日志永远重复「发现 N 个待恢复产物」——等于没修。
            # 顺带让维护脚本的 emergency_clean（要求 uploaded 才可删）能接手，
            # 本地空间才有机会释放。
            src_slot = group[idx].get('src_video') if idx < len(group) else None
            if src_slot is not None and src_slot.get('status') in (None, 'ready',
                                                                  'recorded'):
                src_slot['status'] = 'uploaded'
                self._sync_artifact(
                    group_id, 'src_video',
                    self._seg_no(group_id, 'src_video', idx),
                    state=ArtifactState.UPLOADED)
            self.logger.info(
                f'状态已对齐：{os.path.basename(output)} 早前已上传'
                f'（待删清单可证），补记为 uploaded。')
        else:
            self.logger.info(
                f'成品已存在但无上传记录，补记为 rendered 并交回上传流程：'
                f'{os.path.basename(output)}')

    def resume_recovered(self, artifacts) -> list:
        """把对账收集出的"已录制/已渲染但未完成处理"的产物**重新送回处理链**。

        为什么需要它：``reconcile()`` 只把状态修正到"与磁盘一致"，不会重新驱动。
        若只对账不重跑，重启后那些已录完的分段就会永远停在库里 —— 服务器上观察到的
        "正在录制文件未改名也未上传"正是这个缺口。

        做法是把它们按**原场次**（``session_id``）还原成 ``state_dict`` 的分段状态，
        状态设为 ``ready``，然后交给既有的 ``_check_for_upload`` 走同一条渲染/上传/
        清理路径 —— 不另写一套流程，避免两条路径行为漂移。

        :param artifacts: :class:`~DMR.state.ResumableAction` 序列（已按任务过滤）。
        :returns: 需要发给渲染/上传插件或清扫器的事件消息列表。
        """
        if self.state_repo is None or not artifacts:
            return []

        sessions = self._sessions_by_id()
        messages = []
        touched_groups = []

        for item in artifacts:
            session = sessions.get(item.session_id)
            artifact = self.state_repo.get_artifact(item.artifact_id)
            if artifact is None:
                self.logger.warning(f'待恢复产物 {item.artifact_id} 已不存在，跳过。')
                continue
            try:
                # 传 item.path 作为兜底：载荷若损坏，artifact.path 也会一起丢失，
                # 而对账报告里的路径仍然可信。
                video = rebuild_video_info(artifact, session, path=item.path)
            except Exception as e:
                self.logger.warning(f'重建产物 {item.artifact_id} 失败，跳过：{e}')
                continue
            if video is None:
                self.logger.warning(
                    f'产物 {item.artifact_id} 缺少可用路径，无法恢复处理。')
                continue
            # 判定"这个文件值不值得继续处理"**不依赖 ffprobe**：
            #   1. 文件名以 [正在录制] 开头 → 引擎确实开始录了（正是被杀时留下
            #      的那种文件）；已改名的文件同样正常。
            #   2. 大小达到阈值（默认 30MB）→ 录到了实质内容。
            # 探测时长既贵又会把"环境里没装 ffprobe"误判成"文件坏了"，
            # 因此这里用确定的信号判断。
            if not is_recovered_file_usable(
                    getattr(video, 'path', None),
                    getattr(video, 'size', None) or artifact.size,
                    min_size_mb=self._min_valid_size_mb()):
                self._handle_unusable(artifact, item)
                continue

            index = item.segment_idx - 1
            if index < 0:
                self.logger.warning(f'产物 {item.artifact_id} 的分段序号非法，跳过。')
                continue
            # 录制中途被杀时，文件还叫 ``[正在录制]...Part000...``（引擎只在"下一个
            # 分段开始时"才把上一段改名）。恢复时补上这次改名，让它与正常流程一致。
            video = self._promote_intermediate_name(video, item)
            group = self.state_dict.setdefault(item.session_id, [])
            while len(group) <= index:
                group.append(self._blank_segment_state())
            vtype = _KIND_TO_VTYPE.get(artifact.kind, 'src_video')
            # 2026-11-16 修（审查报告 L-3）：渲染被中途杀掉时，磁盘上留的是
            # 半截 mp4（没有 moov，时长读不出来）。原来这里无条件标 ready，
            # 于是走进一条死路：
            #   _dispatch_pending_renders 见 ready → 不重渲
            #   _passes_length_gate 见 mp4 时长不可读 → 拒传
            #   上传不成功 → 源文件永不清理 → 每次重启重复同一死路。
            # 现在先校验成品完整性：不完整就删掉并留空槽位，交回"待渲染"路径。
            if vtype == 'dm_video' and not self._dm_product_ok(video):
                self._discard_broken_render(artifact, video)
                continue
            group[index][vtype].update({'status': 'ready', 'file': video})
            if item.session_id not in touched_groups:
                touched_groups.append(item.session_id)

        for group_id in touched_groups:
            self.logger.info(f'恢复 {len(self.state_dict[group_id])} 个分段待处理（{group_id}）。')
            # 录制侧已结束的场次按"已结束"处理：这样非实时上传（整组一次性上传）
            # 也会被触发，与 onLiveEnd 的行为保持一致。
            if self._session_has_ended(group_id):
                self.ended_dict[group_id] = time.time()
            # P1-2：先补渲染（录完待渲染的分段），再走上传/清理。
            # 顺序很重要：渲染完成后 onRenderEnd 会自己去触发上传。
            messages += self._dispatch_pending_renders(group_id)
            if self.config['common_event_args'].get('auto_upload'):
                messages += self._check_for_upload(group_id)

        if messages:
            self.logger.info(f'已重新派发 {len(messages)} 个处理任务（渲染/上传）。')
        return messages

    def _promote_intermediate_name(self, video, item) -> object:
        """把 ``[正在录制]`` 中间名改成最终文件名（与录制完成时同样的命名规则）。

        为什么需要：分段式下载引擎（ffmpeg / streamlink / streamgears）先写
        ``[正在录制]<task>-<时间>-Part%03d-<uuid>.<ext>``，**只在下一个分段开始时**
        才由 ``segment_callback`` 改用 ``download_args.output_name`` 模板改名。
        进程若在那之前退出，文件就永远停在中间名上。

        失败一律不改路径：**能上传比名字漂亮重要**，不能因为改名失败就丢掉产物。
        """
        path = getattr(video, 'path', None)
        if not path or not os.path.exists(path):
            return video
        if os.path.basename(path).find('[正在录制]') < 0:
            return video   # 名字已是最终的（文件下载类引擎本来就这样）

        try:
            renamed = self._compute_output_path(video)
        except Exception as e:
            self.logger.warning(f'计算产物 {item.artifact_id} 的最终文件名失败：{e}')
            return video
        if not renamed or renamed == path:
            return video

        new_path = rename_safe(path, renamed)
        if not new_path:
            self.logger.warning(
                f'产物 {item.artifact_id} 改名失败（目标 {renamed} 可能已存在），'
                f'继续使用原名：{path}')
            return video

        self.logger.info(f'产物 {item.artifact_id} 已改名为 {new_path}。')
        video.path = new_path
        # 同步回状态库：否则下次重启又会按旧路径找不到文件
        try:
            self.state_repo.set_artifact_path(item.artifact_id, path=new_path,
                                              part_path=None)
        except Exception as e:
            self.logger.warning(f'回写产物 {item.artifact_id} 的新路径失败：{e}')
        return video

    def _min_valid_size_mb(self) -> float:
        """判定"录到一半的文件是否可信"的大小阈值（``recovery.min_valid_size_mb``）。

        与启动对账校验中断产物用的是**同一个**配置项：两者都在回答
        "这个文件是否已录到实质内容"。
        """
        try:
            from ..state import RecoveryConfig

            return float(RecoveryConfig.from_mapping(
                self.config.get('recovery')).min_valid_size_mb)
        except Exception as e:
            self.logger.warning(f'读取 recovery.min_valid_size_mb 失败：{e}')
            return 30.0

    def _dm_product_ok(self, video) -> bool:
        """恢复出的**弹幕版成品**是否可信（是不是渲染被打断留下的半截文件）。

        2026-11-16 新增（审查报告 L-3）。判据刻意选"时长能不能读出来"：

        * 正常收尾的 mp4 一定写了 moov，``FFprobe`` 必然读得出时长；
        * 读不出时长只可能是"进程被中途杀掉、索引没落盘"（moov atom not found）。

        只对 mp4/mov/m4v 做这个判断（本程序渲染固定输出 mp4）；其它容器一律信任。

        ⚠️⚠️ 2026-11-16 第二轮复审 N-2 修：原来这里用 ``get_media_duration()``
        并判 ``> 0``。而它把所有异常都吞成 **-1**（ffprobe 不存在、300 秒超时、
        权限错误……），于是"探测本身失效"被当成"文件是坏的" → 调用方
        ``_discard_broken_render`` **os.remove 掉好成品**。docstring 当时写的
        "不在探测本身出错时判坏"与实现正好相反。
        现在改用三态 ``probe_status()``：只有 ffprobe **正常跑起来并明确拒绝**
        这个文件时才判坏，探测不可用时一律放行（fail-open）。
        """
        path = getattr(video, 'path', None)
        if not path or not os.path.exists(path):
            return True   # 路径问题交给上层"文件不存在"那条路径，不在这里判坏
        if os.path.splitext(path)[1].lower() not in ('.mp4', '.mov', '.m4v'):
            return True
        status, detail = FFprobe.probe_status(path)
        if status == FFprobe.PROBE_UNAVAILABLE:
            self.logger.warning(
                f'探测 {path} 的可用性时探测工具本身不可用（{detail}），'
                f'按可信处理，不删文件。')
            return True
        if status == FFprobe.PROBE_OK:
            return True
        # PROBE_UNREADABLE：ffprobe 跑起来了，明确读不了这个文件
        self.logger.warning(f'成品 {path} 无法解析（{detail}），判定为残缺。')
        return False

    def _discard_broken_render(self, artifact, video) -> None:
        """删除不完整的弹幕版成品，并把这条产物记录摘掉（等重新渲染）。

        ⚠️ 2026-11-16 第二轮复审 L-3：原来这里把产物写成 ``FAILED``。
        而 ``FAILED`` 是**终态**、不在 ``RESUMABLE_STATES`` 里 —— 于是
        "文件已删除 + 状态是终态" = 这段弹幕版**永远不会再渲染**；
        如果源视频此时已经被清理规则删掉（或已 uploaded/cleaned），
        这段录像就彻底没了，日志还谎称"已重新派发渲染"。
        改成删掉这一行产物记录，语义就是"这个弹幕版还不存在"，
        src_video 仍处于可恢复状态 → 下一轮对账自然会重新派发渲染。
        """
        path = getattr(video, 'path', None)
        self.logger.warning(
            f'恢复出的弹幕版成品不完整（渲染被中断，读不出时长）：{path}；'
            f'已删除，产物记录一并摘掉以便重新渲染。')
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except Exception as e:
            self.logger.warning(f'删除不完整成品失败 {path}: {e}')
        try:
            if self.state_repo is not None:
                self.state_repo.delete_artifact(artifact.artifact_id)
        except Exception as e:
            # 删不掉记录时退回 FAILED（至少不会停在 running 态反复重试）
            self.logger.warning(f'移除产物 {artifact.artifact_id} 记录失败：{e}')
            try:
                self.state_repo.set_artifact_state(
                    artifact.artifact_id, ArtifactState.FAILED,
                    last_error='渲染被中断，成品不完整，需重新渲染')
            except Exception:
                pass

    def _retriable_map(self) -> dict:
        """「失败请求 → 槽位」映射（延迟初始化，**首次从磁盘恢复**）。

        不直接在 ``__init__`` 里硬用：单元测试与极少数代码路径会用
        ``__new__`` 造对象（不跑 ``__init__``），这里兜一层避免 AttributeError。
        同理 ``_retry_journal`` 也走 getattr 兜底。

        返回值改动后**必须**调 ``_save_retriable()``（内部不做自动持久化，
        因为调用点多是"取出来 pop 一条"，逐次写盘更清楚）。
        """
        m = getattr(self, '_retriable_requests', None)
        if m is None:
            m = self._retriable_requests = _RetryMap(self._load_retriable())
        return m

    def _load_retriable(self) -> dict:
        """从磁盘读回失败请求映射；文件缺失/损坏都按"空"处理。"""
        path = getattr(self, '_retry_journal', _RETRY_JOURNAL)
        try:
            with open(path, encoding='utf-8') as f:
                raw = json.load(f)
        except FileNotFoundError:
            return {}
        except Exception as e:                                   # noqa: BLE001
            self.logger.debug(f'读取重试映射 {path} 失败，按空处理：{e}')
            return {}
        out = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, (list, tuple)) and len(v) == 3:
                    out[str(k)] = (v[0], v[1], v[2])
        return out

    def _save_retriable(self) -> None:
        """把映射原子写回磁盘（tmp + replace，避免断电留半截 JSON）。

        2026-11-29：写之前**先把磁盘上的内容读回来合并**。45 个任务各持一份
        内存映射、共用同一个文件，原来谁后写谁把别人的条目整份覆盖掉
        （实测重试成功却认领不到，正是这类丢条目的后果）。合并时以内存为准，
        再按插入顺序保留最近 500 条。
        """
        path = getattr(self, '_retry_journal', _RETRY_JOURNAL)
        try:
            with _RETRY_JOURNAL_LOCK:
                merged = self._load_retriable()          # 磁盘（其它任务写入的）
                merged.update(self._retriable_map())     # 本实例最新
                # 本实例删掉过的条目不能再从磁盘合并回来（重试认领后必须消失）
                _mem = self._retriable_map()
                for _k in getattr(_mem, 'removed', ()):  # noqa: SLF001
                    merged.pop(str(_k), None)
                if len(merged) > 500:
                    for _k in list(merged)[:len(merged) - 500]:
                        merged.pop(_k, None)
                data = {str(k): list(v) for k, v in merged.items()}
                d = os.path.dirname(path)
                if d:
                    os.makedirs(d, exist_ok=True)
                tmp = f'{path}.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, path)
                # 已经落盘，删过的 key 不用再记（下次合并不会复活它们）
                if hasattr(_mem, 'removed'):
                    _mem.removed.clear()
        except Exception as e:                                   # noqa: BLE001
            # 落盘失败不影响内存兜底（同一次运行内重试仍能认领）
            self.logger.debug(f'写重试映射 {path} 失败：{e}')

    def _pop_retriable(self, request_id):
        """从**磁盘**上摘掉一条映射并返回它（认领用）。

        不能只 ``_retriable_map().pop() + _save_retriable()``：``_save_retriable``
        会把磁盘内容合并回来，刚摘掉的那条又被自己写回去了（永远认领不完）。
        """
        if request_id is None:
            return None
        path = getattr(self, '_retry_journal', _RETRY_JOURNAL)
        self._retriable_map().pop(request_id, None)   # 先同步内存
        with _RETRY_JOURNAL_LOCK:
            data = self._load_retriable()
            adopted = data.pop(request_id, None)
            if adopted is None:
                return None
            try:
                d = os.path.dirname(path)
                if d:
                    os.makedirs(d, exist_ok=True)
                tmp = f'{path}.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump({str(k): list(v) for k, v in data.items()},
                              f, ensure_ascii=False)
                os.replace(tmp, path)
            except Exception as e:                               # noqa: BLE001
                self.logger.debug(f'写重试映射 {path} 失败：{e}')
        return adopted

    def _adopt_retry(self, request_id, video) -> bool:
        """重试成功后的兜底认领：把失败时记下的槽位从 failed 改回 ready。

        返回是否认领成功。映射里的 ``_gid`` 是失败当时的 group_id，
        **不依赖** 渲染结果里的 ``video.group_id`` —— 分组已被回收时也能修。
        """
        adopted = self._pop_retriable(request_id)
        if not adopted:
            return False
        try:
            _gid, _vtype, _idx = adopted
            _idx = int(_idx)
            _states = self.state_dict.get(_gid) or []
            if 0 <= _idx < len(_states) and _vtype in _states[_idx]:
                slot = _states[_idx][_vtype]
                slot['wait'] = []
                slot['status'] = 'ready'
                slot['file'] = video
                self.logger.info(
                    f'{self.name}: 重试成功，{_vtype} 状态由 failed 修正为 ready'
                    f'（{getattr(video, "path", "?")}）')
                self._sync_artifact(_gid, _vtype, self._seg_no(_gid, _vtype, _idx),
                                    path=video, state=ArtifactState.RENDERED)
                return True
            # 场次已不在内存 state_dict（重启或已回收）：仍必须把 RENDERED 写回状态库，
            # 避免重启后永远停留在 failed。
            self.logger.info(
                f'{self.name}: 重试成功（场次 {_gid} 不在内存），直接回写状态库 RENDERED'
                f'（{getattr(video, "path", "?")}）')
            self._sync_artifact(_gid, _vtype, _idx + 1,
                                path=video, state=ArtifactState.RENDERED)
            return True
        except Exception as e:                                   # noqa: BLE001
            self.logger.debug(f'认领重试结果失败：{e}')
        return False

    def _handle_unusable(self, artifact, item) -> None:
        """处置"大小不足以继续处理"的产物（文件太小，或文件已不存在）。

        策略来自 ``recovery.on_unusable_file``：

        - ``skip``（默认）：标记 ``skipped`` 并停止重试，**不删除文件**
        - ``discard``       ：同上并**删除文件**
        - ``ask``           ：保持原状态，每次重启都会再试一遍

        标记为 ``skipped`` 的意义在于它属于**终态** —— 不会被
        ``collect_resumable`` 再次选中，因此不会每次重启都白试一遍、也不会把日志
        刷满重复告警。
        """
        from ..state import RecoveryConfig, UnusableFileAction

        try:
            action = RecoveryConfig.from_mapping(
                self.config.get('recovery')).on_unusable_file
        except Exception as e:
            self.logger.warning(f'读取 recovery.on_unusable_file 失败：{e}')
            action = UnusableFileAction.SKIP

        path = getattr(artifact, "path", None)
        size = getattr(artifact, "size", None)
        threshold = self._min_valid_size_mb()
        if size is None:
            reason = f'文件大小未知，无法确认达到 {threshold:.0f}MB 阈值'
        elif not os.path.exists(path or ""):
            reason = '文件已不存在'
        else:
            reason = (f'文件仅 {size / 1024 / 1024:.1f}MB，'
                      f'低于 {threshold:.0f}MB 阈值')

        # 内存状态标记为 failed：防止本次运行内被再次派发。
        # 2026-11-29：原来写的是 'skipped'，而库里落的是 FAILED —— 两处不一致，
        #   `_dispatch_pending_renders` 的跳过名单里又没有 'skipped'，于是同一轮里
        #   这个槽位仍会被派发，走到 ``_settle_existing_product`` 把 FAILED 改回
        #   RENDERED，下次重启再翻回来。名字与库保持一致。
        index = item.segment_idx - 1
        group = self.state_dict.get(item.session_id) or []
        if 0 <= index < len(group):
            vtype = _KIND_TO_VTYPE.get(artifact.kind, 'src_video')
            group[index][vtype]['status'] = 'failed'

        if action is UnusableFileAction.ASK:
            self.logger.warning(
                f'产物 {item.artifact_id} 不满足恢复条件（{reason}），'
                f'按 recovery.on_unusable_file=ask 保持原状态，未做处理。')
            return

        if action is UnusableFileAction.DISCARD and path:
            # ⚠️ 2026-10-19 用户硬性要求：弹幕版永不清理。
            #    即使这段产物被判"不可用"（残缺/读不出时长），也只标记状态，
            #    文件留下给人处理 —— 用户宁可留个坏文件，也不要它消失。
            from DMR.Cleaner import is_dm_video_path
            if is_dm_video_path(path):
                self.logger.error(
                    f'产物 {item.artifact_id} 判定不可用，但它是弹幕版 —— '
                    f'按规则不删除，仅标记状态（文件保留）: {path}')
                reason += '，弹幕版按规则不删除'
            else:
                try:
                    if os.path.exists(path):
                        os.remove(path)
                        reason += '，已按配置删除'
                except OSError as e:
                    self.logger.warning(f'删除不可用产物 {path} 失败：{e}')
        try:
            # ⚠️ 2026-11-16 第二轮复审 N-6：这里**不能**写 SKIPPED。
            #    SKIPPED 在清理闸门里代表"该传的都处理完了，源可以删"，
            #    而这里的实际情况恰恰相反 —— 文件太小/大小未知，产物可能残缺。
            #    生产库里已有一批 `skipped + '文件仅 X MB，低于 30MB 阈值'`，
            #    原因文本又命中闸门的关键词白名单（'低于'/'阈值'），
            #    一旦 --apply，就会删掉唯一完好源。FAILED 同为终态、同样不自动
            #    重试，但不在清理白名单里，语义也对：这是失败，不是"按规则跳过"。
            self.state_repo.set_artifact_state(
                item.artifact_id, ArtifactState.FAILED, last_error=reason)
        except Exception as e:
            self.logger.warning(f'标记产物 {item.artifact_id} 为 failed 失败：{e}')
        self.logger.warning(
            f'产物 {item.artifact_id} 不满足恢复条件（{reason}），'
            f'已标记为 failed，不再重试。')

    def _compute_output_path(self, video) -> str | None:
        """按 ``download_args`` 的命名规则算出该产物的最终路径。

        规则与 ``stream_downloader.segment_callback`` 保持一致：模板取自
        ``output_name``，目录取自 ``output_dir``，扩展名取自 ``output_format``。
        """
        download_args = self.config.get('download_args') or {}
        output_dir = download_args.get('output_dir')
        if not output_dir:
            # 没配输出目录时，产物就在原目录旁边
            output_dir = os.path.dirname(getattr(video, 'path', '') or '') or None
        if not output_dir:
            return None

        template = download_args.get('output_name')
        if template:
            stem = replace_keywords(template, video, replace_invalid=True)
            stem = stem[:int(download_args.get('max_fn_length') or 80)]
        else:
            # 与 segment_callback 的兜底一致：沿用原主名
            stem = os.path.splitext(os.path.basename(video.path))[0]
            stem = stem.replace('[正在录制]', '')
        output_format = download_args.get('output_format') or \
            os.path.splitext(video.path)[1].lstrip('.')
        return os.path.join(output_dir, f'{stem}.{output_format}')

    def _sessions_by_id(self) -> dict:
        """读取状态库中的场次，按 ``session_id`` 建索引（失败时返回空表）。"""
        try:
            return {s.session_id: s for s in self.state_repo.list_sessions()}
        except Exception as e:
            self.logger.warning(f'读取场次记录失败，恢复时将只有产物字段可用：{e}')
            return {}

    def _session_has_ended(self, group_id: str) -> bool:
        try:
            session = self.state_repo.get_session(group_id)
        except Exception as e:
            self.logger.warning(f'读取场次 {group_id} 失败：{e}')
            return False
        return bool(session is not None and session.is_ended)

    @staticmethod
    def _blank_segment_state() -> dict:
        """一个分段的内存状态骨架（与 onLiveSegment 的初值一致）。"""
        # segment_id：状态库用它当主键，而内存里是追加式列表。
        # 以前写库用 idx+1，一旦 livesegment 消息被丢（热重启/路由失败）
        # 两者就不再相等，会把第 N 段的产物记到第 1 段头上。
        return {
            'src_video': {'status': None, 'file': None, 'wait': [], 'segment_id': None},
            'src_video_pre': {'status': None, 'file': None, 'wait': [], 'segment_id': None},
            'dm_video': {'status': None, 'file': None, 'wait': [], 'segment_id': None},
        }

    def _seg_no(self, group_id, vtype, idx):
        """取该槽位的段号（状态库主键）。

        优先用当初登记的 ``segment_id``（来自 ``VideoInfo.segment_id``）；
        拿不到时退回 ``idx + 1``（保底不会比原来更差）。
        """
        try:
            sid = (self.state_dict.get(group_id) or [])[idx].get(vtype, {}).get('segment_id')
            if isinstance(sid, int) and sid > 0:
                return sid
        except Exception:
            pass
        return idx + 1

    def onReady(self, *args, **kwargs):
        return PipeMessage(
            source=self.name,
            target='downloader',
            event='newtask',
            data={
                'dltype': self.config['download_args']['dltype'],
                'taskname': self.name,
                'config': self.config['download_args'],
            }
        )
    
    def _schedule_bad_source_clean(self, group_id, idx: int, video, reason: str) -> list:
        """将已确认不可恢复的坏源排入延迟清理队列（默认 24 小时），绝不清理弹幕版。"""
        if video is None or not getattr(video, 'path', None):
            return []
        try:
            from ..Cleaner import is_dm_video_path
            if is_dm_video_path(video.path):
                self.logger.error(f'{self.name}: 拒绝把弹幕版排入坏源清理: {video.path}')
                return []
        except Exception:
            if DM_MARK in os.path.basename(video.path):
                self.logger.error(f'{self.name}: 拒绝把弹幕版排入坏源清理: {video.path}')
                return []

        if not self.config['common_event_args'].get('auto_clean'):
            self.logger.info(
                f'{self.name}: auto_clean 已关闭，坏源 {os.path.basename(video.path)} 暂不自动清理。'
            )
            return []

        delay = 86400
        clean_args = (self.config.get('clean_args') or {}).get('dm_video') or []
        for rule in clean_args:
            if isinstance(rule, dict) and rule.get('method') == 'delete':
                try:
                    d = float(rule.get('delay') or 0)
                except (TypeError, ValueError):
                    d = 0
                if d > 0:
                    delay = int(d)
                    break

        clean_msg = PipeMessage(
            source=self.name,
            target='cleaner',
            event='newtask',
            request_id=uuid(),
            data={
                'taskname': self.name,
                'files': [video],
                'method': 'delete',
                'delay': delay,
                'args': {'method': 'delete', 'delay': delay},
            },
        )
        group = self.state_dict.get(group_id) or []
        if 0 <= idx < len(group) and 'src_video' in group[idx]:
            group[idx]['src_video']['status'] = 'cleaned'
        seg_no = self._seg_no(group_id, 'src_video', idx)
        self._sync_artifact(
            group_id, 'src_video', seg_no,
            path=video, state=ArtifactState.CLEANED,
            last_error=str(reason or '')[:500],
        )
        self.logger.warning(
            f'{self.name}: 坏源 {os.path.basename(video.path)} 已排入 '
            f'{delay / 3600:.1f} 小时延迟清理队列（原因：{str(reason or "")[:120]}）。'
        )
        return [clean_msg]

    def onRenderUnrecoverable(self, message: PipeMessage):
        """渲染端体检确认坏源不可恢复：标 skipped（不进失败队列）并排入延迟清理。"""
        self.logger.warning(f'{self.name}: {message.msg}')
        request_id = message.request_id
        ret_msgs = []
        matched = []
        if request_id is not None:
            for group_id, states in list(self.state_dict.items()):
                for idx, video_state in enumerate(states):
                    for vtype, info in video_state.items():
                        if request_id not in (info.get('wait') or []):
                            continue
                        info['wait'].remove(request_id)
                        if not info.get('wait') and info.get('status') in ('rendering', 'uploading'):
                            info['status'] = 'skipped'
                            matched.append((group_id, idx, vtype))

        reason = str(message.msg or message.data or '')[:500]
        for group_id, idx, vtype in matched:
            seg_no = self._seg_no(group_id, vtype, idx)
            self._sync_artifact(
                group_id, vtype, seg_no,
                state=ArtifactState.SKIPPED, last_error=reason,
            )
            group = self.state_dict.get(group_id) or []
            src_video = (group[idx].get('src_video') or {}).get('file') if 0 <= idx < len(group) else None
            ret_msgs += self._schedule_bad_source_clean(group_id, idx, src_video, reason)
        return ret_msgs

    def onLiveSegment(self, message:PipeMessage):
        self.logger.log(PROGRESS, f'{self.name}: {message.msg}')
        video:VideoInfo = message.data
        video_state = self._blank_segment_state()
        # P1-3：把真实段号写进内存状态，
        # 使后续写库用的主键与内存下标解耦（防止丢消息后段号错位）。
        _sid = getattr(video, 'segment_id', None)
        for _vs in video_state.values():
            _vs['segment_id'] = _sid
        if self.state_dict.get(video.group_id):
            self.state_dict[video.group_id].append(video_state)
        else:
            self.state_dict[video.group_id] = [video_state]

        bad_reason = getattr(video, 'unrecoverable_reason', None)
        if bad_reason:
            seg_idx = len(self.state_dict[video.group_id]) - 1
            self.state_dict[video.group_id][seg_idx]['src_video'].update({
                'status': 'skipped', 'file': video, 'segment_id': _sid,
            })
            self.state_dict[video.group_id][seg_idx]['dm_video']['status'] = 'skipped'
            self._sync_artifact(
                video.group_id, 'src_video', video.segment_id,
                path=video, state=ArtifactState.SKIPPED, last_error=str(bad_reason)[:500],
            )
            self._sync_artifact(
                video.group_id, 'dm_video', video.segment_id,
                state=ArtifactState.SKIPPED, last_error=str(bad_reason)[:500],
            )
            return self._schedule_bad_source_clean(video.group_id, seg_idx, video, str(bad_reason))

        # 分段已落盘：把源视频登记为 RECORDED（并补上弹幕附属文件）。
        # 下载器通常已登记过，这里是幂等补充（例如虚拟下载/视频下载等不经过下载器分段的路径）。
        self._sync_artifact(video.group_id, 'src_video', video.segment_id,
                            path=video, state=ArtifactState.RECORDED)

        ret_msgs = []
        if self.config['common_event_args'].get('auto_transcode'):
            transcode_args = self.config['render_args']['transcode']
            if transcode_args.get('output_name'):
                filename = replace_keywords(transcode_args['output_name'], video, replace_invalid=True) + \
                        f".{transcode_args.get('format','mp4')}"
            else:
                filename = os.path.splitext(os.path.basename(video.path))[0] + \
                        f"（转码后）.{transcode_args.get('format','mp4')}"
            if transcode_args.get('output_dir'):
                output_dir = transcode_args.get('output_dir')
            else:
                output_dir = os.path.dirname(video.path) + '（转码后）'
            output = os.path.join(output_dir, filename)
            transcode_msg = PipeMessage(
                source=self.name,
                target='render',
                event='newtask',
                request_id=uuid(),
                data={
                    'taskname': self.name,
                    'mode': 'transcode',
                    'video': video,
                    'output': output,
                    'args': transcode_args,
                }
            )
            self.state_dict[video.group_id][-1]['src_video_pre'].update({'status': 'ready', 'file': video})
            self.state_dict[video.group_id][-1]['src_video']['status'] = 'rendering'
            self.state_dict[video.group_id][-1]['src_video']['wait'].append(transcode_msg.request_id)
            # 产物语义是"替代"：src_video_pre 是转码前的原始录制流，src_video 是转码结果。
            self._sync_artifact(video.group_id, 'src_video_pre', video.segment_id,
                                path=video, state=ArtifactState.RECORDED)
            self._sync_artifact(video.group_id, 'src_video', video.segment_id,
                                state=ArtifactState.RENDERING)
            ret_msgs.append(transcode_msg)
        else:
            self.state_dict[video.group_id][-1]['src_video'].update({'status': 'ready', 'file': video})
        
        if self.config['common_event_args'].get('auto_render'):
            render_args = self.config['render_args']['dmrender']
            if render_args.get('output_name'):
                filename = replace_keywords(render_args['output_name'], video, replace_invalid=True) + \
                        f".{render_args.get('format','mp4')}"
            else:
                filename = os.path.splitext(os.path.basename(video.path))[0] + \
                        f"（弹幕版）.{render_args.get('format','mp4')}"
            if render_args.get('output_dir'):
                output_dir = render_args.get('output_dir')
            else:
                output_dir = danmaku_dir_for(video.path)
            output = os.path.join(output_dir, filename)
            render_msg = PipeMessage(
                source=self.name,
                target='render',
                event='newtask',
                request_id=uuid(),
                data={
                    'taskname': self.name,
                    'mode': 'dmrender',
                    'video': video,
                    'output': output,
                    'args': render_args,
                }
            )
            self.state_dict[video.group_id][-1]['dm_video']['status'] = 'rendering'
            self.state_dict[video.group_id][-1]['dm_video']['wait'].append(render_msg.request_id)
            # 弹幕版是独立产物，先登记渲染中的目标路径
            self._sync_artifact(video.group_id, 'dm_video', video.segment_id,
                                path=output, state=ArtifactState.RENDERING,
                                origin=video.dm_file_id)
            ret_msgs.append(render_msg)

        if self.config['common_event_args'].get('auto_upload'):
            ret_msgs += self._check_for_upload(video.group_id, len(self.state_dict[video.group_id])-1)
                
        return ret_msgs
    
    def onLiveEnd(self, message:PipeMessage):
        self.logger.log(PROGRESS, f'{self.name}: {message.msg}.')
        group_id = message.data
        if group_id is None:
            return
        
        if group_id in self.state_dict:
            self.ended_dict[group_id] = time.time()
        else:
            self.logger.debug(f'No such group:{group_id}.')
        
        ret_msgs = []
        if self.config['common_event_args'].get('auto_upload'):
            upload_msgs = self._check_for_upload(group_id)
            ret_msgs += upload_msgs

        self._free_state_memory()
        
        return ret_msgs
    
    def _passes_length_gate(self, video, min_length: float, arg: dict) -> bool:
        """判断一个产物是否通过"长度足够"这道门槛（实时与非实时分支共用）。

        规则**不依赖 ffprobe**：

        - **时长已知**：按 ``min_length`` 判断（与原有行为一致）。
        - **时长未知**（恢复出的产物、升级前登记的旧数据、探测失败）：改用
          **文件大小**判断，阈值取 ``recovery.min_valid_size_mb``（默认 30MB）。
          时间长度未知并不代表文件不可用，而大小是"录到实质内容"的直接证据；
          若沿用"未知就跳过"，恢复出来的产物会永远传不上去。
        """
        duration = getattr(video, 'duration', None)
        # ⚠️ 2026-11-02：先把 -1 / 0 归一化成"未知"。
        #    `FFprobe.get_duration` 探测失败时返回 **-1**（见 DMR/utils/ffprobe.py），
        #    而 -1 是 truthy —— 会走下面的"时长太短"分支直接拒传，
        #    于是"时长未知改用文件大小兜底"对 mkv/flv **永远不生效**。
        #    （对 mp4 结果碰巧一样，所以一直没暴露。）
        try:
            if duration is not None and float(duration) <= 0:
                duration = None
        except (TypeError, ValueError):
            duration = None

        # 0 与 None 同等看待：对已封闭的录制文件来说"时长 0 秒"只意味着元信息
        # 没写上（或探测失败），不是真实时长。
        if duration:
            if duration < min_length:
                self.logger.info(
                    f'视频{video.path}时长为{duration}s，设置{min_length}s，跳过上传。')
                return False
            return True

        # 时长未知 → 用大小兜底。
        # ⚠️ 2026-10-19 修：**渲染产物（mp4/mkv）不能走这个兜底**。
        #    正常的 mp4 收尾时一定会写 moov，ffprobe 必然能读出时长；
        #    读不出时长只有一种可能 —— 进程被中途杀掉、索引没落盘
        #    （"moov atom not found"），也就是**坏文件**。
        #    实测：17:22 那次重启把我自己正在跑的渲染杀了，留下 111MB
        #    无索引的 mp4，这道兜底按"大小够"放行，直接传上了网盘。
        # 只拦渲染产物（mp4/mov/m4v，本程序渲染固定输出 mp4）。
        # 不拦 .mkv/.flv/.ts：那些是**录制**容器（历史上还有一批"假 mkv"=
        # FLV 容器），收尾不规范、时长本来就常读不出，靠大小兜底是合理的。
        _ext = os.path.splitext(str(getattr(video, 'path', '') or ''))[1].lower()
        if _ext in ('.mp4', '.mov', '.m4v'):
            # 2026-11-16（审查报告 L-3 衍生）：光看"内存里的 duration 为空"就判坏
            # 会误伤 —— 重启后从状态库重建的 VideoInfo 本来就没有时长字段
            # （库里的 duration 常为空），文件其实是好的。
            # 这里补一次真实探测，把"数据缺失"和"文件残缺"区分开：
            #   · 能读出时长   → 好文件，按 min_length 正常判断
            #   · 明确读不了   → 缺 moov 的残缺成品，拒绝上传（需重渲）
            #   · 探测工具不可用 → 退回大小兜底（环境问题不能变成"拒传好文件"）
            # ⚠️ 2026-11-16 第二轮复审：原来用 get_media_duration（整文件扫包，
            #    2GB 实测 15 秒），且把"探测失败"当"文件残缺"。改用 probe_status
            #    读容器头即可，并且三态区分。
            _st, _detail = FFprobe.probe_status(video.path)
            if _st == FFprobe.PROBE_OK:
                video.duration = _detail
                if _detail < min_length:
                    self.logger.info(
                        f'视频{video.path}时长为{_detail:.0f}s，设置{min_length}s，跳过上传。')
                    return False
                return True
            if _st == FFprobe.PROBE_UNREADABLE:
                self.logger.error(
                    f'视频{video.path}读不出时长（{_detail}）：渲染产物缺索引，'
                    f'多半是被中途终止的残缺文件，跳过上传 —— 需要重新渲染。')
                return False
            self.logger.warning(
                f'探测 {video.path} 时 ffprobe 不可用（{_detail}），'
                f'退回按文件大小判定是否可上传。')

        min_size_mb = self._min_valid_size_mb()
        size = getattr(video, 'size', None)
        if not size:
            try:
                size = os.path.getsize(video.path)
                video.size = size
            except OSError:
                size = None
        if size is None or size < min_size_mb * 1024 * 1024:
            self.logger.warning(
                f'视频{video.path}的时长未知，且大小不足 {min_size_mb:.0f}MB，'
                f'跳过上传。')
            return False
        self.logger.info(
            f'视频{video.path}的时长未知，按大小 {size / 1024 / 1024:.1f}MB '
            f'判定为可上传。')
        return True

    def _check_for_upload(self, group_id:str, _idx:int=None):
        ret_msgs = []
        if not self.state_dict.get(group_id):
            return ret_msgs
        upload_args = self.config['upload_args']
        # 「高质量大文件跳过上传」规则的配置（render_args.dmrender.skip_upload_rule）
        # ⚠️ 2026-10-16 全盘复查发现：合并上游时 liveevents.py 取上游版为基础，
        #    我们的 _get_upload_skip_rule / _mark_upload_skipped 只搬了方法定义，
        #    **漏了这里的调用点** —— 导致跳过上传规则完全失效（横屏/高码率/高帧率
        #    的视频本应跳过，却全被上传，白占带宽和网盘空间）。
        skip_rule = self._get_upload_skip_rule()
        # ⚠️ 2026-10-23：记录本次是否新命中了「跳过上传」。
        #    命中跳过的槽位**不会**产生任何上传事件 → onUploadEnd 不会来 →
        #    _check_for_clean 永远不会被调用（它只有 onUploadEnd / onTaskError
        #    两个调用点）。而横屏高码率恰恰是最占空间的那一批，于是无限累积。
        #    所以在函数末尾补一次清理判定。
        newly_skipped = False
        # ⚠️ 2026-10-19：跳过上传规则只能用于**有上传规则的槽位**。
        #    之前对所有 'ready' 的 vtype 都跑一遍，连 src_video（上传配置里根本没有它）
        #    也会去做 ffprobe 判断，日志里出现大量
        #    「src_video 命中跳过上传规则（不上传）」的误报，库里还把它记成 SKIPPED。
        _upload_types = set()
        for _k in (upload_args or {}):
            if _k == 'all':
                _upload_types.update(('src_video', 'src_video_pre', 'dm_video'))
            else:
                _upload_types.update(str(_k).split('+'))
        for idx, video_state in enumerate(self.state_dict[group_id]):
            if _idx is not None and idx != _idx:
                continue
            for vtype, info in video_state.items():
                if info['status'] != 'ready':
                    continue
                # 该槽位压根不上传 → 跳过规则无意义，直接不判断
                if vtype not in _upload_types:
                    continue
                # 命中跳过规则 → 标成 upload_skipped（清理流程据此判定"该传的都处理完了"）。
                # 标记必须在提交上传任务之前，否则状态已被置为 uploading。
                if self._mark_upload_skipped(video_state, vtype, info, skip_rule):
                    newly_skipped = True
                    # ⚠️ 2026-10-18 补：把 upload_skipped 持久化到状态库。
                    # 原来只改内存，导致每次重启都重新对同一批文件跑 ffprobe
                    # 判断跳过规则（浪费），而且库里显示 rendered/recorded
                    # 看起来像"卡住了"。SKIPPED 不在 RESUMABLE_STATES，
                    # 写进去之后重启就不会再重跑。
                    # ⚠️ 2026-11-16 复审 N-6：**必须带原因**，而且原因要带专用
                    # 前缀。清理闸门（maintenance.clean_confirmed_uploaded /
                    # tools/clean_sources）只有看到这个前缀才敢删源视频 ——
                    # 之前写库不带 last_error，生产库里 d993c2b2 两条 skipped
                    # 的 last_error 是 None，于是"该清的永远清不掉"。
                    self._sync_artifact(
                        group_id, vtype, self._seg_no(group_id, vtype, idx),
                        state=ArtifactState.SKIPPED,
                        last_error=(f'{SKIP_RULE_MARK}: '
                                    f'{info.get("skip_reason") or "命中跳过上传规则"}'))
                    continue
                for upload_file_types, upload_arg in upload_args.items():
                    # 判断当前视频是否需要上传
                    if vtype in upload_file_types.split('+'):
                        for upid, arg in enumerate(upload_arg):
                            # 实时上传
                            if not arg.get('realtime'):
                                continue
                            if not self._passes_length_gate(info['file'],
                                                            arg.get('min_length', 0) or 0,
                                                            arg):
                                continue
                            # ⚠️ 2026-11-19 重启实测踩到：`_product_video_info()`
                            #   造出来的成品 VideoInfo 显式带 `upload_group_id=None`
                            #   （注释写的是"由上传流程按 group_key 重新挂"），
                            #   而这里原来用 hasattr 判断 —— 属性存在、值是 None，
                            #   于是 `None + '_'` 直接 TypeError，恢复流程整批中断
                            #   （日志：恢复任务 🐈小鱼 的产物失败：unsupported
                            #   operand type(s) for +: 'NoneType' and 'str'）。
                            #   必须按"值是否为空"回退到会话的 group_id。
                            upload_group_id = getattr(info['file'], 'upload_group_id', None) or group_id
                            group_key = upload_group_id+'_'+upload_file_types+'_'+str(upid)
                            upload_msg = PipeMessage(
                                source=self.name,
                                target='uploader',
                                event='newtask',
                                request_id=uuid(),
                                data={
                                    'taskname': self.name,
                                    'files': [info['file']],
                                    'engine': arg['engine'],
                                    'stateless': False,
                                    'upload_group': group_key,
                                    'args': arg,
                                }
                            )
                            self.state_dict[group_id][idx][vtype]['status'] = 'uploading'
                            self.state_dict[group_id][idx][vtype]['wait'].append(upload_msg.request_id)
                            # 状态库：登记上传组（上传器成功后会回写 bvid）并把产物标为上传中。
                            # group_key 与上传器使用的键必须一致，否则 bvid 会落到另一个键上。
                            self._sync_upload_group(group_key, arg)
                            self._sync_artifact(group_id, vtype, self._seg_no(group_id, vtype, idx),
                                                state=ArtifactState.UPLOADING)
                            ret_msgs.append(upload_msg)
        
        # 如果当前视频组已经被标记结束，检查是否有视频组完全准备好上传（用于非实时上传）
        if group_id in self.ended_dict:
            # 遍历所有视频类型
            video_types = list(self.state_dict[group_id][-1].keys())
            for vtype in video_types:
                # 检查是否全部准备上传
                videos = []
                for idx, video_state in enumerate(self.state_dict[group_id]):
                    st = video_state[vtype]['status']
                    if st == 'ready':
                        videos.append(video_state[vtype]['file'])
                    elif st == 'upload_skipped':
                        # 命中跳过规则的分段视作"该传的已处理完"，否则非实时路径
                        # 会因为永远凑不齐 ready 而完全不提交上传
                        continue
                    else:
                        videos = []
                        break
                if not videos:
                    continue

                # 判断当前视频是否需要上传
                for upload_file_types, upload_arg in upload_args.items():
                    if vtype in upload_file_types.split('+'):
                        for upid, arg in enumerate(upload_arg):
                            # 此处只做非实时上传
                            if arg.get('realtime'):
                                continue
                            # 与实时分支同一规则：时长已知按 min_length，
                            # 时长未知改用文件大小判定（不依赖 ffprobe）。
                            min_length = arg.get('min_length', 0) or 0
                            up_videos = [video for video in videos
                                         if self._passes_length_gate(
                                             video, min_length, arg)]
                            if not up_videos:
                                # 所有分段都不达标：跳过而非索引空列表
                                # （原实现直接取 up_videos[0]，会抛 IndexError
                                # 并中断事件处理）
                                continue
                            # 同上：upload_group_id 可能是 None（成品 VideoInfo），
                            # 按值回退，别用 hasattr 判断。
                            upload_group_id = getattr(up_videos[0], 'upload_group_id', None) or group_id
                            group_key = upload_group_id+'_'+upload_file_types+'_'+str(upid)
                            upload_msg = PipeMessage(
                                source=self.name,
                                target='uploader',
                                event='newtask',
                                request_id=uuid(),
                                data={
                                    'taskname': self.name,
                                    'files': up_videos,
                                    'engine': arg['engine'],
                                    'stateless': True,
                                    'upload_group': group_key,
                                    'args': arg,
                                }
                            )
                            # 标记状态信息
                            # ⚠️ 2026-11-16：只标记**实际进入 up_videos** 的分段。
                            #    原实现遍历 state_dict 全部槽位无条件标 uploading，
                            #    连被 min_length 过滤掉的分段也挂上了 wait →
                            #    onUploadEnd 把它们一起标 uploaded → 24h 后删源，
                            #    而那些分段**从未上传**，源是唯一副本。
                            _up_keys = {
                                os.path.normcase(str(getattr(v, 'path', v)))
                                for v in up_videos
                            }
                            _marked = 0
                            for idx, _vs in enumerate(self.state_dict[group_id]):
                                _f = _vs.get(vtype, {}).get('file')
                                if _f is None:
                                    continue
                                _k = os.path.normcase(str(getattr(_f, 'path', _f)))
                                if _k not in _up_keys:
                                    continue
                                _vs[vtype]['status'] = 'uploading'
                                _vs[vtype]['wait'].append(upload_msg.request_id)
                                self._sync_artifact(
                                    group_id, vtype,
                                    self._seg_no(group_id, vtype, idx),
                                    state=ArtifactState.UPLOADING)
                                _marked += 1
                            _dropped = len(up_videos) - _marked
                            if _dropped > 0:
                                self.logger.warning(
                                    f'{self.name}: {_dropped} 个待上传分段未在状态槽中找到'
                                    f'（不标记上传，源文件保留）。')
                            self._sync_upload_group(group_key, arg)
                            ret_msgs.append(upload_msg)

        # ── 2026-10-23 修：命中跳过上传的分段补一次清理判定 ────────────
        #    upload_skipped 是终态，_check_for_clean 认它，缺的只是"谁来调"。
        #    重复调用是安全的：src_video 提交前会先判 status != 'cleaned'。
        if newly_skipped and self.config['common_event_args'].get('auto_clean'):
            try:
                clean_msgs = self._check_for_clean(group_id)
                if clean_msgs:
                    self.logger.info(
                        f'{self.name}: 命中跳过上传，已按清理规则安排删除源文件 '
                        f'（{len(clean_msgs)} 个任务）')
                ret_msgs += clean_msgs
            except Exception as e:
                self.logger.error(
                    f'{self.name}: 跳过上传后的清理判定出错: {type(e).__name__}: {e}')

        return ret_msgs
    
    def _group_or_none(self, group_id, *, source: str):
        """取某个录制分组的运行时状态；不存在时告警并返回 ``None``。

        **为什么必须判空**：``state_dict`` 会因两种正常情况变空：

        1. 任务被**重启**（配置更新时是"删任务 + 5 秒后重建任务"）——
           `onExit` 清空 ``state_dict``，而**旧任务实例派发出去的渲染/转码/上传任务
           仍在管道里**。它们完成后会把结果发回**任务名**，此时消息由**新的实例**
           处理，而新实例的 ``state_dict`` 是空的。
        2. 分组处理完成后由 :meth:`_free_state_memory` 主动释放。

        这两种情况下"结果到达时分组已不存在"是**预期现象**，不是错误 ——
        丢弃即可，但必须记日志，否则会像"上传成功却记不上账"那样难以定位。
        （生产实测：渲染在任务重启 2 分钟后才回来，直接把监听线程打挂。）
        """
        group = self.state_dict.get(group_id)
        if group is None:
            self.logger.warning(
                f'{self.name}: 收到 {source} 的结果，但分组 {group_id} 已不存在'
                f'（任务可能已被重启或该分组已处理完毕），结果已丢弃。'
            )
        return group

    def onRenderEnd(self, message:PipeMessage):
        self.logger.log(PROGRESS, f'{self.name}: {message.msg}.')
        request_id = message.request_id
        video:VideoInfo = message.data.get('output')
        video_states = self._group_or_none(video.group_id, source='渲染/转码')
        if video_states is None:
            # ⚠️ 2026-11-29：「重试失败任务」重投的任务带着旧 request_id，而它的
            #    group_id 可能已经不在内存里（场次回收 / 重启后队列重建）。
            #    原来在这里直接 return []，下面的兜底认领永远走不到，映射就永久
            #    留在 .temp/retry_requests.json 里，重试成功了状态还是 failed。
            #    先尝试认领（认领本身按 _gid 查 state_dict，不依赖这个分组）。
            self._adopt_retry(request_id, video)
            # 返回空列表而非 None：本方法的契约是"要派发的消息列表"，调用方会直接
            # 拼接（``ret_msgs += func(msg)``），返回 None 会抛 TypeError。
            return []
        # 将状态信息中request_id对应的等待移除
        matched = False
        for idx, video_state in enumerate(video_states):
            for vtype, info in video_state.items():
                if request_id in info['wait']:
                    matched = True
                    self.state_dict[video.group_id][idx][vtype]['wait'].remove(request_id)
                    if len(self.state_dict[video.group_id][idx][vtype]['wait']) == 0:
                        self.state_dict[video.group_id][idx][vtype]['status'] = 'ready'
                        self.state_dict[video.group_id][idx][vtype]['file'] = video
                        # 渲染/转码完成 → 结果成为该槽位的成品（RENDERED）
                        self._sync_artifact(video.group_id, vtype, self._seg_no(video.group_id, vtype, idx),
                                            path=video,
                                            state=ArtifactState.RENDERED)

        # 2026-11-16 修（审查报告 L-2）：WebUI「重试失败任务」走的是插件
        # retry_task，重投的 task 带着旧 request_id，而 onTaskError 已经把它从
        # wait 里摘掉 → 上面的循环一个都匹配不上，重试成功也白搭（状态停在
        # failed、不上传、不清理）。这里用失败时记下的映射兜底认领。
        if not matched and request_id is not None:
            self._adopt_retry(request_id, video)
        
        ret_msgs = []
        if self.config['common_event_args'].get('auto_upload'):
            upload_msgs = self._check_for_upload(video.group_id)
            ret_msgs += upload_msgs

        self._free_state_memory()
        return ret_msgs
    
    def _check_for_clean(self, group_id=None):
        ret_msgs = []
        clean_args = self.config['clean_args']
        # ⚠️ 2026-10-19 修：参数 group_id 下面被循环变量直接覆盖了，
        #    导致传入的 group_id 完全不生效（总是遍历全部分组）。
        #    虽然目前所有调用点都是不传参数的，但传入时行为会误导。
        _only = group_id
        for group_id, video_states in self.state_dict.items():
            if _only is not None and group_id != _only:
                continue
            for idx, video_state in enumerate(video_states):
                for vtype, info in video_state.items():
                    # ⚠️ 2026-10-19：之前只认 'uploaded'，导致
                    #   命中跳过上传规则的文件（横屏/高码率，恰恰是最占空间的）
                    #   永远不会被清理。而 evaluate_upload_skip_rule 的设计
                    #   语义明确写着“原视频照常清理，弹幕版留存”。
                    # ⚠️ 但 'failed' 不能认：渲染失败时源视频是**唯一副本**，
                    #   删了就永远没了（应该保留待人工重渲染）。
                    # ⚠️ 2026-10-23 修：'skipped' 是状态库里 SKIPPED 落盘的字符串，
                    #    内存里叫 'upload_skipped' —— 两者不是一个名字。
                    #    进程重启后状态是从库里恢复的，dm_video 恢复出来就是 'skipped'；
                    #    这里不认它 → 只要重启一次，这批文件就永远清不掉。
                    #    实盘：断尾人类/小鱼大王 累计 42.9 GB 源视频滞留在磁盘。
                    if info['status'] not in ('uploaded', 'upload_skipped', 'skipped'):
                        continue
                    # ⚠️ 2026-11-29：wait 里还有未完成的子任务（渲染/上传队列）说明
                    #    这个槽位仍在流程中 —— 状态可能已被前面某轮先写成 uploaded，
                    #    但文件还在被读取/写入。此时删源会把正在上传的输入抽走。
                    if info.get('wait'):
                        continue
                    for clean_file_types, clean_arg in clean_args.items():
                        # 判断当前视频是否需要清理
                        if not (vtype in clean_file_types.split('+') or clean_file_types == 'all'):
                            continue
                        # 只有真正命中了清理规则才标记为 cleaned ——
                        # 原实现的赋值在循环之外，会对**所有**已上传产物无条件置为
                        # cleaned，导致"没清理的文件被当作已清理"而提前释放状态。
                        for arg in clean_arg:
                            # ── 是否删除"当前这一种"视频本身 ──────────────
                            # ⚠️ 2026-10-18 新增 w_dmfile（默认 True = 保持原行为）：
                            #    用户的核心需求是「只删源视频，弹幕版必须留在本地
                            #    且要上传」。而原来的清理逻辑只能"连弹幕版一起删"，
                            #    满足不了这个需求。
                            #    配法：clean_args 用 dm_video 键 + w_srcfile: True
                            #         + w_dmfile: False
                            #    效果：弹幕版上传成功后，只删源视频和源弹幕，
                            #          弹幕版本身保留在本地（状态保持 uploaded）。
                            # ⚠️ 2026-10-19 用户硬性要求：**弹幕版永不清理**。
                            #    原来只有配置写 w_dmfile: False 才保留弹幕版本身，
                            #    一旦配置被改回 True（或默认值变了），上传成功的
                            #    弹幕版就会被删 —— 一次性、不可恢复。
                            #    现在无条件保留，不看配置。Cleaner 里还有第二道闸。
                            keep_self = (vtype == 'dm_video')
                            files = [] if keep_self else [info['file']]

                            # 判断是否需要清理源文件
                            if vtype == 'dm_video' and arg.get('w_srcfile', False) == True and video_state['src_video']['file'] is not None:
                                # 已经清过的不要重复提交（否则每轮事件都白删一次）
                                if video_state['src_video'].get('status') != 'cleaned':
                                    files.append(video_state['src_video']['file'])
                                    self.state_dict[group_id][idx]['src_video']['status'] = 'cleaned'
                                    self._sync_artifact(group_id, 'src_video', self._seg_no(group_id, 'src_video', idx),
                                                        state=ArtifactState.CLEANED)
                            # 判断是否需要清理源文件（转码前）
                            # ⚠️ 2026-12-07 复审订正：审查时我曾给这里加 `status != 'cleaned'`
                            #    防重（照搬上面 src_video 的写法），**这是错的**，已撤销。
                            #    unit_tests/test_liveevents.py::
                            #    test_w_srcpre_cleans_replaced_original_when_cleaning_src_video
                            #    明确断言「status=cleaned 时仍要一并清理」—— 因为 src_video_pre
                            #    是**被 src_video 替代**的原始流，它的删除必须跟着 src_video 走，
                            #    不能因为自己曾标过 cleaned 就跳过，否则原始流会永久滞留磁盘
                            #    （与历史上 42.9 GB 源视频滞留同一类问题）。
                            #    代价是同一路径可能被重复提交删除（Cleaner 侧幂等，仅产生日志噪音），
                            #    属于既定取舍，不在本轮改动范围。
                            if vtype == 'src_video' and arg.get('w_srcpre', True) == True and video_state['src_video_pre']['file'] is not None:
                                files.append(video_state['src_video_pre']['file'])
                                self.state_dict[group_id][idx]['src_video_pre']['status'] = 'cleaned'
                                self._sync_artifact(group_id, 'src_video_pre', self._seg_no(group_id, 'src_video_pre', idx),
                                                    state=ArtifactState.CLEANED)

                            # 没有任何文件要删（例如 keep_self 且无源文件可删）→ 跳过
                            if not files:
                                continue

                            # ⚠️ 2026-12-07 修（审查 P2）：原来写 arg['method'] / arg['delay']，
                            #    任一字段缺失就 KeyError，而 _check_for_clean 是**全量遍历所有分组**
                            #    的 —— 一个分组配置写漏，整轮清理直接中断，后面所有分组都不再清理。
                            #    改成 .get 兜底 + warning，缺字段不再拖垮全局。
                            _method = arg.get('method')
                            if not _method:
                                _method = 'delete'
                                self.logger.warning(
                                    f'{self.name}: clean_args 缺少 method 字段，默认按 delete 处理: {clean_file_types}')
                            _delay = arg.get('delay')
                            if _delay is None:
                                _delay = 0
                                self.logger.warning(
                                    f'{self.name}: clean_args 缺少 delay 字段，默认立即清理: {clean_file_types}')
                            clean_msg = PipeMessage(
                                source=self.name,
                                target='cleaner',
                                event='newtask',
                                request_id=uuid(),
                                data={
                                    'taskname': self.name,
                                    'files': files,
                                    'method': _method,
                                    'delay': _delay,
                                    'args': arg,
                                }
                            )
                            # keep_self 时**不能**把当前 vtype 标成 cleaned，
                            # 否则状态库会把"仍然保留在本地"的弹幕版记成已清理。
                            if not keep_self:
                                self.state_dict[group_id][idx][vtype]['status'] = 'cleaned'
                                self._sync_artifact(group_id, vtype, self._seg_no(group_id, vtype, idx),
                                                    state=ArtifactState.CLEANED)
                            ret_msgs.append(clean_msg)

        return ret_msgs
    
    def _free_state_memory(self):
        # ── ⚠️ 2026-10-19 修：之前用**单一** final_status 做判据，
        #    但 `w_dmfile: False`（弹幕版永久保留）下，
        #    dm_video 会永远停在 'uploaded'、不会变 'cleaned'，
        #    于是分组永远达不到 final_status → 只能等 72 小时超时释放。
        #    现在改成“可接受状态集”：
        #      · 失败/'upload_skipped' 本来就是终态，无需等待
        #      · 当清理规则声明了 w_dmfile=False 时，'dm_video 保持 uploaded' 也算完成
        final_status = 'ready'
        if self.config['common_event_args'].get('auto_upload'):
            final_status = 'uploaded'
        if self.config['common_event_args'].get('auto_clean'):
            final_status = 'cleaned'

        ok_status = {final_status, 'failed', 'upload_skipped', 'skipped'}
        # ⚠️ 2026-10-19：弹幕版永不清理（用户要求），它上传成功后不会再有
        #    'cleaned' 这个状态，所以 'uploaded' 就是它的终点。
        #    原来靠"配置里 w_dmfile 是否为 False"来判断，配置一改就退化成
        #    只能等 72 小时超时释放；改成按 vtype 判断，与配置无关。

        for group_id in list(self.ended_dict.keys()):
            # ``ended_dict`` 可能含有 ``state_dict`` 里没有的组：
            # ``onLiveEnd`` 在分组不存在时只记 debug 而没有写入 ``ended_dict``，
            # 但恢复流程（``resume_recovered``）会直接写 ``ended_dict``。
            # 直接下标访问会抛 KeyError 并打断监听线程。
            if group_id not in self.state_dict:
                self.ended_dict.pop(group_id, None)
                continue
            need_free = True
            for idx, video_state in enumerate(self.state_dict[group_id]):
                for vtype, info in video_state.items():
                    _st = info['status']
                    if _st is None:
                        continue
                    if vtype == 'dm_video' and _st == 'uploaded':
                        continue
                    if _st not in ok_status:
                        need_free = False
                        break
                if not need_free: break
            if need_free:
                self.logger.debug(f'视频组{group_id}处理完成，视频信息已被释放.')
                self.ended_dict.pop(group_id, None)
                self.state_dict.pop(group_id, None)
                self._sessions_ensured.discard(group_id)

        for group_id in list(self.ended_dict.keys()):
            if time.time() - self.ended_dict[group_id] > 72*3600:
                self.logger.debug(f'视频组{group_id}处理超时，视频信息将被释放.')
                self.ended_dict.pop(group_id, None)
                self.state_dict.pop(group_id, None)
                self._sessions_ensured.discard(group_id)

    def onUploadEnd(self, message:PipeMessage):
        self.logger.log(PROGRESS, f'{self.name}: {message.msg}.')
        request_id = message.request_id
        # 将状态信息中request_id对应的等待移除
        matched = False
        for group_id, video_states in self.state_dict.items():
            for idx, video_state in enumerate(video_states):
                for vtype, info in video_state.items():
                    if request_id in info['wait']:
                        matched = True
                        self.state_dict[group_id][idx][vtype]['wait'].remove(request_id)
                        if len(self.state_dict[group_id][idx][vtype]['wait']) == 0:
                            self.state_dict[group_id][idx][vtype]['status'] = 'uploaded'
                            # 全部待处理请求都结束了 → 该产物确实已进稿件
                            self._sync_artifact(group_id, vtype, self._seg_no(group_id, vtype, idx),
                                                state=ArtifactState.UPLOADED)

        # 2026-11-16 修（审查报告 L-2）：与 onRenderEnd 同理 —— WebUI 重试上传
        # 成功后，旧 request_id 已不在 wait 里，不兜底的话状态永远是 failed，
        # 清理逻辑（要求 uploaded）也不会接手，源文件白占磁盘。
        if not matched and request_id is not None:
            adopted = self._pop_retriable(request_id)
            if adopted is not None:
                _gid, _vtype, _idx = adopted
                _idx = int(_idx)
                _states = self.state_dict.get(_gid) or []
                if 0 <= _idx < len(_states) and _vtype in _states[_idx]:
                    slot = _states[_idx][_vtype]
                    slot['wait'] = []
                    slot['status'] = 'uploaded'
                    self.logger.info(
                        f'{self.name}: 重试上传成功，{_vtype} 状态由 failed 修正为 uploaded。')
                    self._sync_artifact(_gid, _vtype, self._seg_no(_gid, _vtype, _idx),
                                        state=ArtifactState.UPLOADED)
                else:
                    self.logger.info(
                        f'{self.name}: 重试上传成功（场次 {_gid} 不在内存），'
                        f'直接回写状态库 UPLOADED。')
                    self._sync_artifact(_gid, _vtype, _idx + 1,
                                        state=ArtifactState.UPLOADED)
        
        ret_msgs = []
        if self.config['common_event_args'].get('auto_clean'):
            clean_msgs = self._check_for_clean()
            ret_msgs += clean_msgs
        self._free_state_memory()
        
        return ret_msgs


    def _get_upload_skip_rule(self) -> dict:
        """读取「高质量大文件跳过上传」规则（配置在 render_args.dmrender.skip_upload_rule）。"""
        try:
            rule = (self.config.get('render_args') or {}).get('dmrender', {}).get('skip_upload_rule')
        except Exception:
            rule = None
        return rule if isinstance(rule, dict) else {}


    def _mark_upload_skipped(self, video_state:dict, vtype:str, info:dict, skip_rule:dict,
                             sample_video=None) -> bool:
        """判断该文件是否命中跳过规则；命中则标记 upload_skipped 并返回 True。

        标记成 upload_skipped（而不是保持 ready）是必须的：
        清理逻辑在 auto_upload 打开时要求状态为 uploaded 才清理，
        如果只是"不提交上传任务"，状态会永远停在 ready，
        导致原视频永远删不掉。upload_skipped 会被当作"该传的都处理完了"。
        """
        if not skip_rule or not skip_rule.get('enabled'):
            return False
        # 已经处理过的不要重复判断，否则会把真实的上传中状态覆盖掉
        if info.get('status') != 'ready':
            return False
        if info.get('upload_skipped'):
            return True

        video = sample_video or info.get('file')
        if video is None:
            return False

        try:
            should_skip, detail = evaluate_upload_skip_rule(video, skip_rule, logger=self.logger)
        except Exception as e:
            self.logger.warning(f'跳过上传规则判断出错，按不跳过处理: {type(e).__name__}: {e}')
            return False

        if not should_skip:
            self.logger.debug(f'{self.name}: {vtype} 不跳过上传（{detail}）')
            return False

        self.logger.info(
            f'{self.name}: {vtype} 命中跳过上传规则（{detail}），'
            f'不上传（B站和网盘都跳过）。文件: {getattr(video, "path", "?")}'
        )
        info['upload_skipped'] = True
        info['status'] = 'upload_skipped'
        # 把判定细节留在内存槽位里：调用方要把它写进状态库的 last_error，
        # 清理闸门靠这个专用前缀区分"按规则跳过"和"文件太小被跳过"。
        info['skip_reason'] = str(detail)
        return True


    def _persist_failed(self, group_id: str, vtype: str, idx: int,
                        error_msg, prev_status: str | None = None) -> None:
        """把"任务失败"落到状态库：状态 FAILED + last_error + attempts+1。

        为什么不能只调 ``_sync_artifact(state=FAILED)``：
        它走 ``set_artifact_state(key, state)`` 时不带 ``last_error``，
        于是库里只剩一个干巴巴的 failed，**不知道失败原因**，下次重跑
        还是原地踩坑。这里直接调 repository 把三者一起写。

        ``attempts`` 用 bump 语义累加：失败一次算一次尝试，这样
        "同一段反复渲染失败"能从 attempts 一眼看出来，而不是永远 0。

        整个方法**不抛异常**：状态写库失败绝不能连累清理判定 ——
        源视频该清还得清，否则回到 10-05 那个活体泄漏的老问题。
        """
        if self.state_repo is None:
            return
        kind = _VTYPE_TO_KIND.get(vtype)
        if kind is None:
            return
        try:
            seg_no = self._seg_no(group_id, vtype, idx)
            if not isinstance(seg_no, int) or seg_no < 0:
                return
            if not self._ensure_session(group_id):
                return
            key = make_artifact_key(group_id, kind, seg_no)
            reason = str(error_msg or '')[:500] or None
            if self.state_repo.get_artifact(key) is None:
                # 理论上失败前一定登记过，兜底补建，免得状态凭空消失
                info = self._lookup_state(group_id, seg_no, vtype) or {}
                path = getattr(info.get('file'), 'path', None)
                self.state_repo.upsert_artifact(
                    key, group_id, seg_no, kind, ArtifactState.FAILED,
                    path=path, origin=info.get('origin'),
                )
                self.state_repo.set_artifact_state(
                    key, ArtifactState.FAILED,
                    last_error=reason, bump_attempts=True)
            else:
                self.state_repo.set_artifact_state(
                    key, ArtifactState.FAILED,
                    last_error=reason, bump_attempts=True)
            self.logger.warning(
                f'产物 {key} 已落库为 failed（上一次内存状态: {prev_status}），'
                f'重启后不会再被当作"渲染中"重跑。'
            )
        except Exception as e:
            self.logger.warning(
                f'写库标记产物失败状态出错（{group_id}/{vtype}/{idx}）：'
                f'{type(e).__name__}: {e}'
            )

    def onTaskError(self, message:PipeMessage):
        """渲染 / 上传失败时的状态收敛（render/error、uploader/error）。

        ⚠️⚠️ 为什么必须收敛状态（2026-10-05 审查发现的活体泄漏）：
            原来 render/error 和 uploader/error 都走 defaultEvent，
            只打一行日志、**完全不动状态**。后果：
              1) wait 里的 request_id 永远留着 → _check_for_clean 的第二道
                 防线（wait 非空不清理）永远挡着 → **源视频永不清理**
              2) dm_video 永久停在 'rendering' → 第三道防线也永远挡着
              3) 该分组永远达不到终态 → _free_state_memory 永不释放 → 内存泄漏
            实盘证据：18 次渲染错误 → 8 个 .mkv 共 1.76GB 永久滞留在磁盘；
            上线至今「视频信息已被释放」出现 0 次。

        修复做法：把失败的 request_id 从 wait 里剔除，把该 vtype 置成 'failed'
        （算终态，允许清理源文件、允许释放分组），然后补一次清理检查，
        免得这个失败的文件要等到下播才被处理。

        ⚠️⚠️ 2026-11-09 补：失败状态**必须写库**（此前只改了内存）。
            上面的修复只收敛了内存里的 state_dict，没有调用 _sync_artifact，
            于是 `_STATUS_TO_STATE['failed']` 这条映射从来没真正生效过 ——
            全库 state='failed' 的记录数为 0 就是证据。实盘后果：
              渲染失败 → 内存标 failed（本次运行正确）
                       → 状态库仍滞留在 'rendering'
                       → 下次重启，_step0_sanitize_unstable 把它降成 'recorded'
                       → 重新渲染失败一遍 → 无限循环，且 attempts 一直是 0
            实盘事故（进程连续运行 6 天、从不重启，所以永远等不到 reconcile）：
              君君.-2026年11月06日18点52分  渲染失败（产物 95s/134s）
              vvu-2026年11月07日14点19分    渲染失败（产物 3096s/3589s）
            两条都停在 rendering / attempts=0 / last_error=None。

            注意 _sync_artifact(state=...) 只写状态不写错误原因，所以这里
            额外调 set_artifact_state 把 last_error 与 attempts 一起落盘 ——
            否则下次重启又得从头猜它为什么失败。

        注意：error 事件的 `data` 是**错误描述字符串**（不是 dict），
        分组只能靠 request_id 反查 —— 所以这里遍历全部 state_dict。
        """
        self.logger.warning(f'{self.name}: {message.msg}')

        request_id = message.request_id
        ret_msgs = []
        touched_groups = set()
        #: 本次被标 failed 的 (group_id, vtype, segment_id)，供后面写库
        failed_slots = []

        if request_id is not None:
            for group_id, states in list(self.state_dict.items()):
                for idx, video_state in enumerate(states):
                    for vtype, info in video_state.items():
                        if request_id not in (info.get('wait') or []):
                            continue
                        info['wait'].remove(request_id)
                        touched_groups.add(group_id)
                        # wait 清空且仍停在"进行中"的状态 → 标 failed（终态）
                        if not info.get('wait') and info.get('status') in (
                                'rendering', 'uploading'):
                            prev_status = info.get('status')
                            info['status'] = 'failed'
                            failed_slots.append((group_id, vtype, idx, prev_status))
                            # 留一份"失败请求 → 槽位"映射：WebUI 点重试时插件会用
                            # **同一个 request_id** 重投，而那时它已不在 wait 里了
                            # （审查报告 L-2，见 onRenderEnd/onUploadEnd 的兜底）。
                            if request_id is not None:
                                _retriable = self._retriable_map()
                                _retriable[request_id] = (group_id, vtype, idx)
                                # 只保留最近 500 条，防止长期运行无限增长
                                if len(_retriable) > 500:
                                    for _k in list(_retriable)[:100]:
                                        _retriable.pop(_k, None)
                                self._save_retriable()
                            self.logger.warning(
                                f'{self.name}: {vtype} 标记为 failed（任务失败，不再等待），'
                                f'文件: {getattr(info.get("file"), "path", "?")}'
                            )

        # 失败状态写库（2026-11-09 补，见上方 docstring）。
        # 放在循环外统一做，避免在遍历 state_dict 时夹带 I/O。
        for group_id, vtype, idx, prev_status in failed_slots:
            self._persist_failed(group_id, vtype, idx, message.msg, prev_status)

        # 失败的文件也要走一次清理判定，别等到下播
        if self.config['common_event_args'].get('auto_clean'):
            for group_id in touched_groups:
                try:
                    ret_msgs += self._check_for_clean(group_id)
                except Exception as e:
                    self.logger.error(f'{self.name}: 失败文件清理判定出错: {type(e).__name__}: {e}')
        return ret_msgs

    def onExit(self, *args, **kwargs) -> None:
        self.logger.info(f'{self.name}: 任务结束.')
        self.state_dict.clear()
        self.ended_dict.clear()
        return PipeMessage(
            source=self.name,
            target='downloader',
            event='stoptask',
            data=self.name,
        )
