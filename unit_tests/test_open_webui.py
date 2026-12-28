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


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
