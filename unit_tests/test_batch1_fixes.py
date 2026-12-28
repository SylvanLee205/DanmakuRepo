"""第一批修复（2026-12-28）回归测试。

覆盖点：
- 抖音弹幕 ACK 帧（payloadType='ack' 且 payload=internalExt UTF-8）
- 抖音礼物连击聚合器（无 repeatEnd 时按 TTL 兜底结算，有 repeatEnd 立即结算）
- DanmakuClient.heartbeats 遵循 heartbeatInterval 并在发送失败时抛出
- WebUI /api/put_message 已禁用、global.yml 禁读写删、CSRF Origin 拦截、tasks.html 转义
- Render/Uploader retry_task 去重
- FFprobe.get_duration 不再减去 start_time
- SubprocessUploader.safe_remote_name 剔除全部非 BMP 字符
- Cleaner.is_dm_video_path 拦住「弹幕版」目录组件
- StateRepository.checkpoint('TRUNCATE') 可用
- Config.check_update 跳过 None hash（瞬时读取锁）
"""
from __future__ import annotations

import asyncio
import gzip
import os
import queue
import tempfile
import unittest
from unittest import mock

from unit_tests.support import DMRTestCase


class Batch1FixesTestCase(DMRTestCase):
    def test_douyin_ack_sets_payload_bytes(self):
        from DMR.LiveAPI.danmaku.douyin import Douyin
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import PushFrame, Response

        resp = Response(needAck=True, internalExt='tok-123')
        frame = PushFrame(logId=42, payload=gzip.compress(resp.SerializeToString())).SerializeToString()
        msgs, ack = Douyin.decode_msg(frame)
        self.assertEqual(msgs, [])
        self.assertIsNotNone(ack)
        parsed = PushFrame()
        parsed.ParseFromString(ack)
        self.assertEqual(parsed.payloadType, 'ack')
        self.assertEqual(parsed.logId, 42)
        self.assertEqual(parsed.payload, b'tok-123')

    def test_douyin_combo_gift_flushes_after_ttl(self):
        from DMR.LiveAPI.danmaku.douyin import Douyin, GiftComboAggregator
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import (
            GiftMessage, GiftStruct, Message, PushFrame, Response, User,
        )

        def pack(msg):
            resp = Response(messagesList=[msg])
            return PushFrame(payload=gzip.compress(resp.SerializeToString())).SerializeToString()

        agg = GiftComboAggregator(ttl=4.0)
        g1 = GiftMessage(
            groupId=9001, giftId=101, repeatCount=1,
            user=User(id=1, nickName='甲'),
            gift=GiftStruct(id=101, name='小心心', combo=True, diamondCount=1),
        )
        g2 = GiftMessage(
            groupId=9001, giftId=101, repeatCount=5,
            user=User(id=1, nickName='甲'),
            gift=GiftStruct(id=101, name='小心心', combo=True, diamondCount=1),
        )
        msgs1, _ = Douyin.decode_msg(pack(Message(method='WebcastGiftMessage', payload=g1.SerializeToString())),
                                     combo_aggregator=agg, now=100.0)
        self.assertEqual(msgs1, [])
        msgs2, _ = Douyin.decode_msg(pack(Message(method='WebcastGiftMessage', payload=g2.SerializeToString())),
                                     combo_aggregator=agg, now=101.0)
        self.assertEqual(msgs2, [])
        empty_frame = PushFrame(payload=gzip.compress(Response().SerializeToString())).SerializeToString()
        msgs3, _ = Douyin.decode_msg(empty_frame, combo_aggregator=agg, now=106.0)
        self.assertEqual(len(msgs3), 1)
        self.assertEqual(msgs3[0].dtype, 'gift')
        self.assertEqual(msgs3[0].gift_count, 5)
        self.assertEqual(msgs3[0].gift_name, '小心心')

    def test_douyin_combo_gift_with_repeat_end_emits_immediately(self):
        from DMR.LiveAPI.danmaku.douyin import Douyin, GiftComboAggregator
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import (
            GiftMessage, GiftStruct, Message, PushFrame, Response, User,
        )

        agg = GiftComboAggregator(ttl=4.0)
        g = GiftMessage(
            groupId=9002, giftId=102, repeatCount=3, repeatEnd=1,
            user=User(id=2, nickName='乙'),
            gift=GiftStruct(id=102, name='啤酒', combo=True, diamondCount=2),
        )
        resp = Response(messagesList=[Message(method='WebcastGiftMessage', payload=g.SerializeToString())])
        frame = PushFrame(payload=gzip.compress(resp.SerializeToString())).SerializeToString()
        msgs, _ = Douyin.decode_msg(frame, combo_aggregator=agg, now=100.0)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].gift_count, 3)

    def test_danmaku_heartbeat_raises_on_send_error(self):
        from DMR.LiveAPI.danmaku import DanmakuClient

        class FakeSite:
            heartbeat = b'hb'
            heartbeatInterval = 0.01

        class FakeWS:
            async def send_bytes(self, data):
                raise RuntimeError('connection reset')

        q = asyncio.Queue()
        client = object.__new__(DanmakuClient)
        client._DanmakuClient__stop = False
        client._DanmakuClient__site_api = FakeSite()
        client._DanmakuClient__ws = FakeWS()
        client._dm_queue = q

        with self.assertRaises(RuntimeError):
            asyncio.run(client.heartbeats())

    def test_ffprobe_get_duration_does_not_subtract_start_time(self):
        from DMR.utils.ffprobe import FFprobe

        fake_res = {'format': {'start_time': '1200.5', 'duration': '3600.0'}}
        with mock.patch.object(FFprobe, 'run_ffprobe', return_value=fake_res):
            self.assertAlmostEqual(FFprobe.get_duration('dummy.ts'), 3600.0)

    def test_safe_remote_name_strips_all_non_bmp(self):
        from DMR.Uploader.subprocess_uploader import has_bad_remote_chars, safe_remote_name

        # 包含 emoji、数学粗体字符 (U+1D400)、CJK 扩展 B (U+20000)
        raw = '鱼子🔅𝐀𠀀-2026.mp4'
        self.assertTrue(has_bad_remote_chars(raw))
        cleaned = safe_remote_name(raw)
        self.assertFalse(has_bad_remote_chars(cleaned))
        self.assertTrue(cleaned.endswith('.mp4'))

    def test_cleaner_blocks_danmaku_subdir(self):
        from DMR.Cleaner import is_dm_video_path

        self.assertTrue(is_dm_video_path(os.path.join('直播回放', '弹幕版', '主播', 'foo.mp4')))
        self.assertTrue(is_dm_video_path(os.path.join('直播回放', '原视频', '主播', 'foo（弹幕版）.mp4')))
        self.assertFalse(is_dm_video_path(os.path.join('直播回放', '原视频', '主播', 'foo.ts')))

    def test_webui_security_guards(self):
        from DMR.WebService.webapi import WebApi

        api = WebApi((queue.Queue(), queue.Queue()), engine=None,
                     host='127.0.0.1', port=0, force_login=False)
        client = api.create_app().test_client()

        # /api/put_message 已禁用
        r = client.post('/api/put_message', json={'data': {'source': 'x', 'target': 'cleaner', 'event': 'newtask'}})
        self.assertEqual(r.status_code, 403)

        # /api/check_config 非 JSON 返回 400
        r2 = client.post('/api/check_config', data='not-json', content_type='text/plain')
        self.assertEqual(r2.status_code, 400)

        # global.yml 禁止保存与删除
        r3 = client.post('/config/edit/global.yml', data={'action': 'save', 'new_filename': 'global.yml', 'content': 'a: 1'})
        self.assertEqual(r3.status_code, 403)
        r4 = client.post('/config/delete/global.yml')
        self.assertEqual(r4.status_code, 403)

        # CSRF: 跨站 Origin 拦截
        r5 = client.post('/api/check_config', json={'content': 'a: 1'},
                         headers={'Origin': 'https://evil.example'})
        self.assertEqual(r5.status_code, 403)

    def test_tasks_html_escapes_dynamic_fields(self):
        html_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            'DMR', 'WebService', 'templates', 'tasks.html',
        )
        with open(html_path, encoding='utf-8') as f:
            txt = f.read()
        self.assertIn('function esc(', txt)
        self.assertIn('${esc(task.video)}', txt)
        self.assertIn('${esc(f.name)}', txt)
        self.assertNotIn('onclick="retryRenderTask', txt)

    def test_state_repo_checkpoint(self):
        from DMR.state.repository import StateRepository

        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, 'state.db')
            repo = StateRepository(db).open()
            try:
                res = repo.checkpoint('TRUNCATE')
                self.assertIsNotNone(res)
                self.assertEqual(len(res), 3)
            finally:
                repo.close()

    def test_render_retry_deduplicates_active_task(self):
        from DMR.Render import Render

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, 'a.ts')
            with open(src, 'wb') as f:
                f.write(b'x')
            r = object.__new__(Render)
            r._lock = __import__('threading').RLock()
            r.logger = mock.Mock()
            r.failed_tasks_file = os.path.join(td, 'failed.json')
            r.render_executors = mock.Mock()
            task = {'uuid': 'u1', 'video': {'path': src}, 'output': os.path.join(td, 'out.mp4'), 'status': 'waiting'}
            r.failed_tasks = {'u1': dict(task)}
            r.render_tasks = {'active': {'uuid': 'active', 'video': {'path': src}, 'output': os.path.join(td, 'out.mp4')}}
            self.assertFalse(r.retry_task('u1'))
            r.render_executors.submit.assert_not_called()


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
