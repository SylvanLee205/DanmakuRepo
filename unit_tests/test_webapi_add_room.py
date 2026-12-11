"""WebUI「加主播 / 任务管理」的单元测试。

覆盖 2026-12-09 新增的四个路由：

    /add                    粘贴分享文本 → 写 configs/DMR-<主播>.yml
    /tasks/manage           列出启用 + 停用任务
    /tasks/disable|enable   在 configs/ 与 configs/temp/ 之间移动（不删除）
    /tasks/remove           要求二次确认才删

设计约束（都来自实际踩过的坑）：

* **停用必须是移动而非删除** —— 用户误点后还能救回来。
* **删除必须带 confirm=yes** —— 手机屏幕小，误触概率高。
* **所有文件名走 safe_config_name** —— 2026-11-16 审出的路径穿越漏洞。
* **写盘必须原子** —— DMR 热加载 configs/，半份 YAML 会让任务消失。
* 测试全程在临时目录里造 configs/，绝不碰真实配置。
"""
from __future__ import annotations

import os
import queue
import shutil
import tempfile
import unittest

import yaml

from DMR.WebService import webapi as webapi_mod
from DMR.WebService.webapi import WebApi


def _pipe():
    return (queue.Queue(), queue.Queue())


# 一份格式正确的任务配置
GOOD_TASK = """download_args:
  dltype: live
  url: 'https://live.douyin.com/123456789012'
  output_dir: ./直播回放/原视频/测试主播
"""


class WebApiTestBase(unittest.TestCase):
    """每个用例一份干净的临时 configs/。"""

    def setUp(self):
        self._cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix='dmr_webui_test_')
        os.makedirs(os.path.join(self.tmp, 'configs'), exist_ok=True)
        os.makedirs(os.path.join(self.tmp, 'configs', 'temp'), exist_ok=True)
        os.chdir(self.tmp)

        # 相对路径依赖 cwd，必须在 chdir 之后再建 app
        api = WebApi(_pipe(), host='127.0.0.1', port=5000,
                     force_login=True, username='admin',
                     password='test-pw-123')
        app = api.create_app()
        app.config['TESTING'] = True
        self.app = app
        self.client = app.test_client()
        self.client.post('/login',
                         data={'username': 'admin',
                               'password': 'test-pw-123'})

    def tearDown(self):
        os.chdir(self._cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ── 辅助 ────────────────────────────────────────────────
    def write_task(self, filename, content=GOOD_TASK, disabled=False):
        d = os.path.join('configs', 'temp') if disabled else 'configs'
        p = os.path.join(d, filename)
        with open(p, 'w', encoding='utf-8') as f:
            f.write(content)
        return p


class TestAddRoomRoute(WebApiTestBase):

    def test_page_renders(self):
        r = self.client.get('/add')
        self.assertEqual(r.status_code, 200)
        self.assertIn('加主播', r.get_data(as_text=True))

    def test_preview_does_not_write(self):
        """预览模式绝不能落盘 —— 粘错一个字不该多出一个任务。"""
        r = self.client.post('/add', data={
            'text': 'https://live.douyin.com/123456789012',
            'action': 'preview'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            [f for f in os.listdir('configs') if f.startswith('DMR-')], [],
            '预览模式下不应生成任何配置文件')

    def test_preview_shows_rid(self):
        r = self.client.post('/add', data={
            'text': 'https://live.douyin.com/123456789012',
            'action': 'preview'})
        self.assertIn('123456789012', r.get_data(as_text=True))

    def test_existing_room_is_flagged(self):
        """已存在的房间号不能被重复添加。"""
        self.write_task('DMR-已有主播.yml')
        r = self.client.post('/add', data={
            'text': 'https://live.douyin.com/123456789012',
            'action': 'write'}, follow_redirects=True)
        self.assertIn('已存在', r.get_data(as_text=True))
        names = [f for f in os.listdir('configs') if f.startswith('DMR-')]
        self.assertEqual(len(names), 1, '不应写入重复任务，实际=%r' % names)

    def test_existing_disabled_is_flagged(self):
        """已停用（在 temp/ 里）的也算已存在，不能悄悄复活或重复写。"""
        self.write_task('DMR-停用主播.yml', disabled=True)
        r = self.client.post('/add', data={
            'text': 'https://live.douyin.com/123456789012',
            'action': 'write'}, follow_redirects=True)
        self.assertIn('已停用', r.get_data(as_text=True))
        self.assertEqual(
            [f for f in os.listdir('configs') if f.startswith('DMR-')], [])

    def test_empty_input_is_benign(self):
        r = self.client.post('/add', data={'text': '', 'action': 'preview'})
        self.assertEqual(r.status_code, 200)

    def test_write_creates_valid_yaml(self):
        """落盘的文件必须是能解析的 YAML，且 url 指向真实房间。

        用 monkeypatch 顶掉联网抓主播名，保证用例可离线跑。
        """
        import tools.add_room as add_room

        orig = add_room.fetch_name
        add_room.fetch_name = lambda rid: '测试主播'
        try:
            r = self.client.post('/add', data={
                'text': 'https://live.douyin.com/123456789012',
                'action': 'write'}, follow_redirects=True)
            self.assertIn('已添加', r.get_data(as_text=True))
        finally:
            add_room.fetch_name = orig

        path = os.path.join('configs', 'DMR-测试主播.yml')
        self.assertTrue(os.path.exists(path), '未生成配置文件')
        with open(path, encoding='utf-8') as f:
            data = yaml.safe_load(f)
        self.assertEqual(data['download_args']['url'],
                         'https://live.douyin.com/123456789012')
        self.assertEqual(data['download_args']['dltype'], 'live')

    def test_write_uses_rid_when_name_unavailable(self):
        """取不到主播名时用房间号做文件名，不能写个空名字。"""
        import tools.add_room as add_room

        orig = add_room.fetch_name
        add_room.fetch_name = lambda rid: ''
        try:
            self.client.post('/add', data={
                'text': 'https://live.douyin.com/123456789012',
                'action': 'write'}, follow_redirects=True)
        finally:
            add_room.fetch_name = orig

        self.assertTrue(
            os.path.exists(os.path.join('configs',
                                        'DMR-123456789012.yml')),
            '取不到主播名时应回退用房间号')


class TestTasksManageRoute(WebApiTestBase):

    def test_lists_active_and_disabled(self):
        self.write_task('DMR-启用中.yml')
        self.write_task('DMR-已停用.yml', disabled=True)
        r = self.client.get('/tasks/manage')
        body = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('启用中', body)
        self.assertIn('已停用', body)

    def test_broken_yaml_is_marked(self):
        """坏配置要标出来，否则用户只看到"任务不见了"无从排查。"""
        self.write_task('DMR-坏配置.yml', content='download_args: [unclosed\n')
        body = self.client.get('/tasks/manage').get_data(as_text=True)
        self.assertIn('配置解析失败', body)


class TestDisableEnable(WebApiTestBase):

    def test_disable_moves_not_deletes(self):
        """停用 = 移到 temp/，原文件必须还在（只是换目录）。"""
        self.write_task('DMR-某主播.yml')
        self.client.post('/tasks/disable/DMR-某主播.yml')
        self.assertFalse(os.path.exists('configs/DMR-某主播.yml'))
        self.assertTrue(os.path.exists('configs/temp/DMR-某主播.yml'),
                        '停用后文件应保存在 configs/temp/，不能丢')

    def test_disable_then_enable_roundtrip(self):
        self.write_task('DMR-某主播.yml')
        self.client.post('/tasks/disable/DMR-某主播.yml')
        self.client.post('/tasks/enable/DMR-某主播.yml')
        self.assertTrue(os.path.exists('configs/DMR-某主播.yml'),
                        '启用后文件应回到 configs/')
        self.assertFalse(os.path.exists('configs/temp/DMR-某主播.yml'))

    def test_disable_does_not_overwrite_existing_temp_file(self):
        """temp/ 里已有同名文件时不能覆盖 —— 旧的那份可能是用户留的底稿。"""
        self.write_task('DMR-同名.yml', content=GOOD_TASK)
        self.write_task('DMR-同名.yml', content=GOOD_TASK.replace(
            '123456789012', '222222222'), disabled=True)
        self.client.post('/tasks/disable/DMR-同名.yml')
        files = os.listdir('configs/temp')
        self.assertGreaterEqual(len(files), 2,
                                '撞名时应加时间戳另存，不能覆盖，实际=%r' % files)

    def test_disable_missing_file_is_reported(self):
        r = self.client.post('/tasks/disable/DMR-不存在.yml',
                             follow_redirects=True)
        self.assertIn('不存在', r.get_data(as_text=True))

    def test_enable_when_target_exists_is_refused(self):
        """configs/ 里已有同名文件时不能覆盖（那是一个正在跑的任务）。"""
        self.write_task('DMR-冲突.yml')
        self.write_task('DMR-冲突.yml', disabled=True)
        r = self.client.post('/tasks/enable/DMR-冲突.yml',
                             follow_redirects=True)
        self.assertIn('已存在', r.get_data(as_text=True))


class TestRemoveRequiresConfirm(WebApiTestBase):

    def test_without_confirm_is_refused(self):
        """不带 confirm=yes 的 POST 必须拒绝（防误触）。"""
        self.write_task('DMR-某主播.yml')
        r = self.client.post('/tasks/remove/DMR-某主播.yml',
                             follow_redirects=True)
        self.assertTrue(os.path.exists('configs/DMR-某主播.yml'),
                        '未确认就删除了文件')
        self.assertIn('二次确认', r.get_data(as_text=True))

    def test_with_confirm_removes(self):
        self.write_task('DMR-某主播.yml')
        self.client.post('/tasks/remove/DMR-某主播.yml',
                         data={'confirm': 'yes'})
        self.assertFalse(os.path.exists('configs/DMR-某主播.yml'))

    def test_removes_disabled_copy_too(self):
        self.write_task('DMR-某主播.yml', disabled=True)
        self.client.post('/tasks/remove/DMR-某主播.yml',
                         data={'confirm': 'yes'})
        self.assertFalse(os.path.exists('configs/temp/DMR-某主播.yml'))

    def test_removes_leftover_tmp(self):
        """崩溃留下的 xxx.yml.tmp 应顺手清掉，不留垃圾。"""
        self.write_task('DMR-某主播.yml')
        with open(os.path.join('configs', 'DMR-某主播.yml.tmp'),
                  'w', encoding='utf-8') as f:
            f.write('half')
        self.client.post('/tasks/remove/DMR-某主播.yml',
                         data={'confirm': 'yes'})
        self.assertFalse(os.path.exists('configs/DMR-某主播.yml.tmp'))


class TestDisableSuffixRoundTrip(WebApiTestBase):
    """停用撞名加的时间戳后缀，启用时必须摘掉。

    ★ 2026-12-11：DMR 的任务名 = 文件名去掉 ``DMR-`` 前缀。
    停用时若 temp/ 已有同名文件，会存成 ``DMR-xxx-20261211190000.yml``；
    直接「启用」会让任务名变成 ``xxx-20261211190000``，
    ``logs/dmr_state.db`` 里按任务名记的录制进度/待上传队列全部对不上。
    """

    def test_suffix_stripped_on_enable(self):
        ts_name = 'DMR-某主播-20261211190000.yml'
        self.write_task(ts_name, disabled=True)
        r = self.client.post('/tasks/enable/%s' % ts_name,
                             follow_redirects=True)
        self.assertTrue(os.path.exists('configs/DMR-某主播.yml'),
                        '启用后应恢复成原名 DMR-某主播.yml')
        self.assertFalse(os.path.exists('configs/%s' % ts_name))
        self.assertIn('原名', r.get_data(as_text=True))

    def test_suffix_not_stripped_for_legit_name(self):
        """正常名字里的数字不能被误当成时间戳后缀。"""
        self.write_task('DMR-主播2026.yml', disabled=True)
        self.client.post('/tasks/enable/DMR-主播2026.yml')
        self.assertTrue(os.path.exists('configs/DMR-主播2026.yml'),
                        '14 位纯数字才算时间戳，主播2026 不该被动')

    def test_suffix_stripped_but_target_busy(self):
        """摘掉后缀后撞上正在跑的任务 → 必须拒绝，不能覆盖。"""
        self.write_task('DMR-某主播.yml', content=GOOD_TASK)
        self.write_task('DMR-某主播-20261211190000.yml', disabled=True)
        r = self.client.post('/tasks/enable/DMR-某主播-20261211190000.yml',
                             follow_redirects=True)
        self.assertIn('已存在', r.get_data(as_text=True))
        self.assertTrue(os.path.exists('configs/DMR-某主播.yml'))
        self.assertTrue(os.path.exists('configs/temp/DMR-某主播-20261211190000.yml'))


class TestEditDisabledTask(WebApiTestBase):
    """已停用任务的「编辑」链接必须能用，而且保存回 temp/。

    ★ 2026-12-11 修：``config_edit`` 原来只查 ``configs/``，
    任务管理页给停用任务也生成了「编辑」链接 → 一点就 File not found。
    """

    def test_can_open_disabled_task(self):
        self.write_task('DMR-已停.yml', disabled=True)
        r = self.client.get('/config/edit/DMR-已停.yml')
        self.assertEqual(r.status_code, 200)
        self.assertIn('123456789012', r.get_data(as_text=True))

    def test_edit_disabled_stays_in_temp(self):
        """编辑停用任务后仍留在 temp/，不会被偷偷启用。"""
        self.write_task('DMR-已停.yml', disabled=True)
        self.client.post('/config/edit/DMR-已停.yml', data={
            'content': GOOD_TASK.replace('123456789012', '222222222'),
            'action': 'save',
        })
        self.assertTrue(os.path.exists('configs/temp/DMR-已停.yml'),
                        '保存应写回 temp/，不启用')
        self.assertFalse(os.path.exists('configs/DMR-已停.yml'),
                         '不能把停用任务写到启用区')
        with open('configs/temp/DMR-已停.yml', encoding='utf-8') as f:
            self.assertIn('222222222', f.read())

    def test_rename_removes_old_file(self):
        """改名保存后旧文件必须删掉，否则同房间会录两遍。"""
        self.write_task('DMR-旧名.yml')
        self.client.post('/config/edit/DMR-旧名.yml', data={
            'content': GOOD_TASK, 'action': 'save',
            'new_filename': 'DMR-新名.yml',
        })
        self.assertTrue(os.path.exists('configs/DMR-新名.yml'))
        self.assertFalse(os.path.exists('configs/DMR-旧名.yml'),
                         '改名后旧文件残留 → DMR 会当成两个任务')

    def test_rename_into_busy_name_is_refused(self):
        """改名目标已存在 → 拒绝，两个文件都不能被动。"""
        self.write_task('DMR-旧名.yml')
        self.write_task('DMR-占用.yml')
        r = self.client.post('/config/edit/DMR-旧名.yml', data={
            'content': GOOD_TASK, 'action': 'save',
            'new_filename': 'DMR-占用.yml',
        }, follow_redirects=True)
        self.assertIn('已存在', r.get_data(as_text=True))
        self.assertTrue(os.path.exists('configs/DMR-旧名.yml'))
        self.assertTrue(os.path.exists('configs/DMR-占用.yml'))

    def test_missing_task_still_reports(self):
        r = self.client.get('/config/edit/DMR-真的没有.yml',
                            follow_redirects=True)
        self.assertIn('not found', r.get_data(as_text=True))


class TestPathTraversalGuard(WebApiTestBase):
    """所有新路由的文件名都必须经过 safe_config_name。

    2026-11-16 审出的漏洞：``/config/delete/..%5C..%5Cxxx`` 会被 Flask
    解码成 ``..\\..\\xxx``，``os.path.join('configs', ...)`` 于是逃出目录。
    """

    def test_traversal_in_remove(self):
        self.write_task('DMR-某主播.yml')
        self.client.post('/tasks/remove/..%5Cglobal.yml',
                         data={'confirm': 'yes'})
        self.assertFalse(os.path.exists('global.yml'),
                         '路径穿越未被拦截')

    def test_traversal_in_disable(self):
        self.client.post('/tasks/disable/..%5Cevil.yml')
        self.assertFalse(os.path.exists('evil.yml'))

    def test_traversal_in_enable(self):
        self.client.post('/tasks/enable/..%5Cevil2.yml')
        self.assertFalse(os.path.exists('evil2.yml'))

    def test_safe_config_name_rejects_separators(self):
        for bad in ('../x.yml', 'a/b.yml', 'a\\b.yml', '', '.', '..'):
            self.assertIsNone(webapi_mod.safe_config_name(bad),
                              '%r 应被拒绝' % bad)

    def test_safe_config_name_accepts_normal(self):
        self.assertEqual(
            webapi_mod.safe_config_name('DMR-某主播.yml'),
            'DMR-某主播.yml')


class TestAtomicWrite(unittest.TestCase):

    def test_no_tmp_file_left(self):
        """原子写结束后不应留下 .tmp 残file。"""
        tmp = tempfile.mkdtemp()
        try:
            p = os.path.join(tmp, 'x.yml')
            webapi_mod._atomic_write_text(p, 'a: 1\n')
            self.assertEqual(os.listdir(tmp), ['x.yml'])
            with open(p, encoding='utf-8') as f:
                self.assertEqual(f.read(), 'a: 1\n')
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestTaskMeta(WebApiTestBase):

    def test_reads_rid_from_url(self):
        p = self.write_task('DMR-x.yml')
        meta = webapi_mod._read_task_meta(p)
        self.assertTrue(meta['ok'])
        self.assertEqual(meta['rid'], '123456789012')
        self.assertEqual(meta['dltype'], 'live')

    def test_broken_file_returns_not_ok(self):
        p = self.write_task('DMR-bad.yml', content='a: [\n')
        meta = webapi_mod._read_task_meta(p)
        self.assertFalse(meta['ok'])
        self.assertIn('error', meta)


if __name__ == '__main__':
    unittest.main()
