# -*- coding: utf-8 -*-
"""WebUI 图形化总控台（Batch 1+2）回归测试。

覆盖：
- /add 命中已停用主播时展示旧名 + 当前抖音昵称 + 恢复启用/改新名恢复按钮
- /tasks/enable 支持 rename_to 改名恢复（同步更新默认输出目录）与开放重定向防护
- settings_store.patch_yaml_lines 保留注释、支持补插与非法值校验
- /settings 表单读写与 /config/edit/global.yml 保持 403
- /api/settings/douyin_cookie 写入/清空脱敏返回
- /config/edit/<task> 双模式表单保存与安全改名
- OpsRunner 白名单与 /api/ops/run + /api/runtime/stop 确认门禁
- tools/open_webui.py build_app_launch_cmd
"""
from __future__ import annotations

import importlib.util
import os
import queue
import tempfile
import unittest
from unittest import mock

import yaml

from unit_tests.support import DMRTestCase


def _load_open_webui():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, 'tools', 'open_webui.py')
    spec = importlib.util.spec_from_file_location('_test_open_webui_gui', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class WebUIGuiHubTestCase(DMRTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.orig_cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.orig_cwd)
        os.makedirs(os.path.join('configs', 'temp'), exist_ok=True)
        os.makedirs('.login_info', exist_ok=True)

        self.global_yml = os.path.join('configs', 'global.yml')
        with open(self.global_yml, 'w', encoding='utf-8') as f:
            f.write(
                '# 顶部说明注释\n'
                'download_args:\n'
                '  live:\n'
                '    segment: 3600  # 分段秒数\n'
                '    stop_wait_time: 120\n'
                '    advanced_video_args:\n'
                '      discard_bad_stream: true\n'
                '      segment_on_resolution_change: true\n'
                '    fontsize: 30\n'
                '    dmrate: 0.2\n'
                '    opacity: 0.84\n'
                '    dmduration: 12\n'
                '    dm_filter:\n'
                '      dm_type: [danmaku, gift]\n'
                'render_args:\n'
                '  dmrender:\n'
                '    source_health_check: true\n'
                '    hw_retry: 2\n'
                '    skip_upload_rule:\n'
                '      enabled: true\n'
                '      skip_landscape: true\n'
                '      skip_require_landscape: true\n'
                '      skip_bitrate_kbps: 2500\n'
                '      skip_fps: 40\n'
                'clean_args_task_default:\n'
                '  dm_video:\n'
                '    delay: 86400  # 24 小时后悔期\n'
                'maintenance:\n'
                '  log_keep_days: 14\n'
                '  disk_guard:\n'
                '    enabled: true\n'
                '    warn_gb: 120\n'
                '    critical_gb: 60\n'
                '    emergency_gb: 20\n'
                '  doctor:\n'
                '    enabled: true\n'
                "    at: '05:00'\n"
            )

        from DMR.WebService.webapi import WebApi
        self.api = WebApi((queue.Queue(), queue.Queue()), engine=None,
                          host='127.0.0.1', port=0, force_login=False)
        self.client = self.api.create_app().test_client()

    def test_patch_yaml_lines_preserves_comments_and_inserts_notify(self):
        from DMR.WebService.settings_store import patch_yaml_lines

        with open(self.global_yml, encoding='utf-8') as f:
            raw = f.read()
        patched = patch_yaml_lines(raw, {
            'download_args.live.segment': 1800,
            'download_args.live.dm_filter.dm_type': ['danmaku'],
            'notify.bark_group': '测试分组',
        })
        self.assertIn('# 顶部说明注释', patched)
        self.assertIn('# 分段秒数', patched)
        self.assertIn('# 24 小时后悔期', patched)
        parsed = yaml.safe_load(patched)
        self.assertEqual(parsed['download_args']['live']['segment'], 1800)
        self.assertEqual(parsed['download_args']['live']['dm_filter']['dm_type'], ['danmaku'])
        self.assertEqual(parsed['notify']['bark_group'], '测试分组')

    def test_settings_page_save_and_global_edit_stays_403(self):
        r_get = self.client.get('/settings')
        self.assertEqual(r_get.status_code, 200)
        self.assertIn('全局设置', r_get.get_data(as_text=True))

        # 无效水位（emergency >= critical）应拒绝保存
        r_bad = self.client.post('/settings', data={
            'segment_min': '60', 'stop_wait_time': '120',
            'fontsize': '30', 'dmrate': '0.2', 'opacity': '0.84', 'dmduration': '12',
            'hw_retry': '2', 'skip_bitrate_kbps': '2500', 'skip_fps': '40',
            'clean_delay_hours': '24', 'warn_gb': '100', 'critical_gb': '50', 'emergency_gb': '60',
            'log_keep_days': '14', 'doctor_at': '05:00',
        }, follow_redirects=True)
        self.assertIn('必须满足', r_bad.get_data(as_text=True))

        # 合法保存
        r_ok = self.client.post('/settings', data={
            'segment_min': '45', 'stop_wait_time': '90',
            'discard_bad_stream': 'on', 'segment_on_resolution_change': 'on',
            'fontsize': '32', 'dmrate': '0.25', 'opacity': '0.9', 'dmduration': '15',
            'gift_enabled': 'on', 'source_health_check': 'on',
            'hw_retry': '3', 'skip_enabled': 'on', 'skip_landscape': 'on',
            'skip_require_landscape': 'on', 'skip_bitrate_kbps': '3000', 'skip_fps': '50',
            'clean_delay_hours': '12', 'disk_guard_enabled': 'on',
            'warn_gb': '150', 'critical_gb': '80', 'emergency_gb': '30',
            'log_keep_days': '21', 'doctor_enabled': 'on', 'doctor_at': '04:30',
            'bark_group': '我的录播',
        }, follow_redirects=True)
        self.assertIn('已保存', r_ok.get_data(as_text=True))
        saved = yaml.safe_load(open(self.global_yml, encoding='utf-8'))
        self.assertEqual(saved['download_args']['live']['segment'], 2700)
        self.assertEqual(saved['clean_args_task_default']['dm_video']['delay'], 43200)
        self.assertEqual(saved['notify']['bark_group'], '我的录播')

        # 源码编辑路由仍禁止直接改 global.yml（保持 403）
        r_403 = self.client.post('/config/edit/global.yml', data={
            'action': 'save', 'new_filename': 'global.yml', 'content': 'a: 1',
        })
        self.assertEqual(r_403.status_code, 403)

    def test_douyin_cookie_api_save_and_clear_without_echoing_secret(self):
        with mock.patch('DMR.WebService.webapi.ROOT', self.tmp.name):
            r1 = self.client.post('/api/settings/douyin_cookie', json={
                'action': 'save',
                'content': 'ttwid=demo_t_val; sessionid=demo_s_val',
            })
            self.assertEqual(r1.status_code, 200)
            d1 = r1.get_json()
            self.assertTrue(d1['ok'])
            self.assertEqual(d1['status']['count'], 2)
            self.assertTrue(d1['status']['has_session'])
            self.assertNotIn('demo_s_val', r1.get_data(as_text=True))

            r2 = self.client.post('/api/settings/douyin_cookie', json={'action': 'clear'})
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.get_json()['status']['count'], 0)

    def test_add_room_disabled_shows_restore_and_enable_renames(self):
        rid = '123456789012'
        old_fp = os.path.join('configs', 'temp', 'DMR-旧手写名.yml')
        with open(old_fp, 'w', encoding='utf-8') as f:
            f.write(
                f"download_args:\n  url: 'https://live.douyin.com/{rid}'\n"
                "  output_dir: './直播回放/原视频/旧手写名'\n"
            )

        with mock.patch('tools.add_room.fetch_name', return_value='最新昵称'):
            r = self.client.post('/add', data={'action': 'preview', 'text': rid})
        body = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('已存在（已停用）', body)
        self.assertIn('恢复启用', body)
        self.assertIn('改用新名恢复', body)
        self.assertIn('最新昵称', body)

        # 改用新名恢复，并验证开放重定向 //evil.com 被拦截回退 /tasks/manage
        r_en = self.client.post('/tasks/enable/DMR-旧手写名.yml', data={
            'rename_to': '最新昵称',
            'next': '//evil.example.com/phish',
        })
        self.assertEqual(r_en.status_code, 302)
        self.assertTrue(r_en.headers['Location'].endswith('/tasks/manage'))
        self.assertFalse(os.path.exists(old_fp))
        new_fp = os.path.join('configs', 'DMR-最新昵称.yml')
        self.assertTrue(os.path.exists(new_fp))
        self.assertIn('./直播回放/原视频/最新昵称', open(new_fp, encoding='utf-8').read())

    def test_task_config_form_edit_and_rename(self):
        fp = os.path.join('configs', 'DMR-甲主播.yml')
        with open(fp, 'w', encoding='utf-8') as f:
            f.write(
                '# 自定义头注释\n'
                'common_event_args:\n'
                '  auto_render: true\n'
                '  auto_upload: true\n'
                '  auto_clean: true\n'
                'download_args:\n'
                '  url: https://live.douyin.com/123456789012\n'
                '  output_dir: ./直播回放/原视频/甲主播\n'
            )

        r_get = self.client.get('/config/edit/DMR-甲主播.yml')
        self.assertEqual(r_get.status_code, 200)
        self.assertIn('可视化表单', r_get.get_data(as_text=True))

        r_post = self.client.post('/config/edit/DMR-甲主播.yml', data={
            'edit_mode': 'form',
            'action': 'save',
            'new_filename': 'DMR-甲主播.yml',
            'url': 'https://live.douyin.com/123456789012',
            'output_dir': './直播回放/原视频/甲主播',
            'auto_render': 'on',
            'auto_upload': 'off',
            'auto_clean': 'inherit',
            'danmaku': 'on',
            'segment': '1800',
            'stop_wait_time': '60',
        })
        self.assertEqual(r_post.status_code, 302)
        saved_txt = open(fp, encoding='utf-8').read()
        self.assertIn('# 自定义头注释', saved_txt)
        parsed = yaml.safe_load(saved_txt)
        self.assertEqual(parsed['common_event_args']['auto_upload'], False)
        self.assertNotIn('auto_clean', parsed['common_event_args'])
        self.assertEqual(parsed['download_args']['segment'], 1800)
        self.assertEqual(parsed['download_args']['stop_wait_time'], 60)

    def test_ops_runner_whitelist_and_stop_confirm_gate(self):
        r_bad = self.client.post('/api/ops/run', json={'tool': 'rm_rf'})
        self.assertEqual(r_bad.status_code, 400)
        self.assertFalse(r_bad.get_json()['ok'])

        r_stop_noconf = self.client.post('/api/runtime/stop', json={})
        self.assertEqual(r_stop_noconf.status_code, 400)

        with mock.patch.object(self.api, 'trigger_stop', return_value={'ok': True, 'message': 'stopped'}) as m_stop:
            r_stop_ok = self.client.post('/api/runtime/stop', json={'confirm': 'yes'})
        self.assertEqual(r_stop_ok.status_code, 200)
        m_stop.assert_called_once()

    def test_open_webui_app_launch_cmd(self):
        ow = _load_open_webui()
        cmd = ow.build_app_launch_cmd('http://127.0.0.1:5000/', browser_exe=r'C:\Edge\msedge.exe')
        self.assertEqual(cmd, [r'C:\Edge\msedge.exe', '--app=http://127.0.0.1:5000/', '--window-size=1280,820'])
        self.assertIsNone(ow.build_app_launch_cmd('http://127.0.0.1:5000/', browser_exe=''))

    def test_patch_yaml_lines_replaces_multiline_flow_lists(self):
        from DMR.WebService.settings_store import patch_yaml_lines

        src = (
            "render_args:\n"
            "  dmrender:\n"
            "    vencoder: hevc_qsv  # 视频编码\n"
            "    vencoder_args: [\n"
            "      '-preset', 'medium',\n"
            "      '-global_quality:v', '30',\n"
            "      '-tag:v', 'hvc1',\n"
            "    ]\n"
            "    aencoder: libopus\n"
            "    aencoder_args: [\n"
            "      '-b:a', '96k',\n"
            "      '-vbr:a', 'on',\n"
            "    ]\n"
            "    output_resize: ~\n"
            "download_args:\n"
            "  live:\n"
            "    outlinecolor: 222222\n"
            "    outlinesize: 0.44\n"
        )
        patched = patch_yaml_lines(src, {
            'render_args.dmrender.vencoder': 'libx265',
            'render_args.dmrender.vencoder_args': ['-preset', 'veryfast', '-crf', '28'],
            'render_args.dmrender.aencoder': 'aac',
            'render_args.dmrender.aencoder_args': ['-b:a', '128k'],
            'download_args.live.outlinecolor': '00ff88',
        })
        self.assertIn('# 视频编码', patched)
        parsed = yaml.safe_load(patched)
        self.assertEqual(parsed['render_args']['dmrender']['vencoder'], 'libx265')
        self.assertEqual(parsed['render_args']['dmrender']['vencoder_args'], ['-preset', 'veryfast', '-crf', '28'])
        self.assertEqual(parsed['render_args']['dmrender']['aencoder'], 'aac')
        self.assertEqual(parsed['render_args']['dmrender']['aencoder_args'], ['-b:a', '128k'])
        self.assertEqual(parsed['render_args']['dmrender']['output_resize'], None)
        self.assertEqual(parsed['download_args']['live']['outlinecolor'], '00ff88')

    def test_settings_save_full_render_and_danmaku_params(self):
        with open(self.global_yml, 'r', encoding='utf-8') as f:
            base = f.read()
        base += (
            "    font: Source Han Sans SC\n"
            "    margin_h: 2\n"
            "    margin_w: 0.14\n"
            "    dst: 12\n"
            "    auto_fontsize: true\n"
            "    outlinecolor: 222222\n"
            "    outlinesize: 0.44\n"
        )
        # 插回 download_args.live 下面而不是 EOF，改用单独结构
        full_yml = (
            "download_args:\n"
            "  live:\n"
            "    segment: 3600\n"
            "    stop_wait_time: 120\n"
            "    advanced_video_args:\n"
            "      discard_bad_stream: true\n"
            "      segment_on_resolution_change: true\n"
            "    font: Source Han Sans SC\n"
            "    fontsize: 30\n"
            "    margin_h: 2\n"
            "    margin_w: 0.14\n"
            "    dmrate: 0.2\n"
            "    dst: 12\n"
            "    dmduration: 12\n"
            "    opacity: 0.84\n"
            "    auto_fontsize: true\n"
            "    outlinecolor: 222222\n"
            "    outlinesize: 0.44\n"
            "    dm_filter:\n"
            "      dm_type: [danmaku, gift]\n"
            "render_args:\n"
            "  dmrender:\n"
            "    vencoder: hevc_qsv\n"
            "    vencoder_args: [\n"
            "      '-preset', 'medium',\n"
            "      '-global_quality:v', '30',\n"
            "    ]\n"
            "    aencoder: libopus\n"
            "    aencoder_args: [\n"
            "      '-b:a', '96k',\n"
            "      '-vbr:a', 'on',\n"
            "    ]\n"
            "    fallback_vencoder: libx265\n"
            "    fallback_vencoder_args: [\n"
            "      '-preset', 'veryfast',\n"
            "      '-crf', '28',\n"
            "    ]\n"
            "    gop_multiplier: 4\n"
            "    source_health_check: true\n"
            "    hw_retry: 2\n"
            "    hw_retry_delay: 60\n"
            "    skip_upload_rule:\n"
            "      enabled: true\n"
            "      skip_landscape: true\n"
            "      skip_require_landscape: true\n"
            "      skip_bitrate_kbps: 2500\n"
            "      skip_fps: 40\n"
            "clean_args_task_default:\n"
            "  dm_video:\n"
            "    delay: 86400\n"
            "maintenance:\n"
            "  log_keep_days: 14\n"
            "  disk_guard:\n"
            "    enabled: true\n"
            "    warn_gb: 120\n"
            "    critical_gb: 60\n"
            "    emergency_gb: 20\n"
            "  doctor:\n"
            "    enabled: true\n"
            "    at: '05:00'\n"
        )
        with open(self.global_yml, 'w', encoding='utf-8') as f:
            f.write(full_yml)

        payload = {
            '_dm_full_form': '1',
            'segment_min': '60', 'stop_wait_time': '120',
            'discard_bad_stream': 'on', 'segment_on_resolution_change': 'on',
            'vencoder': 'hevc_qsv',
            'vencoder_args': '-preset slow\n-global_quality:v 26\n-tag:v hvc1\n-movflags +faststart',
            'aencoder': 'libopus',
            'aencoder_args': '-b:a 128k\n-vbr:a on',
            'fallback_vencoder': 'libx265',
            'fallback_vencoder_args': '-preset veryfast -crf 30',
            'gop_multiplier': '',
            'hw_retry': '3', 'hw_retry_delay': '45',
            'source_health_check': 'on',
            'skip_enabled': 'on', 'skip_landscape': 'on', 'skip_require_landscape': 'on',
            'skip_bitrate_kbps': '2500', 'skip_fps': '40',
            'font': 'Microsoft YaHei', 'fontsize': '34',
            'margin_h': '4', 'margin_w': '-1',
            'dmrate': '0.3', 'dst': '20', 'dmduration': '14', 'opacity': '0.9',
            'outlinecolor': '1a2b3c', 'outlinesize': '1.2',
            'gift_enabled': 'on',
            'clean_delay_hours': '24', 'disk_guard_enabled': 'on',
            'warn_gb': '120', 'critical_gb': '60', 'emergency_gb': '20',
            'log_keep_days': '14', 'doctor_enabled': 'on', 'doctor_at': '05:00',
        }
        r = self.client.post('/settings', data=payload, follow_redirects=True)
        self.assertIn('已保存', r.get_data(as_text=True))
        d = yaml.safe_load(open(self.global_yml, encoding='utf-8'))
        dr = d['render_args']['dmrender']
        dl = d['download_args']['live']
        self.assertEqual(dr['vencoder_args'], ['-preset', 'slow', '-global_quality:v', '26', '-tag:v', 'hvc1', '-movflags', '+faststart'])
        self.assertEqual(dr['aencoder_args'], ['-b:a', '128k', '-vbr:a', 'on'])
        self.assertIsNone(dr['gop_multiplier'])
        self.assertEqual(dr['hw_retry_delay'], 45)
        self.assertEqual(dl['font'], 'Microsoft YaHei')
        self.assertEqual(dl['margin_w'], -1)
        self.assertEqual(dl['outlinecolor'], '1a2b3c')
        self.assertEqual(dl['outlinesize'], 1.2)
        self.assertFalse(dl['auto_fontsize'])

        # 非法 hex 和未闭合引号被拒绝
        bad1 = dict(payload, outlinecolor='zzz123')
        r1 = self.client.post('/settings', data=bad1, follow_redirects=True)
        self.assertIn('6 位十六进制', r1.get_data(as_text=True))
        bad2 = dict(payload, vencoder_args='-preset "unclosed')
        r2 = self.client.post('/settings', data=bad2, follow_redirects=True)
        self.assertIn('引号', r2.get_data(as_text=True))

    def test_index_has_first_screen_quick_ops_and_no_table(self):
        r = self.client.get('/')
        body = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('快捷控制台', body)
        self.assertIn('data-ops="doctor"', body)
        self.assertIn('data-ops="push_apply"', body)
        self.assertIn('data-runtime-action="restart"', body)
        self.assertIn('data-runtime-action="stop"', body)
        self.assertIn('<svg', body)
        self.assertNotIn('<table', body)

    def test_webui_redundancy_cleanup(self):
        # 1. 首页快捷控制台不再重复导航链接 /add、/settings
        home = self.client.get('/').get_data(as_text=True)
        bar_start = home.index('id="home-ops-bar"')
        bar_end = home.index('</div>', bar_start)
        bar_html = home[bar_start:bar_end]
        self.assertNotIn('href="/add"', bar_html)
        self.assertNotIn('href="/settings"', bar_html)
        self.assertEqual(bar_html.count('class="quick-op-btn'), 7)

        # 2. 顶栏导航不再包含 /config，但 /config 路由仍可用
        nav_start = home.index('<div class="nav-links">')
        nav_end = home.index('</div>', nav_start)
        self.assertNotIn('href="/config"', home[nav_start:nav_end])
        self.assertEqual(self.client.get('/config').status_code, 200)

        # 3. 任务管理页提供新建 YAML 入口
        manage = self.client.get('/tasks/manage').get_data(as_text=True)
        self.assertIn('新建 YAML', manage)
        self.assertIn('href="/config/create"', manage)

        # 4. 控制台页常驻显示 ops-panel + 精简状态格（不再折叠）
        console = self.client.get('/console').get_data(as_text=True)
        self.assertNotIn('<h2>运维工具箱</h2>', console)
        self.assertNotIn('class="ops-fold"', console)
        self.assertIn('class="ops-panel"', console)
        for dom_id in ('id="rt-pid"', 'id="rt-hb"', 'id="rt-24h"'):
            self.assertIn(dom_id, console)

        # 5. 任务队列页使用 2x2 tasks-grid 并保留全部队列容器
        tasks = self.client.get('/tasks').get_data(as_text=True)
        self.assertIn('class="tasks-grid"', tasks)
        for dom_id in ('id="render-tasks"', 'id="upload-tasks"', 'id="failed-renders"', 'id="failed-tasks"'):
            self.assertIn(dom_id, tasks)

        # 6. 设置页：顶部锚点导航、6 张独立卡片、三层分割，按钮位置正确
        settings = self.client.get('/settings').get_data(as_text=True)
        self.assertIn('class="anchor-bar"', settings)
        self.assertEqual(settings.count('class="tier-divider"'), 3)
        for sec in ('id="sec-render"', 'id="sec-danmaku"', 'id="sec-storage"',
                    'id="sec-notify"', 'id="sec-cookie"', 'id="sec-env"'):
            self.assertIn(sec, settings)
        sticky_pos = settings.index('class="sticky-save-bar"')
        test_btn_pos = settings.index('id="btn-test-notify"')
        restart_btn_pos = settings.index('id="btn-settings-restart"')
        self.assertLess(test_btn_pos, sticky_pos)
        self.assertGreater(restart_btn_pos, sticky_pos)

        # 7. 登录页品牌名统一为 DanmakuRepo
        login_html = self.client.get('/login').get_data(as_text=True)
        self.assertIn('DanmakuRepo', login_html)
        self.assertNotIn('DanmakuRender 5', login_html)

    def test_ops_open_dir_and_template_placement(self):
        # 1. 非法目录键拒绝
        r_bad = self.client.post('/api/ops/open_dir', json={'key': '../etc'})
        self.assertEqual(r_bad.status_code, 400)
        self.assertFalse(r_bad.get_json()['ok'])

        # 2. 本机请求调用 opener 打开白名单目录
        os.makedirs(os.path.join('直播回放', '原视频'), exist_ok=True)
        from DMR.WebService import ops_runner
        opened_paths = []
        for key in ('root', 'raw_video', 'dm_video', 'configs'):
            res = ops_runner.open_project_dir(
                key, root=self.tmp.name, is_local=True, opener=opened_paths.append,
            )
            self.assertTrue(res['ok'], res)
            self.assertTrue(res['opened'])
            self.assertTrue(os.path.isdir(res['path']))
        self.assertEqual(len(opened_paths), 4)

        # 3. 远程代理请求（Tailscale / X-Forwarded-For）不弹宿主机窗口，仅回显路径
        with mock.patch('DMR.WebService.ops_runner.os.startfile', create=True) as m_start:
            r_remote = self.client.post(
                '/api/ops/open_dir',
                json={'key': 'configs'},
                headers={'X-Forwarded-For': '203.0.113.10'},
            )
            self.assertEqual(r_remote.status_code, 200)
            d_remote = r_remote.get_json()
            self.assertTrue(d_remote['ok'])
            self.assertFalse(d_remote['opened'])
            self.assertIn('configs', d_remote['path'])
            m_start.assert_not_called()

            r_ts = self.client.post(
                '/api/ops/open_dir',
                json={'key': 'root'},
                headers={'Tailscale-User-Login': 'user@example.com'},
            )
            self.assertFalse(r_ts.get_json()['opened'])
            m_start.assert_not_called()

        # 4. 界面位置：首页无 data-open-dir，控制台常驻 ops-panel 内含 4 个目录按钮
        home = self.client.get('/').get_data(as_text=True)
        self.assertNotIn('data-open-dir', home)
        console = self.client.get('/console').get_data(as_text=True)
        panel_start = console.index('class="ops-panel"')
        panel_html = console[panel_start:console.index('id="ops-output-wrap"', panel_start)]
        self.assertIn('id="ops-dir-bar"', panel_html)
        for key in ('root', 'raw_video', 'dm_video', 'configs'):
            self.assertIn(f'data-open-dir="{key}"', panel_html)

        # 5. 设置页含环境版本与组件更新卡片
        settings = self.client.get('/settings').get_data(as_text=True)
        self.assertIn('id="env-ops-bar"', settings)
        self.assertIn('data-ops="update_ffmpeg"', settings)
        self.assertIn('data-ops="update_deps"', settings)

    def test_runtime_env_api_and_update_runtime_script(self):
        import zipfile
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        mod_path = os.path.join(root, 'tools', 'update_runtime.py')
        spec = importlib.util.spec_from_file_location('_test_update_runtime', mod_path)
        ur = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ur)

        # /api/runtime/env 结构正常
        r_env = self.client.get('/api/runtime/env')
        self.assertEqual(r_env.status_code, 200)
        d_env = r_env.get_json()
        self.assertTrue(d_env['ok'])
        self.assertIn('python', d_env)
        self.assertIn('platform', d_env)
        self.assertIn('ffmpeg', d_env['tools'])

        # Linux 模拟下 update_ffmpeg 仅提示 apt 并返回 0
        self.assertEqual(ur.update_ffmpeg(self.tmp.name, platform_name='linux'), 0)

        # Windows 模拟下完成校验、备份旧版与原子落盘
        tools_dir = os.path.join(self.tmp.name, 'tools')
        os.makedirs(tools_dir, exist_ok=True)
        with open(os.path.join(tools_dir, 'ffmpeg.exe'), 'wb') as f:
            f.write(b'old-ffmpeg')
        with open(os.path.join(tools_dir, 'ffprobe.exe'), 'wb') as f:
            f.write(b'old-ffprobe')

        def fake_download(_url, dst):
            with zipfile.ZipFile(dst, 'w') as zf:
                zf.writestr('ffmpeg-new/bin/ffmpeg.exe', b'new-ffmpeg')
                zf.writestr('ffmpeg-new/bin/ffprobe.exe', b'new-ffprobe')

        def fake_probe(exe, args, timeout=12):
            if exe.lower().endswith('ffprobe.exe'):
                return 0, 'ffprobe version 9.9.9\n'
            if '-f' in args and 'mpegts' in args:
                return 0, ''
            return 0, 'ffmpeg version 9.9.9\nconfiguration: --enable-libass --enable-libopus --enable-libsvtav1 --enable-schannel\n'

        with mock.patch.object(ur, '_find_busy_tool_pids', return_value=[]), \
             mock.patch.object(ur, '_probe_full_output', side_effect=fake_probe):
            rc = ur.update_ffmpeg(
                self.tmp.name,
                platform_name='win32',
                download_fn=fake_download,
            )
        self.assertEqual(rc, 0)
        with open(os.path.join(tools_dir, 'ffmpeg.exe'), 'rb') as f:
            self.assertEqual(f.read(), b'new-ffmpeg')
        backup_root = os.path.join(self.tmp.name, 'backups', 'tools_backup')
        self.assertTrue(os.path.isdir(backup_root))
        baks = os.listdir(backup_root)
        self.assertEqual(len(baks), 1)
        with open(os.path.join(backup_root, baks[0], 'ffmpeg.exe'), 'rb') as f:
            self.assertEqual(f.read(), b'old-ffmpeg')

        # BtbN 稳定分支解析优先排在首位（兼容尾部版本号如 -9.1）
        fake_resp = mock.Mock()
        fake_resp.json.return_value = {
            'assets': [
                {'name': 'ffmpeg-n8.1-latest-win64-gpl-8.1.zip', 'browser_download_url': 'https://example.com/n8.1.zip'},
                {'name': 'ffmpeg-n9.1-latest-win64-gpl-9.1.zip', 'browser_download_url': 'https://example.com/n9.1.zip'},
                {'name': 'ffmpeg-n9.1-latest-win64-lgpl-9.1.zip', 'browser_download_url': 'https://example.com/lgpl.zip'},
            ]
        }
        fake_resp.raise_for_status.return_value = None
        with mock.patch('requests.get', return_value=fake_resp):
            urls = ur._resolve_btbn_gpl_urls()
        self.assertEqual(urls[0], 'https://example.com/n9.1.zip')

        # update_pip_deps --dry-run 正常返回 0
        with open(os.path.join(self.tmp.name, 'requirements.txt'), 'w', encoding='utf-8') as f:
            f.write('requests\n')
        self.assertEqual(ur.update_pip_deps(self.tmp.name, dry_run=True), 0)

    def test_ffmpeg_thread_queue_size_compat(self):
        from DMR.Downloader import ffmpeg as ff_mod

        stream = ['-rw_timeout', '15000000', '-thread_queue_size', '1024', '-probesize', '50000000']
        output = ['-c', 'copy', '-avoid_negative_ts', '1']

        # FFmpeg <= 9.0：原样保留在输入端
        s1, o1 = ff_mod._adapt_thread_queue_size_args(stream, output, input_supported=True)
        self.assertEqual(s1, stream)
        self.assertEqual(o1, output)

        # FFmpeg >= 9.1：从输入端移除并迁移至输出端
        s2, o2 = ff_mod._adapt_thread_queue_size_args(stream, output, input_supported=False)
        self.assertNotIn('-thread_queue_size', s2)
        self.assertEqual(s2, ['-rw_timeout', '15000000', '-probesize', '50000000'])
        self.assertEqual(o2[:2], ['-thread_queue_size', '1024'])

        # 输出端已自带时不再重复插入
        s3, o3 = ff_mod._adapt_thread_queue_size_args(stream, ['-thread_queue_size', '256', '-c', 'copy'], input_supported=False)
        self.assertNotIn('-thread_queue_size', s3)
        self.assertEqual(o3.count('-thread_queue_size'), 1)

        # 探测失败（非 0）返回 False，成功返回 True
        ff_mod._INPUT_TQS_CACHE.clear()
        with mock.patch.object(ff_mod.subprocess, 'run', return_value=mock.Mock(returncode=234)):
            self.assertFalse(ff_mod._supports_input_thread_queue_size('/fake/ff91'))
        with mock.patch.object(ff_mod.subprocess, 'run', return_value=mock.Mock(returncode=0)):
            self.assertTrue(ff_mod._supports_input_thread_queue_size('/fake/ff90'))
        ff_mod._INPUT_TQS_CACHE.clear()

    def test_open_webui_linux_browser_detection(self):
        ow = _load_open_webui()
        with mock.patch.object(ow.sys, 'platform', 'linux'), \
             mock.patch.object(ow.shutil, 'which', side_effect=lambda name: '/usr/bin/chromium' if name == 'chromium' else None), \
             mock.patch.object(ow.os.path, 'isfile', side_effect=lambda p: p == '/usr/bin/chromium'):
            self.assertEqual(ow.find_app_browser(), '/usr/bin/chromium')
            cmd = ow.build_app_launch_cmd('http://127.0.0.1:5000/')
            self.assertEqual(cmd, ['/usr/bin/chromium', '--app=http://127.0.0.1:5000/', '--window-size=1280,820'])


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
