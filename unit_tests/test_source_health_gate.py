"""渲染前源视频体检（``dmrender._probe_source_health`` / ``mediahealth``）的测试。

背景（2026-12-23 线上，城堡为爱守着秘密 19:56）：
    分段取样用 ``ffmpeg -ss`` 跳到中段/末尾再解码 30 秒；该 TS 有多处回跳的时间戳
    （解码时 539 条 non-monotonically-increasing-dts 警告），seek 落错位置 → 误报
    "末尾宏块错误 23 次，累计掩盖 0 个宏块"，整段 46 分钟被跳过渲染并标 failed。
    实测从头顺序解码全片：只有 1.4 秒里 21 次宏块错误、0 掩盖，其余零错误。

修复：取样判坏不直接判死，用整片顺序解码复核（``probe_full_decode_errors`` +
``is_bad_full``）；全片累计也坏（≥60 次宏块错误或掩盖 ≥3 帧）才判失败。
"""
from __future__ import annotations

import logging
import os
import tempfile
import unittest
from unittest import mock

from unit_tests.support import DMRTestCase

CLEAN = {'mb_errors': 0, 'concealed': 0, 'conceal_ratio': 0.0, 'lines': 0,
         'timed_out': False, 'error': ''}


def _stats(mb=0, concealed=0, **kw):
    d = dict(CLEAN)
    d.update({'mb_errors': mb, 'concealed': concealed})
    d.update(kw)
    return d


class _ProbeHarness(DMRTestCase):
    """搭一个只差 ``_probe_source_health`` 的 DmRender 替身。"""

    def setUp(self):
        super().setUp()
        from DMR.Render import dmrender

        self.mod = dmrender
        self.renderer = dmrender.DmRender.__new__(dmrender.DmRender)
        self.renderer.ffmpeg = 'ffmpeg'
        self.renderer.logger = logging.getLogger('test.dmr.health')
        self.renderer.advanced_render_args = {'source_health_check': True}
        self.renderer._source_health_check_fallback = True
        self.renderer._health_cache = {}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.video = os.path.join(self.tmp.name, 'src.ts')
        with open(self.video, 'wb') as f:
            f.write(b'x' * 1024)
        self.probe_calls = []
        self.full_calls = []

    def patch_probes(self, *, head=None, mid=None, tail=None, full=None, duration=2700.0):
        """按 seek 值分发假结果；记录调用次数。"""
        head = head if head is not None else CLEAN
        mid = mid if mid is not None else CLEAN
        tail = tail if tail is not None else CLEAN
        full = full if full is not None else CLEAN

        def fake_probe(ffmpeg, path, seconds=45, timeout=180, seek=0.0, **kwargs):
            self.probe_calls.append(seek)
            if not seek:
                return head
            if abs(seek - duration * 0.5) < 1e-6:
                return mid
            return tail

        def fake_full(ffmpeg, path, timeout=300):
            self.full_calls.append(timeout)
            return full

        p1 = mock.patch.object(self.mod, 'probe_decode_errors', fake_probe)
        p2 = mock.patch.object(self.mod, 'probe_full_decode_errors', fake_full)
        p3 = mock.patch.object(self.mod.FFprobe, 'get_duration',
                               staticmethod(lambda v: duration))
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)


class ProbeSourceHealthTestCase(_ProbeHarness):
    def test_clean_samples_pass_without_full_decode(self):
        self.patch_probes()
        ok, detail = self.renderer._probe_source_health(self.video)
        self.assertTrue(ok)
        self.assertEqual(detail, '')
        self.assertEqual(self.full_calls, [])
        self.assertEqual(len(self.probe_calls), 3)       # head + mid + tail

    def test_head_bad_blocks_without_full_decode(self):
        self.patch_probes(head=_stats(mb=20))
        ok, detail = self.renderer._probe_source_health(self.video)
        self.assertFalse(ok)
        self.assertIn('开头 40 秒', detail)
        self.assertEqual(self.full_calls, [])

    def test_tail_seek_false_positive_overridden_by_full_decode(self):
        """线上场景：末尾取样报 23 次宏块错误，整片顺序解码只有 21 次 / 0 掩盖 → 放行。"""
        self.patch_probes(tail=_stats(mb=23), full=_stats(mb=21))
        with self.assertLogs('test.dmr.health', level='INFO') as cm:
            ok, detail = self.renderer._probe_source_health(self.video)
        self.assertTrue(ok)
        self.assertEqual(detail, '')
        self.assertEqual(len(self.full_calls), 1)
        joined = '\n'.join(cm.output)
        self.assertIn('末尾宏块错误 23 次', joined)
        self.assertIn('假阳性', joined)

    def test_mid_seek_false_positive_overridden_by_full_decode(self):
        self.patch_probes(mid=_stats(concealed=30000), full=_stats(mb=0))
        ok, detail = self.renderer._probe_source_health(self.video)
        self.assertTrue(ok)
        self.assertEqual(len(self.full_calls), 1)

    def test_full_decode_bad_still_blocks(self):
        self.patch_probes(tail=_stats(mb=23), full=_stats(mb=500))
        ok, detail = self.renderer._probe_source_health(self.video)
        self.assertFalse(ok)
        self.assertIn('全片顺序解码', detail)
        self.assertIn('500', detail)
        self.assertIn('末尾', detail)

    def test_full_decode_concealed_blocks(self):
        self.patch_probes(mid=_stats(concealed=30000), full=_stats(concealed=30000))
        ok, detail = self.renderer._probe_source_health(self.video)
        self.assertFalse(ok)
        self.assertIn('全片顺序解码', detail)

    def test_full_decode_timeout_not_condemned(self):
        self.patch_probes(tail=_stats(mb=23),
                          full=_stats(timed_out=True, error='timeout', mb=999))
        with self.assertLogs('test.dmr.health', level='WARNING') as cm:
            ok, detail = self.renderer._probe_source_health(self.video)
        self.assertTrue(ok)
        self.assertIn('超时', '\n'.join(cm.output))

    def test_full_decode_error_falls_back_to_sample_verdict(self):
        self.patch_probes(tail=_stats(mb=23), full=_stats(error='boom'))
        with self.assertLogs('test.dmr.health', level='WARNING') as cm:
            ok, detail = self.renderer._probe_source_health(self.video)
        self.assertFalse(ok)
        self.assertIn('末尾', detail)
        self.assertIn('boom', '\n'.join(cm.output))

    def test_short_file_skips_mid_and_tail(self):
        self.patch_probes(duration=100.0, mid=_stats(mb=99), tail=_stats(mb=99))
        ok, detail = self.renderer._probe_source_health(self.video)
        self.assertTrue(ok)
        self.assertEqual(len(self.probe_calls), 1)       # 只有 head


class SourceHealthGateTestCase(_ProbeHarness):
    def test_gate_raises_with_full_decode_detail(self):
        self.patch_probes(tail=_stats(mb=23), full=_stats(mb=500))
        with self.assertRaises(RuntimeError) as ctx:
            self.renderer._source_health_gate(self.video)
        msg = str(ctx.exception)
        self.assertIn('源视频解码异常，跳过渲染', msg)
        self.assertIn('全片顺序解码', msg)

    def test_gate_passes_and_caches(self):
        self.patch_probes(tail=_stats(mb=23), full=_stats(mb=21))
        with self.assertLogs('test.dmr.health', level='INFO'):
            self.renderer._source_health_gate(self.video)
        n = len(self.probe_calls)
        # 第二次命中缓存，不再探测
        self.renderer._source_health_gate(self.video)
        self.assertEqual(len(self.probe_calls), n)

    def test_gate_disabled_by_flag(self):
        self.renderer.advanced_render_args = {'source_health_check': False}
        self.patch_probes(head=_stats(mb=999))
        self.renderer._source_health_gate(self.video)
        self.assertEqual(self.probe_calls, [])


class MediaHealthFullTestCase(DMRTestCase):
    def test_is_bad_full_thresholds(self):
        from DMR.utils.mediahealth import FULL_MB_ERRORS, is_bad_full

        self.assertEqual(FULL_MB_ERRORS, 60)
        self.assertFalse(is_bad_full(_stats(mb=59)))
        self.assertTrue(is_bad_full(_stats(mb=60)))
        self.assertTrue(is_bad_full(_stats(concealed=24480)))
        self.assertFalse(is_bad_full(_stats(concealed=24479)))
        self.assertFalse(is_bad_full(_stats(mb=9999, timed_out=True)))

    def test_probe_full_parses_stderr(self):
        import io
        from DMR.utils import mediahealth

        err = ('[h264 @ 0x1] error while decoding MB 3 0, bytestream 10\n'
               '[h264 @ 0x1] error while decoding MB 4 0, bytestream 20\n'
               '[h264 @ 0x1] error while decoding MB 5 0, bytestream 30\n'
               '[h264 @ 0x1] concealing 120 DC, 120 AC, 20 MV errors in P frame\n')
        fake_proc = mock.Mock(stderr=io.StringIO(err), returncode=0)
        fake_proc.wait.return_value = 0
        with mock.patch.object(mediahealth.subprocess, 'Popen', return_value=fake_proc) as popen:
            st = mediahealth.probe_full_decode_errors('ffmpeg', 'a.ts')
        self.assertEqual(st['mb_errors'], 3)
        self.assertEqual(st['concealed'], 120)
        self.assertFalse(st['timed_out'])
        self.assertEqual(st['error'], '')
        cmd = popen.call_args[0][0]
        self.assertNotIn('-ss', cmd)                    # 复核必须顺序解码，不能带 seek

    def test_probe_full_timeout(self):
        import time
        from DMR.utils import mediahealth

        class BlockingStderr:
            def __iter__(self):
                return self

            def __next__(self):
                time.sleep(0.2)
                raise StopIteration

            def close(self):
                pass

        fake_proc = mock.Mock(stderr=BlockingStderr(), returncode=-9)
        fake_proc.wait.return_value = -9
        with mock.patch.object(mediahealth.subprocess, 'Popen', return_value=fake_proc):
            st = mediahealth.probe_full_decode_errors('ffmpeg', 'a.ts', timeout=0.05)
        self.assertTrue(st['timed_out'])
        self.assertEqual(st['error'], 'timeout')

    def test_probe_full_missing_args(self):
        from DMR.utils import mediahealth

        st = mediahealth.probe_full_decode_errors('', 'a.ts')
        self.assertEqual(st['error'], 'no ffmpeg/path')
