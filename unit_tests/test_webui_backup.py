"""DMR WebUI「网盘备份」页（/backup-panel + /api/backup/*）单元测试。"""
from __future__ import annotations

import os
import queue
import shutil
import tempfile
import unittest

from DMR.WebService.backup_client import ALLOWED_ACTIONS, BackupdClient, resolve_backupd_url
from DMR.WebService.webapi import WebApi


class _FakeBackupClient:
    def __init__(self, status=None, runs=None, log=None, action_res=None):
        self.status = status if status is not None else {
            'available': True,
            'overall': 'ok',
            'overall_label': '运行正常 · 待机中',
            'engine': {'state': 'IDLE', 'uptime_str': '2天'},
            'policy': {'window': '02:00–06:00', 'bwlimit': '1.0 MB/s', 'debounce': '24h 去抖', 'mode': 'copy 只增不删'},
            'window': {'next_window': '当前窗口剩余 3h'},
            'source': {'file_count': 10, 'total_gib': 1.5, 'pending_debounce_count': 0},
            'verify': {'last_result': {'status_label': '双重核验通过', 'cd2_confirmed': 10, 'local_total': 10, 'phantom_count': 0}},
            'cd2': {'service_running': True, 'drive': {'accessible': True, 'used_gib': 100, 'total_gib': 500}, 'memdiag': {'queued_writes': 0}},
            'latest_run': {'started_at': '2026-12-31 02:00:00', 'status_label': '零变更跳过', 'transferred_bytes_str': '0 B'},
            'summary_30d': {'ok': 27, 'skipped_clean': 3, 'error': 0, 'total_runs': 30},
        }
        self.runs = runs if runs is not None else {
            'available': True,
            'runs': [{'id': 1, 'started_at': '2026-12-31 02:00:00', 'status': 'skipped_clean', 'status_label': '零变更跳过', 'transferred_bytes_str': '0 B', 'elapsed_sec': 0.2, 'note': 'ok'}],
        }
        self.log = log if log is not None else {'available': True, 'lines': ['INFO started']}
        self.action_res = action_res if action_res is not None else {'available': True, 'ok': True, 'message': 'triggered'}
        self.calls = []

    def get_status(self):
        self.calls.append(('status',))
        return self.status

    def get_runs(self, limit=20):
        self.calls.append(('runs', limit))
        return self.runs

    def get_log_tail(self, lines=60):
        self.calls.append(('log', lines))
        return self.log

    def trigger_action(self, action):
        if action not in ALLOWED_ACTIONS:
            raise ValueError(action)
        self.calls.append(('action', action))
        return self.action_res

    def get_files(self, q='', status='all', limit=120):
        self.calls.append(('files', q, status, limit))
        return {'available': True, 'total': 1, 'items': [{'rel_path': 'a/b.mp4', 'size_mb': 1.0, 'cloud_confirmed': True}]}

    def get_events(self, level='all', date='', limit=200):
        self.calls.append(('events', level, date, limit))
        return {'available': True, 'events': [{'ts': '2026-12-31 02:00:29', 'level': 'INFO', 'category': 'RUNNER', 'message': 'x'}]}

    def public_port(self):
        return 19810


class _FakeUploader:
    class _F:
        def __init__(self, path):
            self.path = path

    def __init__(self):
        self.upload_tasks = {'u-up': {'files': [self._F('D:/rec/a.mp4'), self._F('D:/rec/a.xml')], 'engine': 'rclone', 'status': 'uploading', 'args': {'account': 'cd2'}}}
        self.failed_tasks = {'u-bad': {'files': [self._F('D:/rec/b.mp4')], 'engine': 'rclone', 'args': {'account': 'cd2'}}}


class _FakeEngine:
    def __init__(self):
        self.plugin_dict = {'uploader': {'class': _FakeUploader()}}


class TestWebuiBackupPanel(unittest.TestCase):

    def setUp(self):
        self._cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix='dmr-backup-ui-')
        os.chdir(self.tmp)
        self.api = WebApi(
            (queue.Queue(), queue.Queue()),
            engine=None,
            host='127.0.0.1',
            port=5000,
            force_login=True,
            username='admin',
            password='strong-password-123',
        )
        self.fake = _FakeBackupClient()
        self.api.backup_client = self.fake
        self.app = self.api.create_app()
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()

    def tearDown(self):
        os.chdir(self._cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self):
        r = self.client.post('/login', data={'username': 'admin', 'password': 'strong-password-123'})
        self.assertIn(r.status_code, (200, 302))

    def test_auth_required_for_page_and_apis(self):
        for ep in ('/backup-panel', '/api/backup/status', '/api/backup/runs', '/api/backup/log'):
            r = self.client.get(ep)
            self.assertEqual(r.status_code, 302, ep)
            self.assertIn('/login', r.headers.get('Location', ''))
        rp = self.client.post('/api/backup/action/rescan')
        self.assertEqual(rp.status_code, 302)

    def test_backup_page_and_nav_link_render(self):
        self._login()
        r = self.client.get('/backup-panel')
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        self.assertIn('网盘备份', body)
        self.assertIn('href="/backup-panel"', body)
        self.assertIn('class="nav-ico"', body)
        self.assertIn('data-bk-action="rescan"', body)
        self.assertIn('data-bk-action="verify"', body)
        self.assertIn('data-bk-action="test-notify"', body)

    def test_status_runs_log_endpoints_ok(self):
        self._login()
        rs = self.client.get('/api/backup/status')
        self.assertEqual(rs.status_code, 200)
        ds = rs.get_json()
        self.assertTrue(ds['ok'])
        self.assertIn('dmr_upload', ds)
        self.assertTrue(ds['backupd']['available'])

        rr = self.client.get('/api/backup/runs?limit=5')
        self.assertEqual(rr.status_code, 200)
        self.assertEqual(len(rr.get_json()['runs']), 1)
        self.assertIn(('runs', 5), self.fake.calls)

        rl = self.client.get('/api/backup/log?lines=40')
        self.assertEqual(rl.status_code, 200)
        self.assertEqual(rl.get_json()['lines'], ['INFO started'])
        self.assertIn(('log', 40), self.fake.calls)

    def test_degraded_when_backupd_offline(self):
        self._login()
        self.api.backup_client = _FakeBackupClient(
            status={'available': False, 'error': 'connection refused'},
            action_res={'available': False, 'error': 'connection refused'},
        )
        r = self.client.get('/api/backup/status')
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d['ok'])
        self.assertFalse(d['backupd']['available'])

        ra = self.client.post('/api/backup/action/rescan')
        self.assertEqual(ra.status_code, 502)

    def test_action_whitelist_and_csrf(self):
        self._login()
        for act in ALLOWED_ACTIONS:
            r = self.client.post(f'/api/backup/action/{act}')
            self.assertEqual(r.status_code, 200, act)
            self.assertTrue(r.get_json()['ok'])

        for bad in ('config', 'delete', 'shutdown', 'rm'):
            r = self.client.post(f'/api/backup/action/{bad}')
            self.assertEqual(r.status_code, 400, bad)

        r_csrf = self.client.post(
            '/api/backup/action/rescan',
            headers={'Origin': 'https://evil.example'},
        )
        self.assertEqual(r_csrf.status_code, 403)

    def test_backup_client_url_validation_and_whitelist(self):
        self.assertEqual(resolve_backupd_url('http://127.0.0.1:19810/'), 'http://127.0.0.1:19810')
        with self.assertRaises(ValueError):
            resolve_backupd_url('file:///etc/passwd')
        c = BackupdClient(explicit_url='http://127.0.0.1:19810')
        with self.assertRaises(ValueError):
            c.trigger_action('config')
        self.assertEqual(c.public_port(), 19810)

    def test_files_and_events_proxy(self):
        self._login()
        rf = self.client.get('/api/backup/files?q=mp4&status=confirmed&limit=50')
        self.assertEqual(rf.status_code, 200)
        self.assertEqual(rf.get_json()['total'], 1)
        self.assertIn(('files', 'mp4', 'confirmed', 50), self.fake.calls)
        re_ = self.client.get('/api/backup/events?level=warn&date=2026-12-31')
        self.assertEqual(re_.status_code, 200)
        self.assertIn(('events', 'warn', '2026-12-31', 200), self.fake.calls)
        for ep in ('/api/backup/files', '/api/backup/events', '/backup/'):
            self.client.get('/logout')
            r = self.client.get(ep)
            self.assertEqual(r.status_code, 302, ep)
            self.assertIn('/login', r.headers.get('Location', ''))

    def test_client_sanitizes_files_and_events_params(self):
        c = BackupdClient(explicit_url='http://127.0.0.1:19810')
        seen = []
        c._request_json = lambda method, path, payload=None: seen.append(path) or {'available': True}
        c.get_files(q='x&status=all', status='evil', limit=99999)
        c.get_events(level='debug', date='2026-12-31;drop', limit=-5)
        self.assertIn('status=all', seen[0])
        self.assertIn('limit=500', seen[0])
        self.assertIn('q=x%26status%3Dall', seen[0])
        self.assertIn('level=all', seen[1])
        self.assertIn('date=&', seen[1])
        self.assertIn('limit=1', seen[1])

    def test_full_panel_link_redirects_to_backupd_port(self):
        # 会话 Cookie 按主机隔离：每个 base_url 各登录一次
        for base in ('http://192.168.5.5:5000', 'http://127.0.0.1:5000', 'http://localhost'):
            self.client.post('/login', data={'username': 'admin', 'password': 'strong-password-123'}, base_url=base)
        r = self.client.get('/backup/', base_url='http://192.168.5.5:5000')
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers['Location'], 'http://192.168.5.5:19810/')
        r2 = self.client.get('/backup', base_url='http://127.0.0.1:5000')
        self.assertEqual(r2.headers['Location'], 'http://127.0.0.1:19810/')
        page = self.client.get('/backup-panel').get_data(as_text=True)
        self.assertIn('id="bk-full-link" href="/backup/"', page)

    def test_dmr_upload_items_have_readable_names(self):
        self._login()
        self.api.engine = _FakeEngine()
        d = self.client.get('/api/backup/status').get_json()['dmr_upload']
        self.assertEqual(d['uploading_count'], 1)
        self.assertEqual(d['uploading'][0]['name'], 'a.mp4、a.xml')
        self.assertEqual(d['uploading'][0]['file_count'], 2)
        self.assertEqual(d['failed'][0]['uuid'], 'u-bad')
        self.assertEqual(d['failed'][0]['name'], 'b.mp4')

    def test_action_business_failure_is_passed_through(self):
        self._login()
        self.api.backup_client = _FakeBackupClient(
            action_res={'available': True, 'ok': False, 'http_status': 400, 'error': 'Bark 发送失败'},
        )
        r = self.client.post('/api/backup/action/test-notify')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()['error'], 'Bark 发送失败')

    def test_page_script_has_no_raw_newline_in_string_literal(self):
        # 2026-12-31 首版回归：join('<真换行>') 让整段脚本 SyntaxError，完整面板链接也跟着失效。
        import re
        path = os.path.join(os.path.dirname(__file__), '..', 'DMR', 'WebService', 'templates', 'backup.html')
        with open(path, encoding='utf-8') as f:
            src = f.read()
        script = src[src.index('<script>'):src.index('</script>')]
        self.assertIsNone(re.search(r"\('\r?\n'", script))
        self.assertIsNone(re.search(r'\("\r?\n"', script))
        self.assertNotIn('`', script)  # 保持 ES5：不用模板字符串


if __name__ == '__main__':
    unittest.main()
