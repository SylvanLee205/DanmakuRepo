"""动态 WebUI 入口（tools/open_webui.py + Open_WebUI.bat）与重启通知链接测试。"""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from unittest import mock

from unit_tests.support import DMRTestCase


def _load_tool(name: str):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, 'tools', f'{name}.py')
    spec = importlib.util.spec_from_file_location(f'_test_{name}', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class OpenWebUITestCase(DMRTestCase):
    def test_discover_reads_port_and_tailscale(self):
        ow = _load_tool('open_webui')
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, 'configs'))
            with open(os.path.join(td, 'configs', 'global.yml'), 'w', encoding='utf-8') as f:
                f.write('webservice_kernel_args:\n  port: 5123\n')
            with mock.patch.object(
                ow, '_discover_tailscale',
                return_value=('https://win-demo.tail0000.ts.net/', 'http://192.0.2.1:5123/'),
            ):
                urls = ow.discover_webui_urls(td)
        self.assertEqual(urls['port'], 5123)
        self.assertEqual(urls['local'], 'http://127.0.0.1:5123/')
        self.assertEqual(urls['https'], 'https://win-demo.tail0000.ts.net/')
        self.assertEqual(urls['best_remote'], 'https://win-demo.tail0000.ts.net/')

    def test_open_webui_bat_is_ascii_and_crlf(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        bat = os.path.join(root, 'Open_WebUI.bat')
        with open(bat, 'rb') as f:
            raw = f.read()
        self.assertTrue(all(b < 128 for b in raw), 'Open_WebUI.bat 必须纯 ASCII')
        self.assertIn(b'\r\n', raw)
        stripped = raw.replace(b'\r\n', b'')
        self.assertNotIn(b'\n', stripped, 'Open_WebUI.bat 必须全部使用 CRLF')

    def test_gen_restart_notify_includes_webui_url(self):
        grn = _load_tool('gen_restart_notify')
        with mock.patch.object(grn, 'bump_and_get_restarts', return_value=(1, 1)), \
                mock.patch.object(grn, 'cloud_ok', return_value=(True, '正常')), \
                mock.patch.object(grn, 'disk_free_gb', return_value=300.0), \
                mock.patch.object(grn, '_webui_url', return_value='https://win-demo.tail0000.ts.net/'):
            _title, lines = grn.build(task_names=['A'], task_count=1)
        self.assertTrue(any('WebUI：https://win-demo.tail0000.ts.net/' in l for l in lines))

    def test_webapi_format_webui_urls_replaces_wildcard_host(self):
        from DMR.WebService.webapi import WebApi

        fake_ow = mock.Mock()
        fake_ow.discover_webui_urls.return_value = {
            'https': 'https://win-demo.tail0000.ts.net/',
            'ts_http': 'http://192.0.2.1:5000/',
        }
        lines = WebApi._format_webui_urls('0.0.0.0', 5000, probe_tailscale=False)
        self.assertEqual(lines, ['  本机: http://127.0.0.1:5000/'])
        with mock.patch('importlib.util.spec_from_file_location') as spec_fn:
            spec = mock.Mock()
            spec.loader.exec_module = lambda m: setattr(
                m, 'discover_webui_urls', fake_ow.discover_webui_urls)
            spec_fn.return_value = spec
            lines2 = WebApi._format_webui_urls('0.0.0.0', 5000, probe_tailscale=True)
        self.assertEqual(lines2[0], '  本机: http://127.0.0.1:5000/')
        self.assertEqual(lines2[1], '  远程: https://win-demo.tail0000.ts.net/')

    def test_console_noise_filter_hides_zero_startup_lines(self):
        import logging
        import main as main_mod

        flt = main_mod._ConsoleNoiseFilter()
        for quiet_msg in (
            'Loaded 0 failed render tasks.',
            'Loaded 0 failed upload tasks.',
            '[恢复] 没有发现中断的 .part 文件。',
        ):
            rec = logging.LogRecord('DMR', logging.INFO, '', 0, quiet_msg, (), None)
            self.assertFalse(flt.filter(rec), quiet_msg)

        keep_rec = logging.LogRecord('DMR', logging.INFO, '', 0, 'Loaded 2 failed render tasks.', (), None)
        self.assertTrue(flt.filter(keep_rec))

    def test_log_startup_summary_healthy_and_warning(self):
        import logging
        import types
        import main as main_mod

        class _MemHandler(logging.Handler):
            def __init__(self):
                super().__init__()
                self.records = []

            def emit(self, record):
                self.records.append((record.levelno, record.getMessage()))

        logger = logging.getLogger('test.startup_summary')
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        handler = _MemHandler()
        logger.addHandler(handler)
        try:
            ok_dmr = types.SimpleNamespace(
                state_db_path='logs/dmr_state.db',
                engine=types.SimpleNamespace(plugin_dict={
                    'render': {'class': types.SimpleNamespace(failed_tasks={})},
                    'uploader': {'class': types.SimpleNamespace(failed_tasks={})},
                    'cleaner': {'class': types.SimpleNamespace(_pending_stats=(33, 0, 33, 0))},
                }),
            )
            with mock.patch(
                'DMR.WebService.metrics.collect_system_metrics',
                return_value={'disk': {'free_gb': 180.5}, 'db': {'size_mb': 1.25, 'wal_mb': 0.0}},
            ):
                main_mod._log_startup_summary(ok_dmr, logger)

            self.assertEqual(len(handler.records), 2)
            self.assertEqual(handler.records[0][0], logging.INFO)
            self.assertIn('✅ 任务队列：失败渲染 0 · 失败上传 0 · 待清理源视频 33（未到期）', handler.records[0][1])
            self.assertEqual(handler.records[1][0], logging.INFO)
            self.assertIn('✅ 磁盘与状态库：数据盘剩余 180.5 GB · 状态库 1.25 MB（WAL 0.00 MB）', handler.records[1][1])

            handler.records.clear()
            warn_dmr = types.SimpleNamespace(
                state_db_path='logs/dmr_state.db',
                engine=types.SimpleNamespace(plugin_dict={
                    'render': {'class': types.SimpleNamespace(failed_tasks={'a': 1})},
                    'uploader': {'class': types.SimpleNamespace(failed_tasks={'b': 1, 'c': 2})},
                    'cleaner': {'class': types.SimpleNamespace(_pending_stats=(10, 2, 8, 0))},
                }),
            )
            with mock.patch(
                'DMR.WebService.metrics.collect_system_metrics',
                return_value={'disk': {'free_gb': 42.3}, 'db': {'size_mb': 2.5, 'wal_mb': 0.75}},
            ):
                main_mod._log_startup_summary(warn_dmr, logger)

            self.assertEqual(len(handler.records), 2)
            self.assertEqual(handler.records[0][0], logging.WARNING)
            self.assertIn('⚠️ 任务队列：失败渲染 1 · 失败上传 2 · 待清理源视频 8 未到期 / 2 已到期', handler.records[0][1])
            self.assertEqual(handler.records[1][0], logging.WARNING)
            self.assertIn('⚠️ 磁盘与状态库：数据盘剩余 42.3 GB（偏低） · 状态库 2.50 MB（WAL 0.75 MB）', handler.records[1][1])
        finally:
            logger.removeHandler(handler)

    def test_log_runtime_env_formats_python_ffmpeg_rclone(self):
        import importlib.util
        import logging
        import os
        import main as main_mod

        class _MemHandler(logging.Handler):
            def __init__(self):
                super().__init__()
                self.records = []

            def emit(self, record):
                self.records.append((record.levelno, record.getMessage()))

        logger = logging.getLogger('test.runtime_env')
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        handler = _MemHandler()
        logger.addHandler(handler)
        try:
            fake_env = {
                'python': {'version': '3.11.9'},
                'tools': {
                    'ffmpeg': {
                        'found': True,
                        'in_project_tools': True,
                        'version': 'ffmpeg version 9.1-full_build-www.gyan.dev Copyright (c) 2000-2026 the FFmpeg developers',
                    },
                    'rclone': {
                        'found': True,
                        'version': 'rclone v1.75.1',
                    },
                },
            }
            orig_spec = importlib.util.spec_from_file_location
            orig_mod = importlib.util.module_from_spec

            class _FakeMod:
                @staticmethod
                def collect_runtime_env(root=None, refresh=False):
                    return fake_env

            def _fake_loader(spec):
                return _FakeMod()

            with mock.patch('importlib.util.spec_from_file_location', return_value=mock.Mock(loader=mock.Mock())), \
                 mock.patch('importlib.util.module_from_spec', side_effect=_fake_loader):
                line = main_mod._log_runtime_env(logger)

            self.assertEqual(line, 'Python 3.11.9 · FFmpeg 9.1-full_build-www.gyan.dev [tools/] · Rclone v1.75.1')
            self.assertEqual(len(handler.records), 1)
            self.assertEqual(handler.records[0][0], logging.INFO)
            self.assertNotIn('Copyright', handler.records[0][1])

            # 异常时静默降级不抛出
            handler.records.clear()
            with mock.patch('importlib.util.spec_from_file_location', side_effect=RuntimeError('boom')):
                err_line = main_mod._log_runtime_env(logger)
            self.assertEqual(err_line, '')
            self.assertTrue(all(lv == logging.DEBUG for lv, _ in handler.records))
            _ = (orig_spec, orig_mod, os)
        finally:
            logger.removeHandler(handler)


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
