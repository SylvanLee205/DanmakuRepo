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
    """小屏「表格 → 卡片」的接线检查。

    2026-12-11 手机截图暴露的三个显示问题的根因，不在 CSS 本身，而在
    「CSS 写好了、模板没接线」：

        * 概况页状态徽章折行 —— ``.status-badge`` 没有 ``white-space: nowrap``
        * 任务管理页一大块空行 + 后三列被推远 + 必须横向滑 ——
          操作列的**内联** ``white-space:nowrap`` 撑宽表格，且没有
          ``data-label`` 让卡片模式生成「标签：值」
        * 配置管理页「编辑 / 删除」错位 —— 操作列没有 ``cell-actions``

    这些断言就是防止下次改模板时又把它退回去：没有 ``data-label``
    的 ``<td>`` 在卡片模式下只会裸显示值，看不出是哪一列。
    """

    # 概况页的表格在「没有录制任务」时根本不渲染，所以静态模板要单独查文件；
    # 渲染结果只能证明「有标签出现过」，不能证明模板本身写了。
    @staticmethod
    def _template_src(name):
        d = os.path.dirname(os.path.abspath(webapi_mod.__file__))
        with open(os.path.join(d, 'templates', name), encoding='utf-8') as f:
            return f.read()

    def assert_page_wired(self, path, min_labels):
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200, path)
        html = r.get_data(as_text=True)
        self.assertGreaterEqual(
            html.count('data-label='), min_labels,
            f'{path} 的 data-label 数量不足，卡片模式会只显示值不显示列名')
        self.assertNotIn(
            'white-space:nowrap', html,
            f'{path} 里仍有内联 white-space:nowrap —— 内联样式优先级高于'
            f'媒体查询，会把整张表撑宽、逼手机上横向滚动')
        return html

    def test_index_static_template_has_data_labels(self):
        src = self._template_src('index.html')
        for label in ('平台', '直播间', '状态', '时长'):
            self.assertIn(f'data-label="{label}"', src,
                          f'index.html 的「{label}」列缺少 data-label')
        # 任务名当卡片标题，不该加标签
        self.assertNotIn('data-label="任务名"', src)

    def test_index_inline_js_keeps_data_labels(self):
        """概况页表格是被 JS 每秒重建的 —— 模板字符串漏了 data-label 的话，
        首屏正常、一秒后全部退回无标签状态（曾经就是这样漏的）。

        所以模板文件里每个标签至少要出现两次：静态 <td> 一次、
        refreshTasks() 的模板字符串一次。
        """
        src = self._template_src('index.html')
        for label in ('平台', '直播间', '状态', '时长'):
            needle = 'data-label="%s"' % label
            self.assertEqual(
                src.count(needle), 2,
                'index.html 的「%s」在静态模板和 refreshTasks() 里'
                '各需一次 data-label，实际 %d 次' % (label, src.count(needle)))

    def test_tasks_page_js_keeps_data_labels(self):
        """任务页的四张表同样每秒重建，模板字符串也要接线。

        「输出 / 模式」出现在「渲染队列」和「渲染失败」两张表里，
        「上传至」出现在「上传队列」和「上传失败」两张表里，
        每处都有静态 + JS 两份，所以各 4 次；「进度」只在上传队列，2 次。
        """
        src = self._template_src('tasks.html')
        for label, expected in (('输出', 4), ('模式', 4),
                                ('上传至', 4), ('进度', 2)):
            needle = 'data-label="%s"' % label
            self.assertEqual(
                src.count(needle), expected,
                'tasks.html 的「%s」应有 %d 处 data-label（静态+JS），实际 %d 处'
                % (label, expected, src.count(needle)))
        self.assertEqual(src.count('class="cell-actions"'), 4,
                         'tasks.html 的失败渲染/失败上传两处操作列（静态+JS）'
                         '都要 cell-actions')

    def test_tasks_manage_has_data_labels_and_actions(self):
        self.write_task('DMR-主播甲.yml')
        html = self.assert_page_wired('/tasks/manage', 2)
        self.assertIn('cell-actions', html,
                      '操作列必须带 cell-actions，否则手机上按钮各占一行')

    def test_config_list_has_data_labels_and_actions(self):
        self.write_task('DMR-主播甲.yml')
        html = self.assert_page_wired('/config', 1)
        self.assertIn('cell-actions', html)

    def test_disabled_task_row_also_wired(self):
        """停用任务行同样要接线 —— 它和启用行走同一段模板。"""
        self.write_task('DMR-主播乙.yml', disabled=True)
        html = self.client.get('/tasks/manage').get_data(as_text=True)
        self.assertIn('已停用', html)
        self.assertGreaterEqual(html.count('data-label='), 2)
        self.assertIn('cell-actions', html)

    def test_stylesheet_has_card_rules(self):
        css = self.client.get('/static/style.css').get_data(as_text=True)
        for needle, why in (
            ('content: attr(data-label)', '卡片模式的「标签：」前缀'),
            ('.card table td.cell-actions', '操作列改用 flex 靠右'),
            ('.table-scroll { overflow: visible; }', '卡片模式不需要横向滚动'),
            ('white-space: normal', '解除操作列 nowrap'),
        ):
            self.assertIn(needle, css, f'style.css 缺少：{why}')

    def test_status_badge_does_not_wrap(self):
        """徽章折成两行 = 手机上那个「显示很怪」的黑方块。"""
        css = self.client.get('/static/style.css').get_data(as_text=True)
        # 取 .status-badge { ... } 这一段
        start = css.index('.status-badge {')
        block = css[start:css.index('}', start)]
        self.assertIn('white-space: nowrap', block,
                      '状态徽章必须禁止折行')
        self.assertIn('display: inline-block', block,
                      '状态徽章必须是 inline-block，否则在 flex 单元格里会被拉伸')


if __name__ == '__main__':
    unittest.main()
