# -*- coding: utf-8 -*-
"""智能坏源自动处置与坏流退避重连回归测试。"""
from __future__ import annotations

import logging
import os
import queue
import tempfile
import unittest
from datetime import datetime
from unittest import mock

from unit_tests.support import DMRTestCase


class BadSourceAutoCleanTestCase(DMRTestCase):
    def test_exception_types_inherit_runtime_error(self):
        from DMR.Downloader.resguard import BadStreamError
        from DMR.utils.mediahealth import UnrecoverableSourceError

        self.assertTrue(issubclass(BadStreamError, RuntimeError))
        self.assertTrue(issubclass(UnrecoverableSourceError, RuntimeError))

    def test_ffmpeg_downloader_raises_bad_stream_error_and_marks_reason(self):
        from DMR.Downloader.ffmpeg import FFmpegDownloader
        from DMR.Downloader.resguard import BadStreamError

        dl = FFmpegDownloader.__new__(FFmpegDownloader)
        dl.stoped = False
        dl.debug = False
        dl.taskname = 'demo'
        dl.output_dir = '.'
        dl.output_format = 'ts'
        dl._received_lines = 0
        dl.logger = logging.getLogger('test.ffmpeg.bad')
        dl.ffmpeg_proc = mock.Mock(poll=mock.Mock(return_value=None))
        dl.guard = mock.Mock(
            last_kind='health',
            on_segment=mock.Mock(),
            poll=mock.Mock(return_value='demo: 录制流解码异常（45 秒内宏块错误 20 次）'),
        )
        dl.start_ffmpeg = mock.Mock()
        dl._drain_line = mock.Mock(return_value='')
        dl._handle_line = mock.Mock(return_value=0)

        with self.assertRaises(BadStreamError):
            dl.start_helper()
        self.assertIn('宏块错误 20 次', dl.last_bad_stream_reason)

    def test_describe_retry_backs_off_for_bad_stream(self):
        from DMR.Downloader.stream_downloader import StreamDownloadTask

        task = StreamDownloadTask.__new__(StreamDownloadTask)
        self.assertEqual(task._describe_retry(0, 10, 60, 90, is_bad_stream=False), '立即重连')
        self.assertEqual(task._describe_retry(0, 10, 60, 90, is_bad_stream=True), '20 秒后重连（第 1 次）')
        self.assertEqual(task._describe_retry(1, 10, 60, 90, is_bad_stream=True), '40 秒后重连（第 2 次）')
        self.assertEqual(task._describe_retry(2, 10, 60, 90, is_bad_stream=True), '60 秒后重连（第 3 次）')
        self.assertEqual(task._describe_retry(5, 10, 60, 90, is_bad_stream=True), '60 秒后重连（第 6 次）')

    def test_segment_callback_double_check_marks_true_bad_and_passes_false_positive(self):
        from DMR.Downloader.stream_downloader import StreamDownloadTask

        with tempfile.TemporaryDirectory() as td:
            def _make_task(src_path, bad_reason):
                t = StreamDownloadTask.__new__(StreamDownloadTask)
                t.taskname = 'demo'
                t.sess_id = 'sess1234'
                t.segment_id = 1
                t.output_dir = td
                t.output_format = 'ts'
                t.output_name = 'out-{SEGMENT_ID}'
                t.room_info = {'title': 't'}
                t.streamer_info = None
                t.width = 1080
                t.height = 1920
                t.danmaku = False
                t.advanced_video_args = {'max_fn_length': 80, 'min_video_size': 0}
                t.segment_start_time = datetime.now()
                t.state_repo = mock.Mock()
                t.send_queue = queue.Queue()
                t.logger = logging.getLogger('test.sd.bad')
                t.liveapi = mock.Mock(GetRoomInfo=mock.Mock(return_value=None))
                t.downloader = mock.Mock(last_bad_stream_reason=bad_reason, ffmpeg='ffmpeg')
                return t

            # 1) 真坏流：二次复核确认 >= 60 宏块错误 → 标 unrecoverable_reason，状态库写 skipped
            src1 = os.path.join(td, '[正在录制]demo-1.ts')
            with open(src1, 'wb') as f:
                f.write(b'0' * 4096)
            t1 = _make_task(src1, '45 秒内宏块错误 15 次')
            with mock.patch('DMR.utils.mediahealth.probe_full_decode_errors',
                            return_value={'mb_errors': 120, 'concealed': 0, 'error': '', 'timed_out': False}), \
                    mock.patch('DMR.Downloader.stream_downloader.FFprobe.get_duration', return_value=90.0), \
                    mock.patch('DMR.Downloader.stream_downloader.retry_safe', return_value=None):
                t1.segment_callback(src1)
            msg1 = t1.send_queue.get_nowait()
            self.assertEqual(msg1.event, 'livesegment')
            self.assertIn('坏流二次复核确认', getattr(msg1.data, 'unrecoverable_reason', ''))
            self.assertEqual(t1.downloader.last_bad_stream_reason, '')
            self.assertEqual(t1.state_repo.upsert_artifact.call_args.kwargs['state'], 'skipped')

            # 2) 假阳性：整片复核未超阈值 → 不标坏，正常 recorded 放行
            src2 = os.path.join(td, '[正在录制]demo-2.ts')
            with open(src2, 'wb') as f:
                f.write(b'0' * 4096)
            t2 = _make_task(src2, '45 秒内宏块错误 15 次')
            t2.segment_id = 2
            with mock.patch('DMR.utils.mediahealth.probe_full_decode_errors',
                            return_value={'mb_errors': 12, 'concealed': 0, 'error': '', 'timed_out': False}), \
                    mock.patch('DMR.Downloader.stream_downloader.FFprobe.get_duration', return_value=90.0), \
                    mock.patch('DMR.Downloader.stream_downloader.retry_safe', return_value=None):
                t2.segment_callback(src2)
            msg2 = t2.send_queue.get_nowait()
            self.assertFalse(getattr(msg2.data, 'unrecoverable_reason', None))
            self.assertEqual(t2.state_repo.upsert_artifact.call_args.kwargs['state'], 'recorded')

    def test_liveevents_skips_render_and_queues_cleaner_for_bad_source(self):
        from DMR.Task.liveevents import LiveEvents
        from DMR.state.enums import ArtifactState
        from DMR.utils import PipeMessage, VideoInfo

        cfg = {
            'common_event_args': {'auto_render': True, 'auto_upload': True, 'auto_clean': True},
            'render_args': {'dmrender': {'format': 'mp4'}},
            'clean_args': {'dm_video': [{'method': 'delete', 'delay': 86400}]},
        }
        ev = LiveEvents('demo', cfg)
        ev._sync_artifact = mock.Mock()

        bad_video = VideoInfo(
            file_id='f1', dtype='src_video', path='直播回放/原视频/demo/bad.ts',
            group_id='g1', segment_id=1, size=1000, duration=90,
        )
        bad_video.unrecoverable_reason = '坏流二次复核确认（宏块错误 200 次）'
        msgs = ev.onLiveSegment(PipeMessage('downloader', 'replay/demo', 'livesegment', 'ok', data=bad_video))
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].target, 'cleaner')
        self.assertEqual(msgs[0].data['method'], 'delete')
        self.assertEqual(msgs[0].data['delay'], 86400)
        self.assertEqual(ev.state_dict['g1'][0]['dm_video']['status'], 'skipped')
        self.assertEqual(ev.state_dict['g1'][0]['src_video']['status'], 'cleaned')

        # 硬红线：弹幕版路径绝不能进入坏源清理队列
        dm_video = VideoInfo(
            file_id='f2', dtype='dm_video', path='直播回放/弹幕版/demo/x（弹幕版）.mp4',
            group_id='g2', segment_id=1, size=1000, duration=90,
        )
        self.assertEqual(ev._schedule_bad_source_clean('g2', 0, dm_video, 'bad'), [])

    def test_render_unrecoverable_does_not_add_failed_and_liveevents_cleans(self):
        from DMR.Render import Render
        from DMR.Task.liveevents import LiveEvents
        from DMR.utils import PipeMessage, VideoInfo
        from DMR.utils.mediahealth import UnrecoverableSourceError

        send_q = queue.Queue()
        render = Render((send_q, queue.Queue()), nrenders=1)
        render.failed_tasks = {}
        render.save_failed_tasks = mock.Mock()
        try:
            src_video = VideoInfo(
                file_id='f1', dtype='src_video', path='直播回放/原视频/demo/s.ts',
                group_id='g1', segment_id=1, size=1000, duration=90,
            )
            task = {
                'uuid': 'u1',
                'source': 'replay/demo',
                'request_id': 'req-bad-1',
                'mode': 'dmrender',
                'args': {},
                'video': src_video,
                'output': os.path.join(tempfile.gettempdir(), 'dmr_test_unrec_out.mp4'),
                'status': 'waiting',
            }
            fake_renderer = mock.Mock()
            fake_renderer.render_one.side_effect = UnrecoverableSourceError('源视频解码异常，跳过渲染：test')
            with mock.patch('DMR.Render.dmrender.DmRender', return_value=fake_renderer), \
                    mock.patch('DMR.Render.os.makedirs'):
                render._render_subprocess(task)

            self.assertEqual(render.failed_tasks, {})
            msg = send_q.get_nowait()
            self.assertEqual(msg.event, 'unrecoverable')
            self.assertEqual(msg.request_id, 'req-bad-1')

            cfg = {
                'common_event_args': {'auto_render': True, 'auto_upload': True, 'auto_clean': True},
                'render_args': {'dmrender': {'format': 'mp4'}},
                'clean_args': {'dm_video': [{'method': 'delete', 'delay': 86400}]},
            }
            ev = LiveEvents('demo', cfg)
            ev._sync_artifact = mock.Mock()
            ev.state_dict['g1'] = [ev._blank_segment_state()]
            ev.state_dict['g1'][0]['src_video'].update({'status': 'ready', 'file': src_video, 'segment_id': 1})
            ev.state_dict['g1'][0]['dm_video'].update({'status': 'rendering', 'wait': ['req-bad-1'], 'segment_id': 1})

            ret = ev.onRenderUnrecoverable(msg)
            self.assertEqual(ev.state_dict['g1'][0]['dm_video']['status'], 'skipped')
            self.assertEqual(ev.state_dict['g1'][0]['dm_video']['wait'], [])
            self.assertEqual(ev.state_dict['g1'][0]['src_video']['status'], 'cleaned')
            self.assertEqual(len(ret), 1)
            self.assertEqual(ret[0].target, 'cleaner')
            self.assertEqual(ret[0].data['delay'], 86400)
            self.assertFalse(ev._retriable_requests)
        finally:
            render.render_executors.shutdown(wait=False)


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
