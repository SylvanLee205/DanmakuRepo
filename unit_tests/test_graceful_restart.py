# -*- coding: utf-8 -*-
"""优雅重启与下载器并发收尾回归测试。"""
from __future__ import annotations

import logging
import os
import queue
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

from unit_tests.support import DMRTestCase


class GracefulRestartTestCase(DMRTestCase):
    def test_downloader_stop_waits_for_inflight_stoptask_and_stops_parallel(self):
        from DMR.Downloader import Downloader
        from DMR.utils import PipeMessage

        dl = Downloader((queue.Queue(), queue.Queue()))
        started = threading.Event()
        finished_order = []
        done_flag = {'inflight_done': False}

        class _SlowTask:
            def __init__(self, tag, delay=0.25):
                self.tag = tag
                self.delay = delay

            def stop(self):
                if self.tag == 'inflight':
                    started.set()
                time.sleep(self.delay)
                if self.tag == 'inflight':
                    done_flag['inflight_done'] = True
                finished_order.append(self.tag)

        dl.download_tasks = {
            'inflight': _SlowTask('inflight', 0.25),
            'rest1': _SlowTask('rest1', 0.2),
            'rest2': _SlowTask('rest2', 0.2),
        }
        dl.start()
        dl.recv_queue.put(PipeMessage('replay/inflight', 'downloader', 'stoptask', data='inflight'))
        self.assertTrue(started.wait(timeout=2.0), 'inflight stoptask should have started')

        t0 = time.monotonic()
        dl.stop()
        elapsed = time.monotonic() - t0

        self.assertTrue(done_flag['inflight_done'], 'stop() 必须等待在途 stoptask 完整结束')
        self.assertIn('rest1', finished_order)
        self.assertIn('rest2', finished_order)
        # rest1/rest2 并行收尾，总耗时不应叠加成 0.25+0.2+0.2=0.65s
        self.assertLess(elapsed, 0.55)

    def test_engine_stop_stops_downloader_first(self):
        from DMR.engine import DMREngine

        eng = DMREngine()
        eng.recv_queue = queue.Queue()
        eng.stoped = False
        order = []

        def _make_plugin(name):
            p = mock.Mock()
            p.stop.side_effect = lambda n=name: order.append(n)
            return {'class': p, 'config': {}, 'send_queue': queue.Queue(), 'status': 1}

        eng.plugin_dict = {
            'cleaner': _make_plugin('cleaner'),
            'render': _make_plugin('render'),
            'uploader': _make_plugin('uploader'),
            'downloader': _make_plugin('downloader'),
            'webservice': _make_plugin('webservice'),
        }
        eng.stop()
        self.assertEqual(order[0], 'downloader')
        self.assertEqual(set(order), {'cleaner', 'render', 'uploader', 'downloader', 'webservice'})

    def test_segment_callback_skips_room_info_refresh_when_stopping(self):
        from DMR.Downloader.stream_downloader import StreamDownloadTask

        with tempfile.TemporaryDirectory() as td:
            def _make(stoped, loop):
                t = StreamDownloadTask.__new__(StreamDownloadTask)
                t.taskname = 'demo'
                t.sess_id = 's1'
                t.segment_id = 1
                t.output_dir = td
                t.output_format = 'ts'
                t.output_name = 'out-{SEGMENT_ID}'
                t.room_info = {'title': 't'}
                t.streamer_info = None
                t.width = 1080
                t.height = 1920
                t.danmaku = False
                t.stoped = stoped
                t.loop = loop
                t.advanced_video_args = {'max_fn_length': 80, 'min_video_size': 0}
                t.segment_start_time = datetime.now()
                t.state_repo = None
                t.send_queue = queue.Queue()
                t.logger = logging.getLogger('test.graceful.sd')
                t.liveapi = mock.Mock(GetRoomInfo=mock.Mock(return_value={'title': 'new'}))
                t.downloader = None
                return t

            for stoped, loop in ((True, True), (False, False)):
                src = os.path.join(td, f'[正在录制]demo-{stoped}-{loop}.ts')
                with open(src, 'wb') as f:
                    f.write(b'x' * 4096)
                t = _make(stoped, loop)
                with mock.patch('DMR.Downloader.stream_downloader.FFprobe.get_duration', return_value=90.0), \
                        mock.patch('DMR.Downloader.stream_downloader.retry_safe') as rs:
                    t.segment_callback(src)
                rs.assert_not_called()

            src_live = os.path.join(td, '[正在录制]demo-live.ts')
            with open(src_live, 'wb') as f:
                f.write(b'x' * 4096)
            t_live = _make(False, True)
            with mock.patch('DMR.Downloader.stream_downloader.FFprobe.get_duration', return_value=90.0), \
                    mock.patch('DMR.Downloader.stream_downloader.retry_safe', return_value={'title': 'new'}) as rs:
                t_live.segment_callback(src_live)
            rs.assert_called_once()


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
