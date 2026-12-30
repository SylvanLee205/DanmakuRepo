# -*- coding: utf-8 -*-
"""录制期守护：尽早发现"这一段已经废了"，主动结束本段并重连。

为什么放在录制端（2026-11-28）
------------------------------
分段落盘后 1 小时才渲染，问题要等到渲染完、上传完用户才看得见。两类事故都能
在录制开始后的头一两分钟内看出来：

1. **坏流**（vvu 11-27 17:08）：``GetStreamURL`` 失败 60 秒后重试"成功"，
   拿到的却是一条整段 93% 宏块无效的流。现在会录满一个分段（532MB）才失败。
   判据：对已经落盘的部分解码，统计 ``error while decoding MB`` / ``concealing``。
2. **中途换清晰度档**（土豆/妲己，实测 12% 的分段有）：同一个 ts 里出现
   1088x1920 → 720x1280 → 544x768。渲染时编码器尺寸锁定首帧，后面的帧要么
   让编码器崩（libx264），要么被 QSV 猜错位置 —— 成品就是接缝/画中画。
   判据：扫 TS 里的 SPS，和本段首帧比对。

发现后只是**结束本段**（抛异常 → 上层 0 秒退避立即重连），不是停录：
新分段自带正确的容器头，坏流则有机会换一个 CDN 节点。
"""
from __future__ import annotations

import logging
import os
import threading
import time

from DMR.utils.mediahealth import describe, is_bad, probe_decode_errors
from DMR.utils.tssps import SpsReader

# ── 分辨率切换 ────────────────────────────────────────────────────────────
# 轮询间隔：更短会更早发现，但每次都要读增量 + 扫包，10 秒是性能与时效的折中。
RESOLUTION_POLL_INTERVAL = 10.0
# 本段至少录满这么久才允许因换档而切段：避免平台抖动（切来切去）产生一堆碎片。
RESOLUTION_MIN_SEGMENT_SECONDS = 300.0
# 一小时内最多因换档切几次段。超过就只记日志，交给渲染端的统一尺寸兜底。
RESOLUTION_MAX_SWITCHES_PER_HOUR = 6
# 单次最多读多少增量数据，防止长时间阻塞后一次性扫几百 MB。
RESOLUTION_READ_LIMIT = 16 << 20
# 宽高差在一个宏块（16px）以内视为**同一档**，不切段。
# 2026-11-28 实测：抖音推同一路 1080x1920 时，SPS 的裁剪标志会偶尔变 ——
# 带裁剪算出 1080x1920，不带算出 1088x1920（68 个宏块），两者只差 8 像素、
# 画面完全一样。原来按"尺寸不等就切"，一晚白切了 4 次（uu萌 1088↔1080
# 来回跳）。720x1270 与 720x1280 同理（差 10 像素的裁剪）。
RESOLUTION_TOLERANCE = 16

# ── 坏流体检 ──────────────────────────────────────────────────────────────
# 段录满这么久之后做第一次解码体检（此时文件头部已经是完整数据，不会读到半截）。
HEALTH_CHECK_AFTER_SECONDS = 75
# 体检时解码多少秒
HEALTH_SAMPLE_SECONDS = 45
# 判定为坏流的阈值：解码宏块错误次数 / 累计被掩盖的宏块数
HEALTH_BAD_MB_ERRORS = 15
HEALTH_BAD_CONCEAL_MACROBLOCKS = 8160 * 3
HEALTH_TIMEOUT_SECONDS = 180

logger = logging.getLogger(__name__)


class SegmentSwitch(RuntimeError):
    """主动结束本段（换分辨率档 / 本段已废），不是故障。

    上层重连逻辑对所有异常一视同仁（0 秒退避立即重连），但**上报措辞**不同：
    原来这类主动切段会以 ``liveerror`` 发出去，日志里显示成"录制过程出错"，
    让人以为真出了故障。用这个子类把两类区分开。
    """


class BadStreamError(RuntimeError):
    """录制期体检判定当前流严重损坏（如大量宏块错误），需退避重连并二次复核。"""


class RecordGuard:
    """录制期守护。两个检测器共用一条"当前分段"的游标。

    典型用法（下载器主循环里）::

        guard.on_segment(path, started_at)
        reason = guard.poll()
        if reason:
            raise RuntimeError(reason)      # 交给上层的重连逻辑
    """

    def __init__(self,
                 taskname: str = '',
                 ffmpeg: str = None,
                 enable_resolution: bool = True,
                 enable_health: bool = True,
                 logger=None):
        self.taskname = taskname
        self.ffmpeg = ffmpeg
        self.enable_resolution = enable_resolution
        self.enable_health = enable_health and bool(ffmpeg)
        self.logger = logger or logging.getLogger(__name__)

        self._path = None
        self._started_at = 0.0
        self._reader = SpsReader()
        self._offset = 0
        self._base_size = None
        self._switch_times = []
        self._last_poll = 0.0
        self._health_done = False
        self._health_checked_at = 0.0
        #: 体检在**后台线程**里跑（解码 45 秒），poll() 只查结果。
        #: 以前是同步跑：主循环被卡住几十秒，期间不消费 ffmpeg 输出，
        #: 15 秒窗口的超时判定就可能误伤（见 ffmpeg.py 的 _check_window_alive）。
        self._health_thread = None
        self._health_cancel = threading.Event()
        self._health_result = ''
        self._deferred_size = None
        #: 最近一次 poll 命中的检测器：'' / 'health' / 'resolution'
        self.last_kind = ''

    # ── 对外 ──────────────────────────────────────────────────────────────
    def on_segment(self, path: str, started_at: float = None) -> None:
        """切换到新分段（新文件 / 新一次录制）。"""
        if path == self._path and self._started_at:
            return
        self._path = path
        self._started_at = started_at if started_at is not None else time.monotonic()
        self._reader.reset()
        self._offset = 0
        self._base_size = None
        self._health_done = False
        # 换段后旧结论作废；仍在跑的体检线程会按自己捕获的路径写结果，
        # 写入前会比对路径，避免把上一段的结论记到新段上。
        self._health_result = ''
        self._health_cancel.set()
        self._health_cancel = threading.Event()
        self._health_thread = None
        self._deferred_size = None
        self._last_poll = 0.0

    def stop(self, timeout: float = 1.0) -> None:
        """取消后台坏流体检并短暂等待退出，避免 Windows 改名时被 ffmpeg 占住文件锁。"""
        self._health_cancel.set()
        th = self._health_thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=timeout)

    def poll(self, now: float = None) -> str:
        """检查一次。返回中断原因（字符串），无异常返回空串。

        命中时同步把 :attr:`last_kind` 置为 ``'health'`` / ``'resolution'``，
        调用方据此决定上报措辞（见 :class:`SegmentSwitch`）。
        """
        self.last_kind = ''
        if not self._path:
            return ''
        now = time.monotonic() if now is None else now
        if now - self._last_poll < RESOLUTION_POLL_INTERVAL:
            return ''
        self._last_poll = now

        reason = ''
        if self.enable_health:
            reason = self._check_health(now)
            if reason:
                self.last_kind = 'health'
        if not reason and self.enable_resolution:
            reason = self._check_resolution(now)
            if reason:
                self.last_kind = 'resolution'
        return reason

    # ── 分辨率 ────────────────────────────────────────────────────────────
    def _check_resolution(self, now: float) -> str:
        sizes = self._read_new_sps()
        if self._base_size is None:
            if not sizes:
                return ''
            # 第一个尺寸就是基准；同一批里剩下的仍然要比对（极少见，但别漏）
            self._base_size = sizes[0]
            sizes = sizes[1:]

        candidate = None
        # ⚠️ 2026-11-29：开录 300 秒内检测到的换档原来被"暂不切段"直接吞掉 ——
        #    SpsReader 已经把这个尺寸记进 _sizes（去重），过了 300 秒也不会再上报，
        #    于是这一段还是"一个文件里两种分辨率"，正是要防的事。
        #    现在把候选尺寸挂起（_deferred_size），到点后立刻切。
        if self._deferred_size is not None:
            candidate = self._deferred_size
        else:
            for size in sizes:
                if not self._same_tier(size, self._base_size):
                    candidate = size
                    break
        if candidate is None:
            return ''

        elapsed = now - self._started_at
        if elapsed < RESOLUTION_MIN_SEGMENT_SECONDS:
            if self._deferred_size is None:
                self.logger.info(
                    f'{self.taskname}: 检测到分辨率 {self._fmt(self._base_size)} → '
                    f'{self._fmt(candidate)}，本段仅 {elapsed:.0f} 秒，暂不切段'
                    f'（录满 {RESOLUTION_MIN_SEGMENT_SECONDS / 60:.0f} 分钟后再切）。')
            self._deferred_size = candidate
            return ''
        self._deferred_size = None
        return self._switch_reason(candidate, now)

    @staticmethod
    def _same_tier(a, b) -> bool:
        """两个尺寸是否属于同一档（差在裁剪抖动的量级内）。"""
        return (abs(a[0] - b[0]) <= RESOLUTION_TOLERANCE
                and abs(a[1] - b[1]) <= RESOLUTION_TOLERANCE)

    def _switch_reason(self, observed, now: float) -> str:
        elapsed = now - self._started_at
        # 「段太短」的情形已在 _check_resolution 里挂起处理，这里不再重复判断。
        recent = [t for t in self._switch_times if now - t < 3600]
        if len(recent) >= RESOLUTION_MAX_SWITCHES_PER_HOUR:
            self.logger.warning(
                f'{self.taskname}: 分辨率再次变化'
                f'（{self._fmt(self._base_size)} → {self._fmt(observed)}），'
                f'但一小时内已切段 {len(recent)} 次，本次不切。')
            return ''
        self._switch_times = recent + [now]
        return (f'{self.taskname}: 清晰度换档 {self._fmt(self._base_size)} → '
                f'{self._fmt(observed)}，换段重录（本段已录 {elapsed / 60:.0f} 分钟）')

    def _read_new_sps(self):
        try:
            size = os.path.getsize(self._path)
        except OSError:
            return []
        if size <= self._offset:
            return []
        want = min(RESOLUTION_READ_LIMIT, size - self._offset)
        try:
            with open(self._path, 'rb') as f:
                f.seek(self._offset)
                chunk = f.read(want)
        except OSError:
            return []
        if not chunk:
            return []
        self._offset += len(chunk)
        return self._reader.feed(chunk)

    @staticmethod
    def _fmt(size) -> str:
        return '%dx%d' % size if size else '?'

    # ── 坏流体检 ──────────────────────────────────────────────────────────
    def _check_health(self, now: float) -> str:
        # 后台线程已经给出结论 → 直接返回（只返回一次，上层立刻抛异常结束本段）
        if self._health_result:
            return self._health_result
        if self._health_thread is not None:
            return ''
        if self._health_done:
            return ''
        elapsed = now - self._started_at
        if elapsed < HEALTH_CHECK_AFTER_SECONDS:
            return ''
        # 同一段只发起一次；失败也不重试，避免坏流上反复起 ffmpeg
        self._health_done = True
        self._health_checked_at = now
        path = self._path
        # ⚠️ 2026-11-29：体检要同步解码 45 秒（超时上限 180 秒），放在主循环里
        #    会把 ffmpeg 输出消费整个卡住 —— 期间的 15 秒无输出判定就成了误伤源。
        #    改成后台线程，poll() 只查结果。
        cancel_ev = self._health_cancel
        self._health_thread = threading.Thread(
            target=self._probe_health_bg, args=(path, cancel_ev),
            name=f'guard-health-{self.taskname}', daemon=True)
        self._health_thread.start()
        return ''

    def _probe_health_bg(self, path: str, cancel_ev: threading.Event | None = None) -> None:
        try:
            bad, detail = self._probe_health(path, cancel_ev=cancel_ev)
            if bad and path == self._path and (cancel_ev is None or not cancel_ev.is_set()):
                self._health_result = (
                    f'{self.taskname}: 录制流解码异常（{detail}），'
                    f'疑似拿到无效流，结束本段重试。')
        except Exception as e:                                   # noqa: BLE001
            self.logger.debug(f'{self.taskname}: 后台体检异常（忽略）：{e}')
        finally:
            if self._health_thread is threading.current_thread():
                self._health_thread = None

    def _probe_health(self, path: str, cancel_ev: threading.Event | None = None):
        """解码文件头部若干秒，返回 (是否损坏, 描述)。"""
        stats = probe_decode_errors(self.ffmpeg, path,
                                    seconds=HEALTH_SAMPLE_SECONDS,
                                    timeout=HEALTH_TIMEOUT_SECONDS,
                                    cancel_event=cancel_ev)
        if stats.get('timed_out'):
            # 推不动更可能是机器忙（渲染 / 别的分段在跑），不据此切段
            self.logger.warning(f'{self.taskname}: 录制流体检超时，跳过。')
            return False, 'timeout'
        if stats.get('error'):
            self.logger.debug(f"{self.taskname}: 录制流体检失败 {stats['error']}")
            return False, ''
        if is_bad(stats, HEALTH_BAD_MB_ERRORS, HEALTH_BAD_CONCEAL_MACROBLOCKS):
            return True, f'{HEALTH_SAMPLE_SECONDS} 秒内{describe(stats)}'
        if stats['mb_errors'] or stats['concealed']:
            self.logger.debug(
                f'{self.taskname}: 录制流体检通过（{describe(stats)}）。')
        return False, ''
