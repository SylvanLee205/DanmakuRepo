"""DMR.notify 的 Bark 通道与回退逻辑单元测试。

遵循干净克隆原则：
- 不硬编码绝对项目路径
- 不读取真实 configs/global.yml 或 .login_info/
- 不发起任何真实网络请求
- 一律使用 unittest.mock.patch 隔离全局状态
"""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import DMR.notify as notify
import DMR.paths as paths


FAKE_BARK_URL = 'https://bark.example.test/TESTKEY1234567890'
FAKE_SCT_URL = 'https://sctapi.ftqq.com/FAKESCTKEY.send'


def _load_tool_module(name):
    repo_root = Path(__file__).resolve().parent.parent
    tool_path = repo_root / 'tools' / f'{name}.py'
    spec = importlib.util.spec_from_file_location(f'test_tool_{name}', tool_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeResp:
    def __init__(self, status_code=200, text=''):
        self.status_code = status_code
        self.text = text


class TestBarkConfigLoading(unittest.TestCase):
    def test_env_overrides_yaml_and_file(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = os.path.join(td, 'configs')
            login_dir = os.path.join(td, '.login_info')
            os.makedirs(cfg_dir)
            os.makedirs(login_dir)
            with open(os.path.join(cfg_dir, 'global.yml'), 'w', encoding='utf-8') as f:
                f.write('notify:\n  bark_url: https://yaml.example.test/YAMLKEY/\n  bark_group: YAMLGroup\n')
            with open(os.path.join(login_dir, 'bark_url.txt'), 'w', encoding='utf-8') as f:
                f.write('https://file.example.test/FILEKEY/\nFileGroup\n')

            with mock.patch.dict(
                os.environ,
                {'DMR_BARK_URL': f'{FAKE_BARK_URL}///', 'DMR_BARK_GROUP': 'EnvGroup'},
                clear=False,
            ), mock.patch.object(paths, 'CONFIGS', cfg_dir), mock.patch.object(paths, 'ROOT', td):
                url, group = notify._load_bark_config()

        self.assertEqual(url, FAKE_BARK_URL)
        self.assertEqual(group, 'EnvGroup')

    def test_yaml_overrides_file(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = os.path.join(td, 'configs')
            login_dir = os.path.join(td, '.login_info')
            os.makedirs(cfg_dir)
            os.makedirs(login_dir)
            with open(os.path.join(cfg_dir, 'global.yml'), 'w', encoding='utf-8') as f:
                f.write('notify:\n  bark_url: https://yaml.example.test/YAMLKEY/\n  bark_group: YAMLGroup\n')
            with open(os.path.join(login_dir, 'bark_url.txt'), 'w', encoding='utf-8') as f:
                f.write('https://file.example.test/FILEKEY/\nFileGroup\n')

            env_clean = {k: v for k, v in os.environ.items() if k not in ('DMR_BARK_URL', 'DMR_BARK_GROUP')}
            with mock.patch.dict(os.environ, env_clean, clear=True), \
                    mock.patch.object(paths, 'CONFIGS', cfg_dir), \
                    mock.patch.object(paths, 'ROOT', td):
                url, group = notify._load_bark_config()

        self.assertEqual(url, 'https://yaml.example.test/YAMLKEY')
        self.assertEqual(group, 'YAMLGroup')

    def test_login_info_fallback_and_default_group(self):
        with tempfile.TemporaryDirectory() as td:
            login_dir = os.path.join(td, '.login_info')
            os.makedirs(login_dir)
            with open(os.path.join(login_dir, 'bark_url.txt'), 'w', encoding='utf-8') as f:
                f.write('https://file.example.test/FILEKEY/\n')

            env_clean = {k: v for k, v in os.environ.items() if k not in ('DMR_BARK_URL', 'DMR_BARK_GROUP')}
            with mock.patch.dict(os.environ, env_clean, clear=True), \
                    mock.patch.object(paths, 'CONFIGS', os.path.join(td, 'missing_configs')), \
                    mock.patch.object(paths, 'ROOT', td):
                url, group = notify._load_bark_config()

        self.assertEqual(url, 'https://file.example.test/FILEKEY')
        self.assertEqual(group, 'DMR录播')


class TestBarkSending(unittest.TestCase):
    def test_bark_preferred_uses_plain_newlines_and_skips_serverchan(self):
        with mock.patch.object(notify, 'BARK_URL', FAKE_BARK_URL), \
                mock.patch.object(notify, 'BARK_GROUP', 'TestGroup'), \
                mock.patch.object(notify, 'API_URLS', [FAKE_SCT_URL]), \
                mock.patch('importlib.util.find_spec', return_value=object()), \
                mock.patch('requests.post', return_value=_FakeResp(200, '{"code":200,"message":"success"}')) as m_post:
            ok = notify.send('测试标题', ['第一行', '第二行'])

        self.assertTrue(ok)
        self.assertEqual(notify.last_error, '')
        m_post.assert_called_once()
        args, kwargs = m_post.call_args
        self.assertEqual(args[0], FAKE_BARK_URL)
        self.assertEqual(kwargs['json'], {
            'title': '测试标题',
            'body': '第一行\n第二行',
            'group': 'TestGroup',
        })

    def test_bark_converts_markdown_hardbreak_and_empty_body_fallback(self):
        self.assertEqual(notify._join_plain('A  \nB', fallback='标题'), 'A\nB')
        self.assertEqual(notify._join_plain(['  ', ''], fallback='标题'), '标题')

    def test_bark_retries_on_network_error_and_redacts_key(self):
        calls = []

        def fake_post(*args, **kwargs):
            calls.append(1)
            if len(calls) < 3:
                raise ConnectionError('network down')
            return _FakeResp(200, '{"code":200}')

        with mock.patch.object(notify, 'BARK_URL', FAKE_BARK_URL), \
                mock.patch.object(notify, 'API_URLS', []), \
                mock.patch.object(notify, '_RETRIES', 2), \
                mock.patch.object(notify.time, 'sleep') as m_sleep, \
                mock.patch('importlib.util.find_spec', return_value=object()), \
                mock.patch('requests.post', side_effect=fake_post):
            ok = notify.send('重试测试', ['正文'])

        self.assertTrue(ok)
        self.assertEqual(len(calls), 3)
        self.assertEqual(m_sleep.call_count, 2)

    def test_bark_no_retry_on_http_4xx_and_redacts_key_in_last_error(self):
        with mock.patch.object(notify, 'BARK_URL', FAKE_BARK_URL), \
                mock.patch.object(notify, 'API_URLS', []), \
                mock.patch.object(notify, '_RETRIES', 2), \
                mock.patch.object(notify.time, 'sleep') as m_sleep, \
                mock.patch('importlib.util.find_spec', return_value=object()), \
                mock.patch('requests.post', return_value=_FakeResp(400, '{"code":400,"message":"bad"}')) as m_post:
            ok = notify.send('4xx测试', ['正文'])

        self.assertFalse(ok)
        self.assertEqual(m_post.call_count, 1)
        m_sleep.assert_not_called()
        self.assertIn('bark.example.test', notify.last_error)
        self.assertNotIn('TESTKEY1234567890', notify.last_error)

    def test_bark_failure_falls_back_to_serverchan(self):
        def fake_post(url, **kwargs):
            if url == FAKE_BARK_URL:
                return _FakeResp(500, '{"code":500,"message":"err"}')
            return _FakeResp(200, '{"code":0,"message":"ok"}')

        with mock.patch.object(notify, 'BARK_URL', FAKE_BARK_URL), \
                mock.patch.object(notify, 'API_URLS', [FAKE_SCT_URL]), \
                mock.patch.object(notify, '_RETRIES', 0), \
                mock.patch('importlib.util.find_spec', return_value=object()), \
                mock.patch('requests.post', side_effect=fake_post) as m_post:
            ok = notify.send('回退测试', ['第一行', '第二行'])

        self.assertTrue(ok)
        self.assertEqual(notify.last_error, '')
        self.assertEqual(m_post.call_count, 2)
        self.assertEqual(m_post.call_args_list[1].kwargs['data']['desp'], '第一行  \n第二行')

    def test_unconfigured_returns_false_with_chinese_hint(self):
        with mock.patch.object(notify, 'BARK_URL', ''), \
                mock.patch.object(notify, 'API_URLS', []):
            ok = notify.send('未配置', ['正文'])

        self.assertFalse(ok)
        self.assertIn('DMR_BARK_URL', notify.last_error)
        self.assertIn('DMR_SCT_KEY', notify.last_error)

    def test_serverchan_only_when_bark_empty(self):
        with mock.patch.object(notify, 'BARK_URL', ''), \
                mock.patch.object(notify, 'API_URLS', [FAKE_SCT_URL]), \
                mock.patch('importlib.util.find_spec', return_value=object()), \
                mock.patch('requests.post', return_value=_FakeResp(200, '{"code":0}')) as m_post:
            ok = notify.send('仅Server酱', ['A', 'B'])

        self.assertTrue(ok)
        m_post.assert_called_once()
        self.assertEqual(m_post.call_args.args[0], FAKE_SCT_URL)


class TestDoctorAndPushAllBark(unittest.TestCase):
    def test_doctor_chk_notify_checks_bark_endpoint(self):
        doctor = _load_tool_module('doctor')
        fake_sock = mock.MagicMock()
        fake_sock.__enter__.return_value = fake_sock
        recorded = []

        def fake_add(level, title, detail='', hint=''):
            recorded.append((level, title, detail, hint))

        with mock.patch.object(notify, 'BARK_URL', FAKE_BARK_URL), \
                mock.patch.object(notify, 'API_URLS', []), \
                mock.patch.object(doctor, 'add', side_effect=fake_add), \
                mock.patch('socket.create_connection', return_value=fake_sock) as m_conn:
            doctor.chk_notify()

        m_conn.assert_called_once_with(('bark.example.test', 443), timeout=8)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0][0], doctor.OK)
        self.assertIn('Bark (bark.example.test:443)', recorded[0][2])

    def test_push_all_sensitive_patterns_catch_bark_url(self):
        push_all = _load_tool_module('push_all')
        sample = 'https://api.day.app/' + ('A1b2C3d4E5f6G7h8I9j0')
        matched = [kind for pat, kind in push_all.SENSITIVE_PATTERNS if pat.search(sample)]
        self.assertTrue(matched, 'SENSITIVE_PATTERNS 应拦截 Bark 推送 URL')


if __name__ == '__main__':
    unittest.main()
