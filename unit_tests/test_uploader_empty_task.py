"""``DMR.Uploader.add_task`` 对空文件列表的处理（2026-12-07 回归）。

旧实现第一行就是 ``config.get('files')[0]``：``files`` 为空列表时抛 ``IndexError``、
为 ``None`` 时抛 ``TypeError``。这个异常发生在消息接收线程里，被
``_pipeRecvMonitor`` 的 ``except Exception`` 捕获后只打一行日志 —— 任务**既不会进
``upload_tasks``、也不会进 ``failed_tasks``**：那些产物永远不会被重传，也永远不会被
清理，只是悄悄占着磁盘（与历史上"清单丢了 = 文件永远堆积"是同一种静默失败）。

修复后：显式判定、记 error 日志、直接返回，不抛异常、不建任务。
"""
from __future__ import annotations

import queue
import unittest
from unittest import mock

from DMR.Uploader import Uploader
from DMR.utils import PipeMessage
from unit_tests.support import DMRTestCase


class TestAddTaskEmptyFiles(DMRTestCase):
    def _uploader(self):
        send, recv = queue.Queue(), queue.Queue()
        # Uploader.__init__ 会去读真实的 .temp/failed_uploads.json，
        # 不隔离的话断言会被生产数据污染（实测踩过）。
        with mock.patch.object(Uploader, 'load_failed_tasks', lambda self: None):
            up = Uploader((send, recv), nuploaders=1)
        self.addCleanup(setattr, up, "stoped", True)
        return up

    @staticmethod
    def _msg(files):
        return PipeMessage(
            source='replay/x',
            target='uploader',
            event='newtask',
            request_id='req-1',
            data={'files': files, 'upload_group': 'g1', 'engine': 'subprocess'},
        )

    def test_empty_list_is_dropped_without_exception(self):
        up = self._uploader()
        up.add_task(self._msg([]))

        self.assertEqual(up.upload_tasks, {}, '空任务不应进入上传队列')
        self.assertEqual(up.failed_tasks, {}, '空任务也不应进失败清单')

    def test_none_files_is_dropped_without_exception(self):
        up = self._uploader()
        up.add_task(self._msg(None))

        self.assertEqual(up.upload_tasks, {})

    def test_missing_files_key_is_dropped_without_exception(self):
        up = self._uploader()
        up.add_task(PipeMessage(
            source='replay/x', target='uploader', event='newtask',
            request_id='req-2', data={'upload_group': 'g1'},
        ))

        self.assertEqual(up.upload_tasks, {})


if __name__ == "__main__":
    unittest.main()
