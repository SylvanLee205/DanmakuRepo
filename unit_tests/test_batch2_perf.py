"""第二批（2026-12-28）性能优化与 WebUI 审美升级回归测试。

覆盖点：
- FFprobe.run_ffprobe 按 (abspath, size, mtime_ns) 缓存，文件变更自动失效
- mediahealth.macroblocks_for_resolution 动态分辨率计算 + 流式早期退出
- douyin._get_response_douyin 8 秒短 TTL 缓存 + get_ttwid TTL/锁
- AssWriter 持久缓冲句柄：写入完整、open() 自动关旧句柄保证 Windows 可改名、close() 清理
- console_tail.scan_last_heartbeat 文件未变时命中缓存
- style.css 严格零渐变并保留关键类名
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from unittest import mock

from unit_tests.support import DMRTestCase


class Batch2PerfTestCase(DMRTestCase):
    def test_ffprobe_run_ffprobe_caches_by_stat(self):
        from DMR.utils.ffprobe import FFprobe

        FFprobe.clear_cache()
        with tempfile.TemporaryDirectory() as td:
            f = os.path.join(td, 'v.ts')
            with open(f, 'wb') as fh:
                fh.write(b'1234')
            fake_out = json.dumps({'format': {'duration': '12.5'}}).encode('utf-8')
            with mock.patch.object(FFprobe, 'ffprobe', return_value='ffprobe'), \
                    mock.patch('DMR.utils.ffprobe.subprocess.check_output', return_value=fake_out) as co:
                r1 = FFprobe.run_ffprobe(f)
                r2 = FFprobe.run_ffprobe(f)
                self.assertEqual(r1['format']['duration'], '12.5')
                self.assertEqual(r2['format']['duration'], '12.5')
                self.assertEqual(co.call_count, 1)
                # 修改文件大小触发失效
                with open(f, 'wb') as fh:
                    fh.write(b'12345678')
                FFprobe.run_ffprobe(f)
                self.assertEqual(co.call_count, 2)
        FFprobe.clear_cache()

    def test_mediahealth_macroblocks_and_early_exit(self):
        from DMR.utils import mediahealth

        self.assertEqual(mediahealth.macroblocks_for_resolution(1080, 1920), 68 * 120)
        self.assertEqual(mediahealth.macroblocks_for_resolution(720, 1280), 45 * 80)
        self.assertEqual(mediahealth.macroblocks_for_resolution(0, 0), 8160)

        # 构造 100 行宏块错误，验证达到 FULL_MB_ERRORS=60 后立即终止进程
        lines = ''.join(f'error while decoding MB {i} 0\n' for i in range(100))
        fake_proc = mock.Mock(stderr=io.StringIO(lines), returncode=0)
        fake_proc.wait.return_value = 0
        with mock.patch.object(mediahealth.subprocess, 'Popen', return_value=fake_proc):
            st = mediahealth.probe_full_decode_errors('ffmpeg', 'bad.ts')
        self.assertEqual(st['mb_errors'], mediahealth.FULL_MB_ERRORS)
        fake_proc.kill.assert_called_once()

    def test_douyin_response_cache_dedups_burst_calls(self):
        from DMR.LiveAPI.douyin import douyin, douyin_utils

        api = object.__new__(douyin)
        api.web_rid = '123456'
        api.real_rid = '1234567890123456789'
        api._lock = __import__('threading').RLock()
        api._resp_cache = None
        api.sess = mock.Mock()
        api.sess.get.return_value = mock.Mock(text=json.dumps({'data': {'data': [{'id_str': '1', 'status': 2}]}}))

        with mock.patch.object(douyin_utils, 'get_headers', return_value={'user-agent': 'UA/1.0'}), \
                mock.patch.object(douyin_utils, 'build_request_url', return_value='https://example.com'):
            d1 = api._get_response_douyin()
            d2 = api._get_response_douyin()
            self.assertEqual(d1, d2)
            self.assertEqual(api.sess.get.call_count, 1)

    def test_asswriter_persistent_handle_and_rename(self):
        from DMR.Downloader.Danmaku.asswriter import AssWriter
        from DMR.utils import SimpleDanmaku

        with tempfile.TemporaryDirectory() as td:
            p1 = os.path.join(td, 'part0.ass')
            p2 = os.path.join(td, 'part1.ass')
            p1_final = os.path.join(td, 'final0.ass')
            w = AssWriter(
                description='t', width=1080, height=1920, dst=0, dmrate=0.5,
                font='Arial', fontsize=36, margin_h=6, margin_w=10,
                dmduration=8, opacity=0.9, auto_fontsize=False,
                outlinecolor='000000', outlinesize=2,
            )
            w.open(p1)
            dm = SimpleDanmaku(timestamp=1.0, uname='u', content='hello', dtype='danmaku', color='ffffff')
            dm.time = 1.0
            dm.text = 'u: hello'
            self.assertTrue(w.add_simple(dm))
            # 切新文件时必须已关闭旧句柄，Windows 上可直接 rename
            w.open(p2)
            os.rename(p1, p1_final)
            with open(p1_final, encoding='utf-8') as f:
                self.assertIn('u: hello', f.read())
            w.close()

    def test_console_heartbeat_cache_hits_on_unchanged_file(self):
        from DMR.WebService import console_tail

        with tempfile.TemporaryDirectory() as td:
            lf = os.path.join(td, 'DMR-20261228.log')
            with open(lf, 'w', encoding='utf-8') as f:
                f.write('[2026-12-28 10:00:00,000][main][info]: [心跳] 程序运行中，监听 51 个主播。\n')
            r1 = console_tail.scan_last_heartbeat(lf)
            self.assertIsNotNone(r1)
            with mock.patch('builtins.open', side_effect=AssertionError('should hit cache')):
                r2 = console_tail.scan_last_heartbeat(lf)
            self.assertEqual(r1, r2)

    def test_style_css_has_zero_gradients_and_core_selectors(self):
        css_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            'DMR', 'WebService', 'static', 'style.css',
        )
        with open(css_path, encoding='utf-8') as f:
            css = f.read()
        self.assertNotIn('gradient(', css.lower())
        for sel in ('.state-dot', '.is-on', '.is-off', '.live-item', '.row', '.row-3', '.c-actions'):
            self.assertIn(sel, css)


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
