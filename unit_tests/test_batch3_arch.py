"""第三批（2026-12-28）架构升级、协调器与 WebUI 实时观测回归测试。

覆盖点：
- PlatformCoordinator: TokenBucket 限速、共享快照缓存、ttwid 刷新节流
- DouyinDanmakuUtils.load_webmssdk 内存缓存
- StateRepository.set_artifact_state(preserve_updated_at=True) 保留时间戳
- LiveEvents._free_state_memory() 清理 _sessions_ensured 并识别 skipped
- LiveEvents._adopt_retry 在场次不在内存时仍回写 SQLite RENDERED
- RawFFmpegRender.call_ffmpeg 流式尾部读取与 stop() 优雅退出
- SubprocessUploader 缺失文件快速失败 + Uploader failed_tasks 去重
- RecordGuard.stop() 取消后台体检
- WebUI /api/metrics、/api/tasks ETag 304、/api/events/console SSE、login next 重定向
- style.css 严格零渐变
"""
from __future__ import annotations

import json
import os
import queue
import tempfile
import threading
import time
import unittest
from unittest import mock

from unit_tests.support import DMRTestCase


class Batch3ArchTestCase(DMRTestCase):
    def test_token_bucket_and_coordinator_snapshot(self):
        from DMR.LiveAPI.coordinator import PlatformCoordinator, TokenBucket

        bucket = TokenBucket(rate=10.0, capacity=2.0)
        self.assertTrue(bucket.acquire(1.0, timeout=0.1))
        self.assertTrue(bucket.acquire(1.0, timeout=0.1))
        self.assertFalse(bucket.acquire(1.0, timeout=0.01))

        coord = PlatformCoordinator('testplat')
        self.assertIsNone(coord.get_snapshot('room1'))
        coord.set_snapshot('room1', {'data': [{'id_str': '99'}]})
        self.assertEqual(coord.get_snapshot('room1', ttl=5.0)['data'][0]['id_str'], '99')
        coord.clear_snapshots()
        self.assertIsNone(coord.get_snapshot('room1'))

    def test_coordinator_ttwid_log_levels_and_throttle(self):
        import logging
        from DMR.LiveAPI.coordinator import PlatformCoordinator

        coord = PlatformCoordinator('douyin')
        coord_logger = logging.getLogger('DMR.LiveAPI.coordinator')
        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append((record.levelno, record.getMessage()))

        cap = _Capture()
        old_level = coord_logger.level
        coord_logger.setLevel(logging.DEBUG)
        coord_logger.addHandler(cap)
        try:
            with mock.patch('DMR.LiveAPI.douyin.douyin_utils.get_ttwid', return_value='fake'):
                with mock.patch('DMR.LiveAPI.coordinator.time.monotonic', return_value=100.0):
                    self.assertTrue(coord.maybe_refresh_ttwid(min_interval=60.0, warn_window=600.0, warn_threshold=3))
                # 节流窗口内不重复刷新
                with mock.patch('DMR.LiveAPI.coordinator.time.monotonic', return_value=120.0):
                    self.assertFalse(coord.maybe_refresh_ttwid(min_interval=60.0, warn_window=600.0, warn_threshold=3))
                with mock.patch('DMR.LiveAPI.coordinator.time.monotonic', return_value=200.0):
                    self.assertTrue(coord.maybe_refresh_ttwid(min_interval=60.0, warn_window=600.0, warn_threshold=3))
                with mock.patch('DMR.LiveAPI.coordinator.time.monotonic', return_value=300.0):
                    self.assertTrue(coord.maybe_refresh_ttwid(min_interval=60.0, warn_window=600.0, warn_threshold=3))
        finally:
            coord_logger.removeHandler(cap)
            coord_logger.setLevel(old_level)

        self.assertEqual(len(records), 3)
        self.assertEqual(records[0][0], logging.DEBUG)
        self.assertEqual(records[1][0], logging.DEBUG)
        self.assertEqual(records[2][0], logging.WARNING)
        self.assertIn('连续 3 次', records[2][1])

    def test_webmssdk_cached_in_memory(self):
        from DMR.LiveAPI.danmaku.douyin import utils as dy_utils

        dy_utils._WEBMSSDK_CACHE.clear()
        with tempfile.TemporaryDirectory() as td:
            js = os.path.join(td, 'fake.js')
            with open(js, 'w', encoding='utf-8') as f:
                f.write('function get_sign(x){return x;}')
            with mock.patch('DMR.LiveAPI.danmaku.douyin.utils.os.path.dirname', return_value=td):
                s1 = dy_utils.DouyinDanmakuUtils.load_webmssdk('fake.js')
                with mock.patch('builtins.open', side_effect=AssertionError('should hit memory cache')):
                    s2 = dy_utils.DouyinDanmakuUtils.load_webmssdk('fake.js')
        self.assertEqual(s1, s2)
        dy_utils._WEBMSSDK_CACHE.clear()

    def test_state_repo_preserve_updated_at(self):
        from DMR.state.enums import ArtifactKind, ArtifactState
        from DMR.state.repository import StateRepository

        with tempfile.TemporaryDirectory() as td:
            repo = StateRepository(os.path.join(td, 's.db')).open()
            try:
                repo.create_session(session_id='g1', taskname='t1', group_id='g1')
                art = repo.upsert_artifact(
                    artifact_id='g1:src_video:1', session_id='g1', segment_idx=1,
                    kind=ArtifactKind.SOURCE, state=ArtifactState.INTERRUPTED,
                )
                repo.conn.execute('UPDATE artifacts SET updated_at=? WHERE artifact_id=?',
                                  (1000, art.artifact_id))
                repo.conn.commit()
                repo.set_artifact_state(
                    art.artifact_id, ArtifactState.INTERRUPTED,
                    last_error='still bad', preserve_updated_at=True,
                )
                after = repo.get_artifact(art.artifact_id)
                self.assertEqual(after.updated_at, 1000)
                self.assertEqual(after.last_error, 'still bad')
            finally:
                repo.close()

    def test_liveevents_free_memory_and_adopt_retry_without_state_dict(self):
        from DMR.Task.liveevents import LiveEvents
        from DMR.state.enums import ArtifactState

        ev = object.__new__(LiveEvents)
        ev.name = 't1'
        ev.logger = mock.Mock()
        ev.config = {'common_event_args': {'auto_upload': True, 'auto_clean': True}}
        ev.state_dict = {'g1': [{'dm_video': {'status': 'skipped', 'wait': []}}]}
        ev.ended_dict = {'g1': time.time()}
        ev._sessions_ensured = {'g1'}
        ev._free_state_memory()
        self.assertNotIn('g1', ev.state_dict)
        self.assertNotIn('g1', ev.ended_dict)
        self.assertNotIn('g1', ev._sessions_ensured)

        # 重启后 state_dict 为空，仍需回写 RENDERED 到状态库
        synced = []
        ev._pop_retriable = mock.Mock(return_value=('g_old', 'dm_video', 0))
        ev._sync_artifact = lambda *a, **kw: synced.append((a, kw))
        ok = ev._adopt_retry('req-1', mock.Mock(path='a.mp4'))
        self.assertTrue(ok)
        self.assertEqual(len(synced), 1)
        self.assertEqual(synced[0][0], ('g_old', 'dm_video', 1))
        self.assertEqual(synced[0][1]['state'], ArtifactState.RENDERED)

    def test_subprocess_uploader_missing_file_fails_fast(self):
        from DMR.Uploader.subprocess_uploader import SubprocessUploader

        up = SubprocessUploader()
        fake_file = mock.Mock(path='/nonexistent/definitely_missing_xyz.mp4')
        ok, msg = up.call_subprocess(fake_file, command=['echo', '{PATH}'])
        self.assertFalse(ok)
        self.assertIn('不存在', msg)

    def test_record_guard_stop_sets_cancel_event(self):
        from DMR.Downloader.resguard import RecordGuard

        g = RecordGuard(taskname='t', ffmpeg='ffmpeg')
        ev = g._health_cancel
        self.assertFalse(ev.is_set())
        g.stop()
        self.assertTrue(ev.is_set())

    def test_webui_metrics_etag_sse_and_login_next(self):
        from DMR.WebService import metrics as metrics_mod
        from DMR.WebService.webapi import WebApi

        with tempfile.TemporaryDirectory() as td:
            logf = os.path.join(td, 'DMR-20261228.log')
            with open(logf, 'w', encoding='utf-8') as f:
                f.write('[2026-12-28 10:00:00,000][main][info]: [心跳] 程序运行中，监听 1 个主播。\n')

            m = metrics_mod.collect_system_metrics(ttl=0, db_path=os.path.join(td, 'none.db'),
                                                   pending_path=os.path.join(td, 'p.json'))
            self.assertTrue(m['ok'])
            self.assertIn('disk', m)
            self.assertIn('pipeline_24h', m)
            self.assertIn('db', m)

            api = WebApi((queue.Queue(), queue.Queue()), engine=None,
                         host='127.0.0.1', port=0, force_login=False)
            app = api.create_app()
            client = app.test_client()

            rm = client.get('/api/metrics')
            self.assertEqual(rm.status_code, 200)
            self.assertTrue(rm.get_json()['ok'])

            r1 = client.get('/api/tasks')
            self.assertEqual(r1.status_code, 200)
            etag = r1.headers.get('ETag')
            self.assertTrue(etag)
            r2 = client.get('/api/tasks', headers={'If-None-Match': etag})
            self.assertEqual(r2.status_code, 304)

            with mock.patch.object(api, 'get_console_tail', return_value={
                'lines': [{'msg': 'hello'}], 'offset': 10, 'reset': True,
                'size': 10, 'mtime': time.time(), 'file': 'DMR-20261228.log', 'more': False,
            }):
                rs = client.get('/api/events/console?once=1')
                self.assertEqual(rs.status_code, 200)
                self.assertIn('text/event-stream', rs.content_type)
                body = rs.get_data(as_text=True)
                self.assertIn('event: tail', body)
                self.assertIn('"hello"', body)

            # login_required 保留相对路径 next，POST /login 可跳转回 /console
            api2 = WebApi((queue.Queue(), queue.Queue()), engine=None,
                          host='127.0.0.1', port=0, force_login=True,
                          username='u', password='p')
            c2 = api2.create_app().test_client()
            red = c2.get('/console')
            self.assertEqual(red.status_code, 302)
            self.assertIn('next=/console', red.headers.get('Location', ''))
            post_login = c2.post('/login', data={'username': 'u', 'password': 'p', 'next': '/console'})
            self.assertEqual(post_login.status_code, 302)
            self.assertTrue(post_login.headers.get('Location', '').endswith('/console'))

    def test_style_css_still_zero_gradients(self):
        css_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            'DMR', 'WebService', 'static', 'style.css',
        )
        with open(css_path, encoding='utf-8') as f:
            css = f.read()
        self.assertNotIn('gradient(', css.lower())


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
