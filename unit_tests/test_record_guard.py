# -*- coding: utf-8 -*-
"""录制期守护（分辨率切换 / 坏流）与渲染端尺寸统一的回归测试。

背景（2026-11-28）
------------------
1. 抖音流中途换清晰度档：实测 24 个分段里 3 个存在段内切换
   （1088x1920 ↔ 720x1280 ↔ 544x768）。渲染时 ``-noautoscale`` 让编码器按首帧
   尺寸初始化，后面尺寸不同的帧：
     * libx264 直接崩 —— ``Input picture width (1088) is greater than stride (768)``
     * hevc_qsv 不报错，猜错位置就写成"画中画/接缝"
2. 坏流（vvu 11-27 17:08）：取流重试"成功"但拿到整段 93% 宏块无效的流，
   录满一个分段才失败。

这些用例锁住三件事：
  * SPS 增量解析能认出真实抖音码流（nal_ref_idc=1，头字节是 0x27 不是 0x67）
  * 守护器只在"段够长且没有切太频繁"时才切段，绝不因抖动产生碎片
  * 渲染参数的尺寸统一不能退回到 ``-noautoscale``
"""
from __future__ import annotations

import base64
import os
import shutil
import tempfile
import unittest
from unittest import mock

from DMR.Downloader import resguard
from DMR.Downloader.resguard import RecordGuard, SegmentSwitch
from DMR.utils.tssps import SpsReader, parse_sps_width_height

from unit_tests.support import DMRTestCase

# 从「我真不吃土豆 11-27 23:36」的真实分段里截出来的 SPS（1088x1920）
_REAL_SPS = base64.b64decode('Z2QAKKzRAEQDxpqBAQEgAAADACAAAPoBtBAIEJAA')


def _ts_packet(payload: bytes, pid: int = 0x100, pusi: bool = True,
               cc: int = 0) -> bytes:
    """拼一个最简 TS 包（无适配字段，载荷不足 184 字节用 0xFF 填）。"""
    header = bytes([
        0x47,
        (0x40 if pusi else 0x00) | ((pid >> 8) & 0x1F),
        pid & 0xFF,
        0x10 | (cc & 0x0F),
    ])
    body = payload[:184]
    return header + body + b'\xFF' * (184 - len(body))


def _video_pes_packets(spa_nal: bytes = _REAL_SPS, pid: int = 0x100):
    """一段合法的视频 PES 起始包：PES 头 + SPS + PPS 起始码。"""
    payload = (b'\x00\x00\x01\xE0' + b'\x00\x00\x80\x80\x05' + b'\x21\x00\x01\x00\x01'
               + b'\x00\x00\x00\x01' + spa_nal
               + b'\x00\x00\x00\x01\x28' + b'\x84\x00\x00\x00')
    return _ts_packet(payload, pid=pid, pusi=True)


class TestSpsParsing(DMRTestCase):

    def test_real_douyin_sps(self) -> None:
        """真实样本：SPS 头是 0x27（nal_ref_idc=1），必须能解出 1088x1920。"""
        self.assertEqual(_REAL_SPS[0] & 0x1F, 7)
        self.assertEqual(parse_sps_width_height(_REAL_SPS), (1088, 1920))

    def test_garbage_returns_none(self) -> None:
        self.assertIsNone(parse_sps_width_height(b'\x27'))
        self.assertIsNone(parse_sps_width_height(b'\x27\x64\x00'))
        self.assertIsNone(parse_sps_width_height(b''))

    def test_truncated_sps_returns_none(self) -> None:
        """截断的 SPS 不能抛异常、也不能瞎猜尺寸。"""
        self.assertIsNone(parse_sps_width_height(_REAL_SPS[:6]))


class TestSpsReader(DMRTestCase):

    def test_single_feed(self) -> None:
        reader = SpsReader()
        self.assertEqual(reader.feed(_video_pes_packets()), [(1088, 1920)])

    def test_split_across_feeds(self) -> None:
        """包被切成两半喂进来（录制中每 10 秒读一次增量就是这样）。"""
        data = _video_pes_packets()
        reader = SpsReader()
        self.assertEqual(reader.feed(data[:100]), [])
        self.assertEqual(reader.feed(data[100:]), [(1088, 1920)])

    def test_dedup_repeated_sps(self) -> None:
        """同一个分辨率反复出现只报一次。"""
        reader = SpsReader()
        reader.feed(_video_pes_packets())
        self.assertEqual(reader.feed(_video_pes_packets()), [])
        self.assertEqual(reader.sizes, [(1088, 1920)])

    def test_non_video_pid_ignored(self) -> None:
        """音频 PES（stream_id 0xC0）不该被当成视频流。"""
        payload = b'\x00\x00\x01\xC0' + b'\x00' * 40 + b'\x00\x00\x00\x01\x27'
        reader = SpsReader()
        self.assertEqual(reader.feed(_ts_packet(payload, pid=0x101)), [])

    def test_garbage_does_not_raise(self) -> None:
        reader = SpsReader()
        self.assertEqual(reader.feed(os.urandom(4096)), [])

    def test_resync_after_losing_alignment(self) -> None:
        """字节被插/丢导致 188 格网错位后，必须能自己重新对齐。

        原来只写 ``if buf[base] != 0x47: continue``：一旦错位，后续**所有**包
        都被跳过，这一整段永远"检测不到分辨率"（换档守护等于失效）。
        """
        data = _video_pes_packets()
        reader = SpsReader()
        # 前面塞 5 个垃圾字节，模拟文件被截断后续写导致的对齐丢失
        reader.feed(b'\xde\xad\xbe\xef\x99' + data)
        self.assertIn((1088, 1920), reader.sizes)

    def test_emulation_prevention_bytes_are_stripped(self) -> None:
        """SPS 里的 00 00 03 是防竞争字节，读之前必须去掉（按 RBSP 解析）。"""
        from DMR.utils.tssps import _strip_epb
        self.assertEqual(_strip_epb(b'\x00\x00\x03\x01\xff'), b'\x00\x00\x01\xff')
        self.assertEqual(_strip_epb(b'\x00\x00\x03\x00\x00\x03\x02'),
                         b'\x00\x00\x00\x00\x02')


class _GuardBase(DMRTestCase):

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix='dmr_guard_')
        self.path = os.path.join(self.tmp, 'seg.ts')
        # 关掉"坏流体检"，这些用例只测分辨率
        self.guard = RecordGuard(taskname='t', ffmpeg=None,
                                 enable_health=False, enable_resolution=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _append(self, data: bytes) -> None:
        with open(self.path, 'ab') as f:
            f.write(data)

    def _feed_size(self, w: int, h: int) -> None:
        """追加一个不同分辨率的 SPS（用改动的 SPS 模拟换档）。

        真实换档会带新的 SPS；这里直接把同一个 SPS 的宽高字段改掉不可行，
        所以用一个已知的另一组字节：720x1280 的 SPS。
        """
        self._append(_OTHER_RES_PACKETS)


# 同一段码流里切档后的 720x1280 SPS（真实样本）
_OTHER_SPS = base64.b64decode('Z2QAH6zRALQKGmoEBASAAAADAIAAA+gG0EAgQkAA')
_OTHER_RES_PACKETS = _ts_packet(
    b'\x00\x00\x01\xE0' + b'\x00\x00\x80\x80\x05' + b'\x21\x00\x01\x00\x01'
    + b'\x00\x00\x00\x01' + _OTHER_SPS
    + b'\x00\x00\x00\x01\x28' + b'\x84\x00\x00\x00')


class TestRecordGuardResolution(_GuardBase):

    def test_detects_resolution_switch(self) -> None:
        self._append(_video_pes_packets())
        start = 1000.0
        self.guard.on_segment(self.path, started_at=start)
        self.assertEqual(self.guard.poll(now=start + 10), '')      # 建立基准
        self._feed_size(720, 1280)
        reason = self.guard.poll(now=start + 400)                 # 已录 400 秒
        self.assertIn('清晰度换档', reason)
        self.assertIn('1088x1920', reason)
        self.assertEqual(self.guard.last_kind, 'resolution')

    def test_same_tier_tolerates_crop_dithering(self) -> None:
        """差一个宏块以内算同一档 —— 1088x1920 ↔ 1080x1920 是裁剪标志抖动。

        2026-11-28 实测：抖音推同一路 1080p 竖屏时，SPS 偶尔带/不带裁剪信息，
        报出来的尺寸在 1088x1920 与 1080x1920 之间来回跳。按"不等就切"会让
        一晚白切 4 次。
        """
        same = RecordGuard._same_tier
        self.assertTrue(same((1088, 1920), (1080, 1920)))      # 8px
        self.assertTrue(same((720, 1270), (720, 1280)))        # 10px
        self.assertTrue(same((1088, 1920), (1088, 1920)))
        self.assertFalse(same((1088, 1920), (720, 1280)))      # 真降档
        self.assertFalse(same((1088, 1920), (544, 768)))

    def test_segment_switch_is_a_runtime_error(self) -> None:
        """上层重连逻辑 catch 的是 RuntimeError，切段异常必须兼容。"""
        self.assertTrue(issubclass(SegmentSwitch, RuntimeError))

    def test_short_segment_is_not_switched(self) -> None:
        """段太短就换档 → 不切，避免平台抖动产生碎片。"""
        self._append(_video_pes_packets())
        start = 1000.0
        self.guard.on_segment(self.path, started_at=start)
        self.guard.poll(now=start + 10)
        self._feed_size(720, 1280)
        with self.assertLogs(resguard.logger, level='INFO') as logs:
            reason = self.guard.poll(now=start + 30)
        self.assertEqual(reason, '')
        self.assertTrue(any('暂不切段' in line for line in logs.output))

    def test_short_segment_switch_is_deferred_not_lost(self) -> None:
        """300 秒内检测到的换档要挂起，到点后必须切 —— 不能被吞掉。

        SpsReader 会去重：这个尺寸一旦进过 _sizes，后续 feed() 不再上报。
        原来「暂不切段」直接 return，于是录满 300 秒也不会再切，
        这一段还是"一个文件里两种分辨率"，正是要防的事故。
        """
        self._append(_video_pes_packets())
        start = 1000.0
        self.guard.on_segment(self.path, started_at=start)
        self.guard.poll(now=start + 10)
        self._feed_size(720, 1280)
        self.assertEqual(self.guard.poll(now=start + 30), '')     # 挂起
        self.assertEqual(self.guard._deferred_size, (720, 1280))
        reason = self.guard.poll(now=start + 400)                 # 已过 300 秒
        self.assertIn('清晰度换档', reason)
        self.assertIn('720x1280', reason)
        self.assertIsNone(self.guard._deferred_size)

    def test_rate_limited_after_many_switches(self) -> None:
        """一小时内切太多次就不再切（交给渲染端统一尺寸兜底）。"""
        start = 1000.0
        self.guard.on_segment(self.path, started_at=start)
        self._append(_video_pes_packets())
        self.guard.poll(now=start + 10)

        self.guard._switch_times = [start + i for i in range(
            resguard.RESOLUTION_MAX_SWITCHES_PER_HOUR)]
        self._feed_size(720, 1280)
        with self.assertLogs(resguard.logger, level='WARNING') as logs:
            reason = self.guard.poll(now=start + 600)
        self.assertEqual(reason, '')
        self.assertTrue(any('已切段' in line for line in logs.output))

    def test_missing_file_is_silent(self) -> None:
        self.guard.on_segment(os.path.join(self.tmp, 'nope.ts'), started_at=1.0)
        self.assertEqual(self.guard.poll(now=100.0), '')

    def test_poll_interval_throttles_reads(self) -> None:
        self._append(_video_pes_packets())
        self.guard.on_segment(self.path, started_at=0.0)
        self.guard.poll(now=100.0)
        with mock.patch.object(self.guard, '_read_new_sps') as read:
            self.guard.poll(now=101.0)          # 距上次不到 10 秒
        read.assert_not_called()


class TestRecordGuardHealth(DMRTestCase):

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix='dmr_health_')
        self.path = os.path.join(self.tmp, 'seg.ts')
        with open(self.path, 'wb') as f:
            f.write(b'\0' * 4096)
        self.guard = RecordGuard(taskname='t', ffmpeg='ffmpeg-stub',
                                 enable_health=True, enable_resolution=False)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _poll_settled(self, now):
        """第一次 poll 只发起后台体检，等线程结束后再 poll 拿结论。

        2026-11-29：体检从同步改成后台线程（同步解码 45 秒会把 ffmpeg 输出
        消费整个卡住，15 秒无输出判定就会误伤），所以结论要下一轮 poll 才可见。
        """
        first = self.guard.poll(now=now)
        thread = self.guard._health_thread
        if thread is not None:
            thread.join(timeout=5)
        # 跳过 poll 的 10 秒节流
        return first or self.guard.poll(
            now=now + resguard.RESOLUTION_POLL_INTERVAL + 1)

    def test_bad_stream_triggers_interrupt(self) -> None:
        bad = {'mb_errors': 292, 'concealed': 762000, 'lines': 300,
               'timed_out': False, 'error': ''}
        with mock.patch.object(resguard, 'probe_decode_errors', return_value=bad):
            self.guard.on_segment(self.path, started_at=0.0)
            reason = self._poll_settled(
                now=resguard.HEALTH_CHECK_AFTER_SECONDS + 1)
        self.assertIn('解码异常', reason)
        self.assertIn('292', reason)
        self.assertEqual(self.guard.last_kind, 'health')

    def test_good_stream_passes(self) -> None:
        good = {'mb_errors': 0, 'concealed': 0, 'lines': 0,
                'timed_out': False, 'error': ''}
        with mock.patch.object(resguard, 'probe_decode_errors', return_value=good):
            self.guard.on_segment(self.path, started_at=0.0)
            self.assertEqual(
                self._poll_settled(now=resguard.HEALTH_CHECK_AFTER_SECONDS + 1),
                '')

    def test_health_runs_only_once_per_segment(self) -> None:
        good = {'mb_errors': 0, 'concealed': 0, 'lines': 0,
                'timed_out': False, 'error': ''}
        with mock.patch.object(resguard, 'probe_decode_errors',
                               return_value=good) as probe:
            self.guard.on_segment(self.path, started_at=0.0)
            now = resguard.HEALTH_CHECK_AFTER_SECONDS + 1
            self.guard.poll(now=now)
            if self.guard._health_thread is not None:
                self.guard._health_thread.join(timeout=5)
            self.guard.poll(now=now + 60)
            self.guard.poll(now=now + 120)
        self.assertEqual(probe.call_count, 1)

    def test_timeout_does_not_kill_recording(self) -> None:
        """体检超时更可能是机器忙（在渲染），不能据此切段。"""
        to = {'mb_errors': 0, 'concealed': 0, 'lines': 0,
              'timed_out': True, 'error': 'timeout'}
        with mock.patch.object(resguard, 'probe_decode_errors', return_value=to):
            self.guard.on_segment(self.path, started_at=0.0)
            self.assertEqual(
                self._poll_settled(now=resguard.HEALTH_CHECK_AFTER_SECONDS + 1),
                '')


class TestRenderScaleArgs(DMRTestCase):
    """渲染参数：output_resize 为空时必须显式统一到首帧尺寸。"""

    def setUp(self) -> None:
        from DMR.Render.dmrender import DmRender
        self.render = DmRender(
            hwaccel_args=[], vencoder='hevc_qsv', vencoder_args=[],
            aencoder='libopus', aencoder_args=[],
            output_resize='', fallback_vencoder='libx265',
            fallback_vencoder_args=[], hw_retry=0, hw_retry_delay=0,
            gop_multiplier=None,
        )
        self.render.advanced_render_args = {}

    def _args(self, resolution):
        with mock.patch.object(self.render, 'ffmpeg', 'ffmpeg'), \
                mock.patch('DMR.Render.dmrender.FFprobe.get_resolution',
                           return_value=resolution), \
                mock.patch.object(self.render, '_build_gop_args', return_value=[]):
            captured = {}

            def fake_call(args):
                captured['args'] = args
                return True, 'ok'

            with mock.patch.object(self.render.raw_ffmpeg, 'call_ffmpeg',
                                   side_effect=fake_call):
                self.render.render_helper('in.ts', 'a.ass', 'out.mp4')
        return captured['args']

    def test_uses_first_frame_size(self) -> None:
        args = self._args((1088, 1920))
        self.assertIn('-s', args)
        self.assertIn('1088x1920', args)
        self.assertNotIn('-noautoscale', args,
                         '显式统一尺寸后不能再带 -noautoscale，否则尺寸又跳了')

    def test_probe_failure_falls_back(self) -> None:
        """探测不到分辨率时退回旧行为：宁可不变，也不要把竖屏强缩成横屏。"""
        args = self._args((0, 0))
        self.assertIn('-noautoscale', args)
        self.assertNotIn('-s', args)

    def test_output_resize_still_wins(self) -> None:
        self.render.output_resize = '1920x1080'
        args = self._args((1088, 1920))
        self.assertIn('1920x1080', args)


class TestSourceHealthGate(DMRTestCase):

    def setUp(self) -> None:
        from DMR.Render.dmrender import DmRender
        self.render = DmRender(
            hwaccel_args=[], vencoder='hevc_qsv', vencoder_args=[],
            aencoder='libopus', aencoder_args=[],
            output_resize='', fallback_vencoder='libx265',
            fallback_vencoder_args=[], hw_retry=0, hw_retry_delay=0,
            gop_multiplier=None,
        )
        self.render.advanced_render_args = {}
        self.render.ffmpeg = 'ffmpeg-stub'
        self.tmp = tempfile.mkdtemp(prefix='dmr_gate_')
        self.src = os.path.join(self.tmp, 'a.ts')
        with open(self.src, 'wb') as f:
            f.write(b'\0' * 1024)
        DmRender._health_cache.clear()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)
        from DMR.Render.dmrender import DmRender
        DmRender._health_cache.clear()

    def test_bad_source_raises(self) -> None:
        bad = {'mb_errors': 292, 'concealed': 762000, 'lines': 300,
               'timed_out': False, 'error': ''}
        with mock.patch('DMR.Render.dmrender.probe_decode_errors', return_value=bad):
            with self.assertRaises(RuntimeError) as ctx:
                self.render._source_health_gate(self.src)
        self.assertIn('解码异常', str(ctx.exception))

    def test_good_source_passes(self) -> None:
        good = {'mb_errors': 0, 'concealed': 0, 'lines': 0,
                'timed_out': False, 'error': ''}
        with mock.patch('DMR.Render.dmrender.probe_decode_errors', return_value=good), \
                mock.patch('DMR.Render.dmrender.FFprobe.get_media_duration',
                           return_value=0):
            self.render._source_health_gate(self.src)

    def test_result_is_cached_by_size_and_mtime(self) -> None:
        """同一次运行里同一个源会被渲染两次（弹幕版 / 转码），只解一次。"""
        good = {'mb_errors': 0, 'concealed': 0, 'lines': 0,
                'timed_out': False, 'error': ''}
        with mock.patch('DMR.Render.dmrender.probe_decode_errors',
                        return_value=good) as probe, \
                mock.patch('DMR.Render.dmrender.FFprobe.get_media_duration',
                           return_value=0):
            self.render._source_health_gate(self.src)
            self.render._source_health_gate(self.src)
        self.assertEqual(probe.call_count, 1)

    def test_disabled_skips_probe(self) -> None:
        self.render.advanced_render_args = {'source_health_check': False}
        with mock.patch('DMR.Render.dmrender.probe_decode_errors') as probe:
            self.render._source_health_gate(self.src)
        probe.assert_not_called()

    def test_tail_corruption_rejected(self) -> None:
        """只有尾部坏（断流残片）也要拦住 —— 实测鱼子 11-27 23:47 就是这样。"""
        good = {'mb_errors': 0, 'concealed': 0, 'lines': 0,
                'timed_out': False, 'error': ''}
        bad = {'mb_errors': 60, 'concealed': 30000, 'lines': 40,
               'timed_out': False, 'error': ''}

        def fake_probe(ffmpeg, path, seconds=45, timeout=180, seek=0.0):
            return bad if seek > 3000 else good

        with mock.patch('DMR.Render.dmrender.probe_decode_errors',
                        side_effect=fake_probe), \
                mock.patch('DMR.Render.dmrender.FFprobe.get_media_duration',
                           return_value=3600):
            with self.assertRaises(RuntimeError) as ctx:
                self.render._source_health_gate(self.src)
        self.assertIn('末尾', str(ctx.exception))

    def test_mid_corruption_rejected(self) -> None:
        good = {'mb_errors': 0, 'concealed': 0, 'lines': 0,
                'timed_out': False, 'error': ''}
        bad = {'mb_errors': 60, 'concealed': 30000, 'lines': 40,
               'timed_out': False, 'error': ''}

        def fake_probe(ffmpeg, path, seconds=45, timeout=180, seek=0.0):
            return bad if 100 < seek < 3000 else good

        with mock.patch('DMR.Render.dmrender.probe_decode_errors',
                        side_effect=fake_probe), \
                mock.patch('DMR.Render.dmrender.FFprobe.get_media_duration',
                           return_value=3600):
            with self.assertRaises(RuntimeError) as ctx:
                self.render._source_health_gate(self.src)
        self.assertIn('中段', str(ctx.exception))

    def test_unknown_error_does_not_block(self) -> None:
        """体检本身失败（比如 ffmpeg 不存在）不能拦掉正常渲染。"""
        err = {'mb_errors': 0, 'concealed': 0, 'lines': 0,
               'timed_out': False, 'error': 'no ffmpeg/path'}
        with mock.patch('DMR.Render.dmrender.probe_decode_errors', return_value=err):
            self.render._source_health_gate(self.src)


if __name__ == '__main__':
    unittest.main()
