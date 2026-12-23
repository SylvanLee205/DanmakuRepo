"""WebUI「控制台」页（2026-12-23 新增）的测试。

覆盖三块：
  * ``DMR/WebService/console_tail.py``：日志行解析、终端视图过滤、增量 tail（含半行/截断/轮转）、
    当前日志发现、心跳扫描、文件名校验；
  * ``/api/runtime/status``、``/api/console/tail``、``/console`` 路由；
  * ``/api/runtime/restart``：只验证「脱离本进程拉起 tools/restart_dmr.py」与 60 秒防连点，
    绝不真的重启（subprocess.Popen 被替身拦住）。
"""
from __future__ import annotations

import os
import queue
import shutil
import tempfile
import time
import unittest
from unittest import mock

from unit_tests.support import DMRTestCase

LINE_INFO = '[2026-12-23 21:00:00,123][main][info]: [心跳] 程序运行中，监听 56 个主播。\n'
LINE_PROGRESS = '[2026-12-23 21:00:01,000][liveevents][PROGRESS]: 某主播: 直播开始\n'
LINE_DEBUG = '[2026-12-23 21:00:02,000][glyphs][debug]: 弹幕字符清洗：剔除 1 个字符\n'
LINE_ENGINE = ("[2026-12-23 21:00:03,000][engine][debug]: {'source': 'downloader', "
               "'target': 'replay/x', 'event': 'liveend'}\n")
LINE_ENGINE_ERR = ("[2026-12-23 21:00:04,000][engine][debug]: {'source': 'downloader', "
                   "'msg': '录制失败 error'}\n")
LINE_WARN = '[2026-12-23 21:00:05,000][stream_downloader][warning]: 某主播: 流中断\n'


def _pipe():
    return (queue.Queue(), queue.Queue())


class ConsoleTailPureTestCase(DMRTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = os.path.join(self.tmp.name, 'DMR-20261223.log')
        with open(self.log, 'w', encoding='utf-8') as f:
            f.write(LINE_INFO + LINE_PROGRESS + LINE_DEBUG + LINE_ENGINE + LINE_WARN)

    def test_parse_line(self):
        from DMR.WebService.console_tail import parse_line

        e = parse_line(LINE_INFO.strip())
        self.assertEqual(e['ts'], '2026-12-23 21:00:00,123')
        self.assertEqual(e['module'], 'main')
        self.assertEqual(e['level'], 'INFO')
        self.assertIn('[心跳]', e['msg'])
        self.assertIsNone(parse_line('    continuation line'))
        self.assertIsNone(parse_line(''))

    def test_console_visible_rules(self):
        from DMR.WebService.console_tail import console_visible

        self.assertTrue(console_visible('main', 'INFO', 'x'))
        self.assertTrue(console_visible('liveevents', 'PROGRESS', 'x'))
        self.assertTrue(console_visible('x', 'WARNING', 'x'))
        self.assertTrue(console_visible('x', 'ERROR', 'x'))
        self.assertFalse(console_visible('glyphs', 'DEBUG', 'x'))
        # engine 的消息字典不显示（与 main.py::_ConsoleNoiseFilter 一致）
        self.assertFalse(console_visible('engine', 'info', "{'source': 'x'}"))
        # 但含错误关键字的字典要放行
        self.assertTrue(console_visible('engine', 'warning', "{'source': 'x', 'msg': '录制失败'}"))
        # 非字典的 engine 日志照常显示
        self.assertTrue(console_visible('engine', 'info', 'DMR engine started.'))

    def test_tail_reset_filters_and_offsets(self):
        from DMR.WebService.console_tail import tail_log

        d = tail_log(self.log, offset=None, level='info', limit=50)
        self.assertTrue(d['reset'])
        self.assertEqual(d['offset'], os.path.getsize(self.log))
        msgs = [e['msg'] for e in d['lines']]
        self.assertEqual(len(msgs), 3)                    # info + progress + warning
        self.assertIn('[心跳]', msgs[0])
        self.assertIn('流中断', msgs[-1])
        self.assertNotIn('glyphs', ' '.join(msgs))
        self.assertFalse(any("'source'" in m for m in msgs))

    def test_tail_debug_level_includes_everything(self):
        from DMR.WebService.console_tail import tail_log

        d = tail_log(self.log, offset=None, level='debug', limit=50)
        self.assertEqual(len(d['lines']), 5)
        levels = [e['level'] for e in d['lines']]
        self.assertIn('DEBUG', levels)

    def test_tail_incremental_only_new_lines(self):
        from DMR.WebService.console_tail import tail_log

        d = tail_log(self.log, offset=None)
        off = d['offset']
        # 没新内容
        d2 = tail_log(self.log, offset=off)
        self.assertFalse(d2['reset'])
        self.assertEqual(d2['lines'], [])
        self.assertEqual(d2['offset'], off)
        # 追加一条
        with open(self.log, 'a', encoding='utf-8') as f:
            f.write(LINE_PROGRESS.replace('直播开始', '直播已结束'))
        d3 = tail_log(self.log, offset=off)
        self.assertFalse(d3['reset'])
        self.assertEqual(len(d3['lines']), 1)
        self.assertIn('直播已结束', d3['lines'][0]['msg'])
        self.assertEqual(d3['offset'], os.path.getsize(self.log))

    def test_tail_partial_line_not_consumed_until_newline(self):
        from DMR.WebService.console_tail import tail_log

        off = tail_log(self.log, offset=None)['offset']
        half = '[2026-12-23 21:00:10,000][main][info]: 半行'
        with open(self.log, 'a', encoding='utf-8') as f:
            f.write(half)
        d = tail_log(self.log, offset=off)
        self.assertEqual(d['lines'], [])
        self.assertEqual(d['offset'], off)                # 没消费半行
        with open(self.log, 'a', encoding='utf-8') as f:
            f.write('补全\n')
        d2 = tail_log(self.log, offset=off)
        self.assertEqual(len(d2['lines']), 1)
        self.assertIn('半行补全', d2['lines'][0]['msg'])

    def test_tail_truncated_file_resets(self):
        from DMR.WebService.console_tail import tail_log

        off = tail_log(self.log, offset=None)['offset']
        with open(self.log, 'w', encoding='utf-8') as f:
            f.write(LINE_INFO)
        d = tail_log(self.log, offset=off)
        self.assertTrue(d['reset'])
        self.assertEqual(len(d['lines']), 1)

    def test_tail_continuation_lines_attach_to_previous(self):
        from DMR.WebService.console_tail import tail_log

        with open(self.log, 'a', encoding='utf-8') as f:
            f.write('[2026-12-23 21:00:20,000][liveevents][error]: boom\n')
            f.write('Traceback (most recent call last):\n')
            f.write('RuntimeError: bad\n')
        d = tail_log(self.log, offset=None)
        last = d['lines'][-1]
        self.assertEqual(last['level'], 'ERROR')
        self.assertIn('Traceback', last['msg'])
        self.assertIn('RuntimeError: bad', last['msg'])

    def test_find_current_log_ignores_rotated(self):
        from DMR.WebService.console_tail import find_current_log

        logs = os.path.join(self.tmp.name, 'logs2')
        os.makedirs(logs)
        old = os.path.join(logs, 'DMR-20261222.log')
        rotated = os.path.join(logs, 'DMR-20261222.log.2026-12-22')
        cur = os.path.join(logs, 'DMR-20261223(1).log')
        for p, m in ((old, 100), (rotated, 300), (cur, 200)):
            with open(p, 'w', encoding='utf-8') as f:
                f.write(LINE_INFO)
            os.utime(p, (m, m))
        # 轮转文件 mtime 更新，但不是当前日志（不以 .log 结尾）
        self.assertEqual(os.path.basename(find_current_log(logs)), 'DMR-20261223(1).log')
        self.assertIsNone(find_current_log(os.path.join(self.tmp.name, 'nope')))

    def test_scan_last_heartbeat(self):
        from DMR.WebService.console_tail import scan_last_heartbeat

        hb = scan_last_heartbeat(self.log)
        self.assertIsNotNone(hb)
        self.assertIn('[心跳]', hb['msg'])
        self.assertEqual(hb['ts'], '2026-12-23 21:00:00,123')
        no_hb = os.path.join(self.tmp.name, 'x.log')
        with open(no_hb, 'w', encoding='utf-8') as f:
            f.write(LINE_WARN)
        self.assertIsNone(scan_last_heartbeat(no_hb))

    def test_is_log_filename_rejects_traversal(self):
        from DMR.WebService.console_tail import is_log_filename

        self.assertTrue(is_log_filename('DMR-20261223(1).log'))
        self.assertFalse(is_log_filename('../DMR-1.log'))
        self.assertFalse(is_log_filename('..\\DMR-1.log'))
        self.assertFalse(is_log_filename('sub/DMR-1.log'))
        self.assertFalse(is_log_filename('DMR-20261222.log.2026-12-22'))
        self.assertFalse(is_log_filename('other.log'))
        self.assertFalse(is_log_filename(''))
        self.assertFalse(is_log_filename(None))

    def test_classify_event_categories(self):
        from DMR.WebService.console_tail import classify_event, parse_line, tail_log

        cases = [
            ('liveevents', 'PROGRESS', '某主播: 直播开始', 'record'),
            ('stream_downloader', 'INFO', '某主播: 已登记录制场次 abc', 'record'),
            ('stream_downloader', 'INFO', '某: 先用默认分辨率建立弹幕区域', 'record'),
            ('__init__', 'PROGRESS', '正在渲染: 某.ts', 'render'),
            ('liveevents', 'PROGRESS', '某: a.mp4 渲染完成.', 'render'),
            ('__init__', 'PROGRESS', '正在上传: a.mp4', 'upload'),
            ('liveevents', 'PROGRESS', '某: a.mp4 上传完成.', 'upload'),
            ('danmaku', 'DEBUG', 'New DMfile: x.ass', 'danmaku'),
            ('engine', 'INFO', '下载任务 A 已启动。', 'monitor'),
            ('liveevents', 'PROGRESS', '某: 直播已结束.', 'monitor'),
            ('main', 'INFO', '[心跳] 程序运行中，监听 56 个主播。', 'sys'),
            ('__init__', 'DEBUG', '延迟清理已落盘（24.0 小时后执行）: a.ts', 'maint'),
            ('danmaku', 'ERROR', '获取弹幕超时', 'error'),
            ('stream_downloader', 'WARNING', '某: 流中断', 'warn'),
            # 「弹幕版」路径在 engine 字典里不能误判成弹幕
            ('engine', 'DEBUG', "{'target': 'render', 'msg': '弹幕版/a.mp4'}", 'render'),
        ]
        for m, l, msg, want in cases:
            self.assertEqual(classify_event(m, l, msg)[0], want, msg)

        e = parse_line(LINE_PROGRESS.strip())
        self.assertEqual(e['cat'], 'record')
        self.assertEqual(e['cat_label'], '录制')
        d = tail_log(self.log, offset=None)
        for line in d['lines']:
            self.assertIn('cat', line)
            self.assertIn('cat_label', line)

    def test_format_uptime(self):
        from DMR.WebService.console_tail import format_uptime

        self.assertEqual(format_uptime(0), '0 秒')
        self.assertEqual(format_uptime(75), '1 分 15 秒')
        self.assertEqual(format_uptime(3700), '1 小时 1 分')
        self.assertEqual(format_uptime(90000), '1 天 1 小时 0 分')
        self.assertEqual(format_uptime(None), '—')


class ConsoleWebApiTestCase(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix='dmr_console_test_')
        os.makedirs(os.path.join(self.tmp, 'logs'), exist_ok=True)
        self.log = os.path.join(self.tmp, 'logs', 'DMR-20261223.log')
        with open(self.log, 'w', encoding='utf-8') as f:
            f.write(LINE_INFO + LINE_PROGRESS + LINE_DEBUG + LINE_ENGINE + LINE_WARN)
        os.chdir(self.tmp)

        from DMR.WebService import webapi as webapi_mod
        from DMR.WebService.webapi import WebApi

        self.mod = webapi_mod
        self.api = WebApi(_pipe(), host='127.0.0.1', port=5000,
                          force_login=True, username='admin', password='test-pw-123')
        self.app = self.api.create_app()
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()
        self.client.post('/login', data={'username': 'admin', 'password': 'test-pw-123'})

    def tearDown(self):
        os.chdir(self._cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_console_page_requires_login(self):
        anon = self.app.test_client()
        r = anon.get('/console')
        self.assertEqual(r.status_code, 302)
        self.assertIn('/login', r.headers.get('Location', ''))
        r2 = anon.get('/api/runtime/status')
        self.assertEqual(r2.status_code, 302)

    def test_console_page_renders(self):
        r = self.client.get('/console')
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        self.assertIn('控制台输出', body)
        self.assertIn('运行状态', body)
        self.assertIn('重启 DMR', body)
        self.assertIn('id="cat-bar"', body)
        self.assertIn('data-cat="render"', body)
        self.assertIn('data-cat="upload"', body)

    def test_runtime_status(self):
        r = self.client.get('/api/runtime/status')
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d['ok'])
        self.assertEqual(d['pid'], os.getpid())
        self.assertEqual(d['log']['file'], 'DMR-20261223.log')
        self.assertEqual(d['log']['size'], os.path.getsize(self.log))
        self.assertIsNotNone(d['log']['age_seconds'])
        self.assertIn('[心跳]', d['log']['last_heartbeat']['msg'])
        self.assertEqual(d['counts']['recording'], 0)
        self.assertIn('uptime_text', d)

    def test_console_tail_endpoint_and_incremental(self):
        r = self.client.get('/api/console/tail?level=info')
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d['reset'])
        self.assertEqual(d['file'], 'DMR-20261223.log')
        self.assertEqual(len(d['lines']), 3)
        off = d['offset']
        with open(self.log, 'a', encoding='utf-8') as f:
            f.write(LINE_PROGRESS.replace('直播开始', '直播已结束'))
        r2 = self.client.get(f'/api/console/tail?level=info&file=DMR-20261223.log&offset={off}')
        d2 = r2.get_json()
        self.assertFalse(d2['reset'])
        self.assertEqual(len(d2['lines']), 1)
        self.assertIn('直播已结束', d2['lines'][0]['msg'])

    def test_console_tail_rejects_bad_filename(self):
        r = self.client.get('/api/console/tail?file=../secret.log&offset=5')
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        # 非法文件名被忽略，回落到当前日志并强制 reset
        self.assertEqual(d['file'], 'DMR-20261223.log')
        self.assertTrue(d['reset'])

    def test_console_tail_bad_level_and_offset(self):
        r = self.client.get('/api/console/tail?level=weird&offset=abc&limit=zzz')
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d['reset'])                       # offset 非法 → 重置
        self.assertTrue(all(e['level'] != 'DEBUG' for e in d['lines']))

    def test_restart_spawns_detached_and_rate_limits(self):
        calls = {}

        class _FakeProc:
            pass

        def fake_popen(args, **kw):
            calls['args'] = args
            calls['kw'] = kw
            return _FakeProc()

        marker_dir = os.path.join(self.tmp, 'tempdir')
        os.makedirs(marker_dir, exist_ok=True)
        with mock.patch.object(self.mod, 'TEMP', marker_dir), \
             mock.patch.object(self.mod.subprocess, 'Popen', side_effect=fake_popen):
            r = self.client.post('/api/runtime/restart')
            self.assertEqual(r.status_code, 200)
            d = r.get_json()
            self.assertTrue(d['ok'])
            self.assertIn('restart_dmr.py', calls['args'][1])
            self.assertTrue(os.path.exists(os.path.join(marker_dir, 'webui_restart.ts')))
            if os.name == 'nt':
                self.assertTrue(calls['kw'].get('creationflags'))
            # 60 秒内重复触发被拒
            r2 = self.client.post('/api/runtime/restart')
            d2 = r2.get_json()
            self.assertFalse(d2['ok'])
            self.assertIn('不重复', d2['message'])

    def test_restart_reports_spawn_failure(self):
        marker_dir = os.path.join(self.tmp, 'tempdir2')
        os.makedirs(marker_dir, exist_ok=True)
        with mock.patch.object(self.mod, 'TEMP', marker_dir), \
             mock.patch.object(self.mod.subprocess, 'Popen', side_effect=OSError('boom')):
            d = self.client.post('/api/runtime/restart').get_json()
        self.assertFalse(d['ok'])
        self.assertIn('boom', d['message'])


if __name__ == '__main__':
    unittest.main()
