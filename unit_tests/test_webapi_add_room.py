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


class TestMobileLayoutWiring(WebApiTestBase):
    """小屏布局的接线检查。

    2026-12-11 两次手机截图暴露的问题，根因都不在 CSS 本身，而在
    「CSS 写好了、模板没接线」，以及「表格被硬压成窄列」：

        第一轮：概况页徽章折行、任务管理页一大块空行 + 后三列被推远 +
                必须横向滑、配置页「编辑/删除」错位。
        第二轮：任务管理 / 配置页的「操作」独占一行、左边空一大半；
                概况页 40 多个任务不排序，开播的埋在中间翻不到。

    最终方案不再和 <table> 较劲 —— 窄屏下表格只能整张压窄或横向滚动，
    改不成卡片。改成 div + CSS grid：
        概况页   → 两行式卡片列表（名字+状态 / 时长·平台·链接），
                   已开播排前、未开播默认收起
        管理两页 → 桌面 4 列 / 手机 2 列（左信息、右操作）

    这些断言防的是「下次改模板又退回表格 / 又丢掉隐藏逻辑」。
    """

    @staticmethod
    def _template_src(name):
        d = os.path.dirname(os.path.abspath(webapi_mod.__file__))
        with open(os.path.join(d, 'templates', name), encoding='utf-8') as f:
            return f.read()

    def _page(self, path):
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200, path)
        return r.get_data(as_text=True)

    # ── 概况页：排序 + 收起未开播 ──────────────────────────────

    def test_sort_recording_tasks_puts_live_first(self):
        """核心诉求：一眼看到谁在播。不能靠字典序把开播的埋中间。"""
        tasks = [
            {'name': 'z主播', 'status': 0},
            {'name': 'a主播', 'status': 0},
            {'name': 'm主播', 'status': 1},
        ]
        out = webapi_mod.sort_recording_tasks(tasks)
        self.assertEqual([t['name'] for t in out], ['m主播', 'a主播', 'z主播'],
                         '开播的必须排第一，其余按名字')

    def test_sort_is_stable_for_same_status(self):
        """状态相同的顺序必须稳定，否则概况页每秒重排会看到卡片来回跳。"""
        tasks = [{'name': n, 'status': 0} for n in ('b', 'a', 'c')]
        first = [t['name'] for t in webapi_mod.sort_recording_tasks(tasks)]
        for _ in range(3):
            again = [t['name'] for t in webapi_mod.sort_recording_tasks(tasks)]
            self.assertEqual(first, again)
        self.assertEqual(first, ['a', 'b', 'c'])

    def test_sort_handles_missing_name(self):
        """name 缺失也不能抛异常（坏配置解析失败时字段可能没有）。"""
        out = webapi_mod.sort_recording_tasks([
            {'status': 1}, {'name': 'x', 'status': 0}])
        self.assertEqual(len(out), 2)

    def test_index_uses_card_list_not_table(self):
        """概况页不再是表格：一行一张卡片，两行内容。"""
        src = self._template_src('index.html')
        self.assertNotIn('<table', src, '概况页已改成卡片列表，不该再有 table')
        self.assertIn('live-item', src)
        self.assertIn('live-name', src)
        self.assertIn('live-dur', src)
        self.assertIn('live-link', src)

    def test_index_hides_idle_by_default(self):
        """未开播默认收起 —— 47 个任务里通常只有 2~3 个在播。"""
        src = self._template_src('index.html')
        self.assertIn('hide-idle', src, '缺少「收起未开播」的样式钩子')
        self.assertIn('_showIdle = false', src, '默认必须是收起状态')
        self.assertIn('toggle-idle', src, '缺少展开/收起按钮')

    def test_index_js_render_keeps_structure(self):
        """卡片是被 JS 每秒重建的：模板字符串漏字段会一秒后变形。"""
        src = self._template_src('index.html')
        # 静态渲染 + renderTasks() 各一份
        self.assertEqual(src.count('live-name'), 2,
                         '静态模板与 renderTasks() 都要输出 live-name')
        self.assertEqual(src.count('status-running'), 1)
        self.assertIn("esc(t.name)", src, '重渲染必须转义主播名')

    def test_index_shows_live_count(self):
        src = self._template_src('index.html')
        self.assertIn('live-count', src, '缺少「在播 / 总数」计数')

    # ── 管理两页：行式网格 ────────────────────────────────────

    def test_tasks_manage_uses_row_grid(self):
        self.write_task('DMR-主播甲.yml')
        html = self._page('/tasks/manage')
        self.assertIn('class="rows"', html)
        self.assertIn('class="row"', html)
        self.assertIn('c-actions', html, '操作要贴在行的右侧，不能独占一行')
        self.assertNotIn('<table', html, '任务管理已改成行式网格')
        self.assertNotIn('white-space:nowrap', html,
                         '内联 nowrap 会压过媒体查询，把整页撑宽')

    def test_config_list_uses_row_grid(self):
        self.write_task('DMR-主播甲.yml')
        html = self._page('/config')
        self.assertIn('class="rows"', html)
        self.assertIn('row-3', html, '配置页是三列版网格')
        self.assertIn('c-file', html)
        self.assertIn('c-actions', html)
        self.assertNotIn('<table', html)

    def test_disabled_task_row_also_wired(self):
        """停用任务行走同一段模板，也要有状态徽章和操作列。"""
        self.write_task('DMR-主播乙.yml', disabled=True)
        html = self._page('/tasks/manage')
        self.assertIn('已停用', html)
        self.assertIn('c-actions', html)
        self.assertIn('c-status', html)

    def test_search_filter_targets_rows(self):
        """搜索框按 data-search 过滤 .row —— 结构改了要同步改选择器，
        否则搜索框会静默失效（最难看出来的那种 bug）。"""
        src = self._template_src('tasks_manage.html')
        self.assertIn('data-search=', src)
        self.assertIn(".row[data-search]", src,
                      '过滤用的选择器必须和行元素一致')

    # ── 样式表关键规则 ────────────────────────────────────────

    def test_disabled_rows_can_be_hidden(self):
        """110 个已停用的配置会把 49 个在跑的埋掉一千多屏。

        data-disabled 是模板产出、JS 读取的契约：
        少写一边，勾选框就是死的 —— 而且不会报错，最难发现。
        """
        src = self._template_src('tasks_manage.html')
        self.assertIn('data-disabled=', src, '模板必须给每行标出启用/停用')
        self.assertIn("el.dataset.disabled === '1'", src,
                      '过滤逻辑读的字段要和模板写的一致')
        self.assertIn('id="hide-disabled"', src, '缺少「隐藏已停用」开关')

    def test_stylesheet_has_layout_rules(self):
        css = self._page('/static/style.css')
        for needle, why in (
            ('.live-item', '概况页卡片'),
            ('.live-list.hide-idle .is-idle', '未开播收起规则'),
            ('.rows', '行式网格容器'),
            ('.row .c-actions', '手机端操作贴右侧'),
            ('white-space: nowrap', '徽章/操作不折行'),
            ('overflow-wrap: anywhere', '长文件名不撑破卡片'),
            ('.toolbar', '搜索框与隐藏开关同一行'),
        ):
            self.assertIn(needle, css, f'style.css 缺少：{why}')

    def test_live_list_wraps_to_columns_on_wide_screen(self):
        """桌面上一张卡片横跨 970px，右边大半是空的。
        宽屏改多列，展开 46 个未开播时也不用滚十几屏。"""
        css = self._page('/static/style.css')
        self.assertIn('repeat(auto-fill, minmax(300px, 1fr))', css,
                      '宽屏应把直播卡片排成自适应多列')

    def test_status_badge_does_not_wrap(self):
        """徽章折成两行 = 手机上那个「显示很怪」的黑方块。"""
        css = self._page('/static/style.css')
        start = css.index('.status-badge {')
        block = css[start:css.index('}', start)]
        self.assertIn('white-space: nowrap', block, '状态徽章必须禁止折行')
        self.assertIn('display: inline-block', block,
                      '状态徽章必须是 inline-block，否则在 flex 里会被拉伸')

    def test_stopped_badge_is_visible_on_card(self):
        """「未开播 / 已停用」不能用纯黑：压在 #232323 卡片上等于看不见。"""
        css = self._page('/static/style.css')
        start = css.index('.status-stopped {')
        block = css[start:css.index('}', start)]
        self.assertNotIn('background-color: #000000', block,
                         '纯黑底色在深色卡片上没有对比度')

    # ── 登录页：iOS 钥匙串自动填充 ────────────────────────────

    def test_login_form_is_autofillable(self):
        """Safari 靠 name + autocomplete 认定这是登录表单。

        缺 autocomplete="current-password" 就只会当普通输入框处理，
        不会给钥匙串建议 —— 用户每次都得手打那个 16 位强口令。
        """
        html = self.client.get('/login').get_data(as_text=True)
        self.assertIn('name="username"', html)
        self.assertIn('name="password"', html)
        self.assertIn('autocomplete="username"', html)
        self.assertIn('autocomplete="current-password"', html)
        self.assertIn('type="password"', html)
        # label 必须有：Safari 对「无标签的裸 input」判定更保守
        self.assertIn('for="username"', html)
        self.assertIn('for="password"', html)

    def test_login_hints_https_for_autofill(self):
        """Safari 只在 HTTPS 提供自动填充，页面上要写明这一点，
        否则用户会以为是程序写错了。"""
        html = self.client.get('/login').get_data(as_text=True)
        self.assertIn('https://', html.lower())

    # ── 会话：勾了「保持登录」才延长 ──────────────────────────

    def test_remember_me_extends_session(self):
        """复选框不能只是摆设。

        手机切后台常被系统回收 Cookie，30 天有效期能少敲很多次口令；
        但没勾的时候必须仍然是会话级 —— 否则在公共电脑上勾与不勾没区别，
        用户以为「没记住」，实际上 Cookie 躺在磁盘上。
        """
        c = self.app.test_client()
        c.post('/login', data={'username': 'admin',
                               'password': 'test-pw-123',
                               'remember': 'yes'})
        with c.session_transaction() as s:
            self.assertTrue(s.permanent, '勾了「保持登录」会话必须是永久型')

        c2 = self.app.test_client()
        c2.post('/login', data={'username': 'admin',
                                'password': 'test-pw-123'})
        with c2.session_transaction() as s:
            self.assertFalse(s.permanent, '没勾就必须是浏览器会话级')

    def test_permanent_lifetime_is_30_days(self):
        """配置了永久会话却沿用 Flask 默认 31 天/不生效，都是隐性 bug。"""
        self.assertEqual(self.app.config['PERMANENT_SESSION_LIFETIME'].days, 30)

    def test_secret_key_survives_restart(self):
        """原来每次启动都随机生成密钥 → 一重启全员掉登录。

        这个 WebUI 是「外面用手机看」，重启后重新输 16 位口令很难受。
        用 mock 把 TEMP 指到临时目录，别在真实项目里留下密钥。
        """
        from unittest import mock
        with mock.patch.object(webapi_mod, 'TEMP', self.tmp):
            a = WebApi(_pipe(), host='127.0.0.1', port=5000,
                       force_login=True, username='admin', password='x')
            b = WebApi(_pipe(), host='127.0.0.1', port=5000,
                       force_login=True, username='admin', password='x')
            self.assertEqual(a.secret_key, b.secret_key,
                             '同一台机器上两次启动必须拿到同一个密钥')
            self.assertTrue(os.path.exists(
                os.path.join(self.tmp, 'webui_secret.key')))

    def test_secret_key_falls_back_when_readonly(self):
        """磁盘只读时不能连 WebUI 一起挂掉：回退到临时密钥即可。"""
        from unittest import mock
        with mock.patch.object(webapi_mod, 'TEMP', self.tmp), \
                mock.patch('builtins.open', side_effect=OSError('readonly')):
            api = WebApi(_pipe(), host='127.0.0.1', port=5000,
                         force_login=True, username='admin', password='x')
        self.assertGreaterEqual(len(api.secret_key), 32,
                                '必须给出一个可用的临时密钥而不是抛异常')


if __name__ == '__main__':
    unittest.main()
