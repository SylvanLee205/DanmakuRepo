"""WebUI 图标 / iOS 主屏幕 / manifest 与蓝色系主题（2026-12-23）的测试。

背景：iPhone 书签与「添加到主屏幕」没有 apple-touch-icon / favicon 时，
iOS 会画一个黑色首字母占位块（用户看到的黑色 T）。
"""
from __future__ import annotations

import io
import json
import os
import queue
import shutil
import tempfile
import unittest

from PIL import Image

from unit_tests.support import DMRTestCase


def _pipe():
    return (queue.Queue(), queue.Queue())


class WebUiIconsThemeTestCase(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix='dmr_icons_test_')
        os.makedirs(os.path.join(self.tmp, 'configs'), exist_ok=True)
        os.chdir(self.tmp)

        from DMR.WebService.webapi import WebApi

        self.api = WebApi(_pipe(), host='127.0.0.1', port=5000,
                          force_login=True, username='admin', password='test-pw-123')
        self.app = self.api.create_app()
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()

    def tearDown(self):
        os.chdir(self._cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self):
        r = self.client.post('/login', data={'username': 'admin', 'password': 'test-pw-123'})
        self.assertIn(r.status_code, (200, 302))

    def test_favicon_public_and_valid_ico(self):
        r = self.client.get('/favicon.ico')
        self.assertEqual(r.status_code, 200)
        self.assertIn('icon', r.mimetype)
        ico = Image.open(io.BytesIO(r.data))
        self.assertEqual(ico.format, 'ICO')
        self.assertGreaterEqual(ico.size[0], 32)

    def test_manifest_public_and_valid(self):
        r = self.client.get('/manifest.webmanifest')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, 'application/manifest+json')
        m = json.loads(r.data.decode('utf-8'))
        self.assertEqual(m['short_name'], 'DMR')
        self.assertEqual(m['display'], 'standalone')
        self.assertGreaterEqual(len(m['icons']), 2)
        for icon in m['icons']:
            self.assertEqual(self.client.get(icon['src']).status_code, 200, icon['src'])

    def test_apple_touch_icon_and_sizes(self):
        for name, size in (('icon-180.png', 180), ('icon-192.png', 192), ('icon-512.png', 512),
                           ('icon-64.png', 64), ('icon-32.png', 32)):
            r = self.client.get(f'/static/appicon/{name}')
            self.assertEqual(r.status_code, 200, name)
            im = Image.open(io.BytesIO(r.data))
            self.assertEqual(im.size, (size, size), name)
        # apple-touch-icon 必须不透明（iOS 会套圆角遮罩，透明角会露底）
        im = Image.open(io.BytesIO(self.client.get('/static/appicon/icon-180.png').data))
        self.assertIn(im.mode, ('RGB', 'P'))

    def test_login_and_base_head_have_apple_meta_and_touch_icon(self):
        html = self.client.get('/login').get_data(as_text=True)
        self.assertIn('apple-touch-icon', html)
        self.assertIn('apple-mobile-web-app-capable', html)
        self.assertIn('apple-mobile-web-app-title', html)
        self.assertIn('manifest.webmanifest', html)
        self.assertIn('icon-180.png', html)
        self.assertIn('login-logo', html)

    def test_nav_has_icon_and_active_class(self):
        self._login()
        r = self.client.get('/console')
        html = r.get_data(as_text=True)
        self.assertIn('logo-icon', html)
        self.assertIn('icon-64.png', html)
        # 当前页「控制台」高亮，「概况」不高亮
        self.assertIn('href="/console" class="active"', html.replace('  ', ' '))
        # 概况页「概况」高亮
        h2 = self.client.get('/').get_data(as_text=True)
        self.assertIn('href="/" class="active"', h2.replace('  ', ' '))

    def test_theme_uses_indigo_flat_no_gradient(self):
        css = self.client.get('/static/style.css').get_data(as_text=True)
        self.assertNotIn('#ffae4b', css)                 # 旧橙色已移除
        self.assertIn('--accent-color: #6366f1', css)    # 靛蓝主色
        self.assertNotIn('gradient(', css)               # 扁平化：全站不用渐变
        # 任务管理「已启用」用中性石板灰，不再占用主色靛蓝（主色留给按钮/链接/选中态）
        start = css.index('.task-tag.is-on {')
        block = css[start:css.index('}', start)]
        self.assertNotIn('99, 102, 241', block)
        # 既有移动端关键规则仍在
        self.assertIn('white-space: nowrap', css)
        self.assertIn('minmax(0, 18em) minmax(0, 1fr) auto', css)

    def test_icons_live_under_versioned_path(self):
        """图标放在 static/appicon/ 下：换图标就换路径，绕开浏览器按 URL 缓存的 favicon。"""
        self.assertEqual(self.client.get('/favicon.ico').headers.get('Cache-Control'), 'no-store, max-age=0')
        r = self.client.get('/static/appicon/icon-180.png')
        self.assertEqual(r.status_code, 200)
        html = self.client.get('/login').get_data(as_text=True)
        self.assertIn('appicon/icon-180.png', html)
        self.assertIn('appicon/favicon.ico', html)


if __name__ == '__main__':
    unittest.main()
