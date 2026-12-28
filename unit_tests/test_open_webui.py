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


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
