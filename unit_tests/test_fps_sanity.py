"""帧率可信性校验 —— 回归测试（2026-12-09）。

背景（生产实测，抖音 TS 分段）：
    ffmpeg 扫完没有逐包时长的 TS 后，会丢掉按时间戳量出来的真实帧率
    （22fps），改用 SPS 里声明的 ``time_scale/num_units_in_tick = 2000/1``；
    而同一份 SPS 又写着 ``fixed_frame_rate_flag=0``（变帧率），所以 2000
    这个数值**本身没有意义**。

    ``FFprobe.get_fps`` 旧实现无条件优先 ``r_frame_rate``，把这个 2000
    原样返回，于是在两处造成实际损失：

    1. ``DmRender._build_gop_args`` 算出 ``-g 8000``。
       24fps 素材下等于 333 秒一个关键帧 —— 实测 12-07 鱼子 21:07 那一段
       全片只有 12 个关键帧，拖动进度条几乎无法定位。
    2. ``DmRender.render_one`` 里「补 -r 修帧率」的兜底逻辑用
       ``get_fps`` 取修正值 —— 取的正是那个坏的 2000，
       于是 ``-r 2000`` 必然再次被 QSV 拒绝，白等两轮 60 秒后降级软编。
       历史 21 次触发，无一次救回硬件。

修法：
    * ``get_fps`` 增加 ``FPS_SANE_MIN/MAX`` 可信区间（0.1 ~ 240），
      只有 ``r_frame_rate`` 超出区间时才改用 ``avg_frame_rate``；
    * 新增 ``strict=True``：拿不到可信值就返回 0，绝不返回垃圾值，
      供「补 -r」这种容错要求极高的场景使用；
    * ``_build_gop_args`` 增加 ``GOP_MAX_SECONDS`` 收敛，无论帧率怎么错，
      关键帧间隔都不会超过 30 秒。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from DMR.utils.ffprobe import FFprobe
from DMR.Render.dmrender import DmRender, GOP_MAX_SECONDS


class TestParseRate(unittest.TestCase):
    """``_parse_rate`` 负责把 ffprobe 的字符串切成 float。"""

    def test_normal_fraction(self) -> None:
        self.assertAlmostEqual(FFprobe._parse_rate('30000/1001'), 29.970, places=3)

    def test_integer_string(self) -> None:
        self.assertEqual(FFprobe._parse_rate('25'), 25.0)

    def test_zero_denominator(self) -> None:
        for bad in ('0/0', '0', 'N/A', '', None, '1/0'):
            self.assertEqual(FFprobe._parse_rate(bad), 0.0, f'{bad!r} 应解析为 0')

    def test_non_finite(self) -> None:
        # ffprobe 偶尔给出 inf/nan，必须挡掉，否则会污染后续计算
        self.assertEqual(FFprobe._parse_rate('inf'), 0.0)
        self.assertEqual(FFprobe._parse_rate('nan'), 0.0)

    def test_garbage_text(self) -> None:
        self.assertEqual(FFprobe._parse_rate('abc'), 0.0)


class TestSaneFps(unittest.TestCase):
    """可信区间判定。"""

    def test_accepts_realistic_rates(self) -> None:
        for fps in (1, 15, 19.75, 22, 24, 29.97, 30, 60, 120, 240):
            self.assertTrue(FFprobe._is_sane_fps(float(fps)), f'{fps} 应被接受')

    def test_rejects_sps_garbage(self) -> None:
        for fps in (0, -1, 0.05, 300, 2000, 10000):
            self.assertFalse(FFprobe._is_sane_fps(float(fps)), f'{fps} 应被拒绝')

    def test_rejects_none(self) -> None:
        self.assertFalse(FFprobe._is_sane_fps(None))


class _FakeProbe(FFprobe):
    """让 ``run_ffprobe`` 返回可控的 streams[0]。"""

    _stream: dict = {}

    @classmethod
    def run_ffprobe(cls, fpath, timeout: float = 60):
        return {'streams': [dict(cls._stream)]}


class TestGetFpsSelection(unittest.TestCase):
    """核心：``get_fps`` 不能把 2000fps 这种垃圾值放出去。"""

    def _fps(self, **stream):
        _FakeProbe._stream = stream
        return _FakeProbe.get_fps('dummy.ts')

    def test_prefers_r_frame_rate_when_sane(self) -> None:
        # 两个都合理时仍用 r（VFR 下 avg 会被时长摊薄，r 更准）
        self.assertEqual(self._fps(r_frame_rate='22/1', avg_frame_rate='19/1'), 22.0)

    def test_falls_back_to_avg_when_r_is_garbage(self) -> None:
        # ⭐ 本次修复的核心场景：SPS 声明 2000，真实 22
        self.assertEqual(self._fps(r_frame_rate='2000/1', avg_frame_rate='22/1'), 22.0)

    def test_falls_back_to_avg_when_r_is_zero(self) -> None:
        self.assertEqual(self._fps(r_frame_rate='0/0', avg_frame_rate='30/1'), 30.0)

    def test_both_garbage_returns_fallback(self) -> None:
        self.assertEqual(
            self._fps(r_frame_rate='2000/1', avg_frame_rate='0/0'), 0.0)

    def test_both_garbage_returns_custom_fallback(self) -> None:
        _FakeProbe._stream = {'r_frame_rate': '2000/1', 'avg_frame_rate': '0/0'}
        self.assertEqual(_FakeProbe.get_fps('dummy.ts', fallback=24.0), 24.0)

    def test_strict_never_returns_junk(self) -> None:
        """strict 下必须返回 0，不能把 2000 或 fallback 放出去。"""
        _FakeProbe._stream = {'r_frame_rate': '2000/1', 'avg_frame_rate': '0/1'}
        self.assertEqual(_FakeProbe.get_fps('dummy.ts', strict=True), 0.0)
        # 即使给了 fallback 也不能用
        self.assertEqual(
            _FakeProbe.get_fps('dummy.ts', fallback=24.0, strict=True), 0.0)

    def test_strict_still_returns_sane_value(self) -> None:
        _FakeProbe._stream = {'r_frame_rate': '2000/1', 'avg_frame_rate': '22/1'}
        self.assertEqual(_FakeProbe.get_fps('dummy.ts', strict=True), 22.0)

    def test_probe_exception_returns_fallback(self) -> None:
        class _Boom(FFprobe):
            @classmethod
            def run_ffprobe(cls, fpath, timeout: float = 60):
                raise subprocess.TimeoutExpired('ffprobe', 60)
        self.assertEqual(_Boom.get_fps('x.ts', fallback=25.0), 25.0)
        self.assertEqual(_Boom.get_fps('x.ts', fallback=25.0, strict=True), 0.0)


def _render(**overrides):
    params = dict(
        hwaccel_args=[], vencoder='hevc_qsv',
        vencoder_args=['-global_quality:v', '30'],
        aencoder='libopus', aencoder_args=['-b:a', '96k'],
        output_resize='', fallback_vencoder='libx265',
        fallback_vencoder_args=['-crf', '28'],
        hw_retry=0, hw_retry_delay=0, gop_multiplier=4,
    )
    params.update(overrides)
    return DmRender(**params)


class TestBuildGopArgs(unittest.TestCase):
    """GOP 绝不能因为帧率错而算出 333 秒的间隔。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix='dmr_gop_')
        self.src = os.path.join(self.tmp, 'seg.ts')
        with open(self.src, 'wb') as f:
            f.write(b'\0' * 1024)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_uses_real_fps_not_sps_garbage(self) -> None:
        """SPS 说 2000、真实 22：必须按 22 算，得 -g 88。"""
        render = _render()
        with mock.patch.object(FFprobe, 'run_ffprobe',
                               return_value={'streams': [
                                   {'r_frame_rate': '2000/1',
                                    'avg_frame_rate': '22/1'}]}):
            self.assertEqual(render._build_gop_args(self.src), ['-g', '88'])

    def test_gop_never_exceeds_max_seconds(self) -> None:
        """即使 fps 合理但 multiplier 配得离谱，也要收敛到 GOP_MAX_SECONDS。"""
        render = _render(gop_multiplier=100)
        with mock.patch.object(FFprobe, 'run_ffprobe',
                               return_value={'streams': [
                                   {'r_frame_rate': '24/1',
                                    'avg_frame_rate': '24/1'}]}):
            args = render._build_gop_args(self.src)
        self.assertEqual(args[0], '-g')
        frames = int(args[1])
        self.assertLessEqual(frames, int(round(24 * GOP_MAX_SECONDS)))

    def test_disabled_multiplier_gives_no_args(self) -> None:
        render = _render(gop_multiplier=None)
        self.assertEqual(render._build_gop_args(self.src), [])

    def test_user_g_in_vencoder_args_wins(self) -> None:
        render = _render(vencoder_args=['-g', '50'])
        self.assertEqual(render._build_gop_args(self.src), [])

    def test_falls_back_to_default_when_unprobeable(self) -> None:
        render = _render(gop_multiplier=4, gop_default_fps=30)
        with mock.patch.object(FFprobe, 'run_ffprobe',
                               side_effect=RuntimeError('boom')):
            self.assertEqual(render._build_gop_args(self.src), ['-g', '120'])


class _Video:
    def __init__(self, path, duration):
        self.path = path
        self.duration = duration
        self.file_id = 'src-1'
        self.dm_file_id = None
        self.dtype = 'src_video'
        self.size = 1
        self.ctime = None
        self.src_video_id = None


class _FakeQsv(DmRender):
    """真实 QSV 帧率拒绝错误的替身。"""

    FRAMERATE_ERROR = (
        '[hevc_qsv @ 1] Current frame rate is unsupported\n'
        '[hevc_qsv @ 1] some encoding parameters are not supported by the '
        'QSV runtime\n'
        'Conversion failed!')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = []

    def render_helper(self, video, danmaku, output, vencoder=None,
                      vencoder_args=None, **kwargs):
        args = list(vencoder_args) if vencoder_args is not None \
            else list(self.vencoder_args)
        name = vencoder or self.vencoder
        self.calls.append({'vencoder': name, 'args': args})
        # 软件编码器总是成功（模拟 libx265 的真实行为）
        if not self._is_hw_encoder(name):
            with open(output, 'wb') as f:
                f.write(b'\0' * 4096)
            return True, 'video:1kB'
        # 硬件：只有 -r 落在可信区间时才成功，模拟 QSV 的真实行为
        if '-r' in args:
            idx = args.index('-r')
            try:
                value = float(args[idx + 1])
            except (ValueError, IndexError):
                return False, self.FRAMERATE_ERROR
            if FFprobe._is_sane_fps(value):
                with open(output, 'wb') as f:
                    f.write(b'\0' * 4096)
                return True, 'video:1kB'
        return False, self.FRAMERATE_ERROR


class TestNoGarbageRateToEncoder(unittest.TestCase):
    """补 -r 时绝不能把 2000 喂给编码器（本次修复第 3 处）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix='dmr_qsv_')
        self.src = os.path.join(self.tmp, 'seg.ts')
        with open(self.src, 'wb') as f:
            f.write(b'\0' * 1024)
        self.dm = os.path.join(self.tmp, 'seg.ass')
        with open(self.dm, 'w', encoding='utf-8') as f:
            f.write('[Script Info]\n')
        self.out = os.path.join(self.tmp, 'out.mp4')

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, r_rate, avg_rate):
        render = _FakeQsv(
            hwaccel_args=[], vencoder='hevc_qsv',
            vencoder_args=['-global_quality:v', '30'],
            aencoder='libopus', aencoder_args=['-b:a', '96k'],
            output_resize='', fallback_vencoder='libx265',
            fallback_vencoder_args=['-crf', '28'],
            hw_retry=0, hw_retry_delay=0, gop_multiplier=None,
        )
        video = _Video(self.src, 60)
        video.dm_file_id = self.dm
        probe = {'streams': [{'r_frame_rate': r_rate,
                              'avg_frame_rate': avg_rate}]}
        with mock.patch.object(FFprobe, 'run_ffprobe', return_value=probe), \
                mock.patch.object(DmRender, '_danmaku_last_timestamp',
                                  staticmethod(lambda _p: 60.0)), \
                mock.patch.object(DmRender, '_source_health_gate'), \
                mock.patch('DMR.Render.dmrender.FFprobe.get_duration',
                           return_value=60.0):
            return render, render.render_one(video, self.out)

    def test_garbage_r_uses_avg_and_stays_on_hardware(self) -> None:
        """r=2000 / avg=22 → 应补 -r 22 并留在硬件，而不是 -r 2000。"""
        render, (status, _info) = self._run('2000/1', '22/1')
        self.assertTrue(status, '补可信 -r 后应当成功')
        used = [c for c in render.calls if '-r' in c['args']]
        self.assertTrue(used, '应当有一次带 -r 的尝试')
        idx = used[0]['args'].index('-r')
        self.assertEqual(used[0]['args'][idx + 1], '22',
                         '必须补 22，绝不能补 2000')
        self.assertEqual(used[0]['vencoder'], 'hevc_qsv', '应仍在硬件上')

    def test_both_garbage_skips_hw_retry_and_falls_back(self) -> None:
        """两个候选都不可信 → 不补 -r，直接降级软编，不白等重试。"""
        render, (status, _info) = self._run('2000/1', '0/0')
        self.assertTrue(status, '软件降级应当成功')
        self.assertTrue(all('-r' not in c['args'] for c in render.calls),
                        '不可信帧率下绝不该补 -r')
        self.assertEqual(render.calls[-1]['vencoder'], 'libx265')


if __name__ == '__main__':
    unittest.main()
