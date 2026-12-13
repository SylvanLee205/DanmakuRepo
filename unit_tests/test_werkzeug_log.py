"""WebUI 的 HTTP 服务器（werkzeug）日志接入（``DMR/utils/werkzeuglog.py``）。

覆盖点（对应 2026-12-13 「控制台一堆 code 400、日志里一条没有」）：

- werkzeug 的日志**落进日志文件**（含对端 IP 与原因短语）；
- 4xx 在控制台按「状态码 + 时间窗」聚合，不逐条刷屏，且合并条数如实给出；
- 5xx 不聚合，原样透出（那是真问题，不能被降噪吃掉）；
- ``--quiet=error`` 时聚合提示不再出现；
- 重复 ``install()`` 不会叠加 handler（否则一条日志会被写两遍）。

用例完全不联网、不起 Flask：直接构造 ``LogRecord`` 喂 handler，
并用独立的 logger 名隔离（werkzeug logger 是全局单例，用完要还原）。
"""
from __future__ import annotations

import io
import logging
import unittest

from unit_tests.support import DMRTestCase

_WERKZEUG = 'werkzeug'


def _record(logger_name: str, message: str, level=logging.ERROR) -> logging.LogRecord:
    return logging.LogRecord(name=logger_name, level=level, pathname=__file__,
                             lineno=1, msg=message, args=(), exc_info=None)


class WerkzeugLogTestCase(DMRTestCase):
    def setUp(self):
        super().setUp()
        self.wlog = logging.getLogger(_WERKZEUG)
        self._saved = (list(self.wlog.handlers), self.wlog.level, self.wlog.propagate)
        self.wlog.handlers = []
        self.wlog.setLevel(logging.ERROR)
        # 与 main.py 一致：handler 挂在具名 logger 'DMR' 上，root 保持空
        self.root = logging.getLogger()
        self._root_saved = (list(self.root.handlers), self.root.level)
        self.root.handlers = []

        self.console_stream = io.StringIO()
        self.file_stream = io.StringIO()
        self.console = logging.StreamHandler(self.console_stream)
        self.console.setLevel(logging.INFO)
        self.file_h = logging.StreamHandler(self.file_stream)
        self.file_h.setLevel(logging.DEBUG)
        self.file_h.setFormatter(
            logging.Formatter('%(levelname)s %(message)s'))

        self.addCleanup(self._restore)

    def _restore(self):
        handlers, level, propagate = self._saved
        self.wlog.handlers = handlers
        self.wlog.setLevel(level)
        self.wlog.propagate = propagate
        self.root.handlers = self._root_saved[0]
        self.root.setLevel(self._root_saved[1])

    # -- 辅助 ---------------------------------------------------------

    def install(self, window: float = 60.0):
        from DMR.utils.werkzeuglog import install

        return install(self.wlog, self.file_h, self.console, window=window)

    def console_text(self) -> str:
        self.console_stream.flush()
        return self.console_stream.getvalue()

    def file_text(self) -> str:
        return self.file_stream.getvalue()

    # -- 落盘 ---------------------------------------------------------

    def test_code400_is_written_to_log_file(self):
        self.install()
        msg = ("127.0.0.1 - - [13/Dec/2026 11:39:58] "
               "code 400, message Bad request syntax ('\\x16\\x03\\x01')")
        self.wlog.error(msg)

        self.assertIn('code 400', self.file_text())
        self.assertIn('Bad request syntax', self.file_text())

    def test_log_file_shows_werkzeug_as_module(self):
        """日志里的模块名必须写成 ``werkzeug``，不是 ``_internal``。

        ``%(module)s`` 取的是打日志的**文件**名，而 werkzeug 的日志是在
        ``werkzeug/_internal.py`` 里创建的 —— 不改的话日志会写成
        ``[_internal][ERROR]:``，事后翻日志认不出是谁打的。
        """
        self.file_h.setFormatter(logging.Formatter('[%(module)s]: %(message)s'))
        self.install()
        self.wlog.error('1.1.1.1 - - [x] code 400, message Bad')

        self.assertIn('[werkzeug]:', self.file_text())
        self.assertNotIn('_internal', self.file_text())

    def test_werkzeug_keeps_no_own_handler(self):
        """装完之后 werkzeug 自己那套写 stderr 的 handler 必须被摘掉。"""
        self.wlog.addHandler(logging.StreamHandler(io.StringIO()))
        self.assertNotEqual(len(self.wlog.handlers), 0)

        self.install()

        # install 后只剩：file_handler + 聚合器
        self.assertEqual(len(self.wlog.handlers), 2)
        self.assertFalse(self.wlog.propagate)

    def test_install_is_idempotent(self):
        self.install()
        self.install()
        self.install()

        self.assertEqual(len(self.wlog.handlers), 2)
        self.wlog.error('127.0.0.1 - - [x] code 400, message Bad')
        # 只落盘一次
        self.assertEqual(self.file_text().count('code 400'), 1)

    # -- 聚合降噪 ------------------------------------------------------

    def test_repeated_400_is_aggregated_on_console(self):
        agg = self.install(window=60)
        for _ in range(9):
            self.wlog.error('1.2.3.4 - - [x] code 400, message Bad request syntax')

        text = self.console_text()
        # 只提示一次，不逐条刷屏
        self.assertEqual(text.count('WebUI 400'), 1)
        # 落盘是原始的 9 条，一条不少
        self.assertEqual(self.file_text().count('code 400'), 9)
        # 聚合提示里给出成因
        self.assertIn('明文端口', text)
        self.assertIsNotNone(agg)

    def test_aggregation_reports_merged_count_after_window(self):
        agg = self.install(window=60)
        t = [1000.0]
        agg._clock = lambda: t[0]

        self.wlog.error('1.2.3.4 - - [x] code 400, message A')   # 首次提示
        for _ in range(3):
            self.wlog.error('1.2.3.4 - - [x] code 400, message A')  # 窗口内 → 只累计
        self.assertEqual(self.console_text().count('WebUI 400'), 1)

        t[0] += 120                                   # 窗口过去
        self.wlog.error('1.2.3.4 - - [x] code 400, message A')

        text = self.console_text()
        self.assertEqual(text.count('WebUI 400'), 2)
        self.assertIn('另 3 次同类已合并', text)

    def test_different_codes_are_counted_separately(self):
        self.install(window=60)
        self.wlog.error('1.1.1.1 - - [x] code 400, message A')
        self.wlog.error('1.1.1.1 - - [x] code 505, message B')
        self.wlog.error('1.1.1.1 - - [x] code 400, message A')

        text = self.console_text()
        self.assertEqual(text.count('WebUI 400'), 1)
        self.assertEqual(text.count('WebUI 505'), 1)

    def test_5xx_is_not_aggregated(self):
        self.install(window=60)
        for _ in range(3):
            self.wlog.error('1.1.1.1 - - [x] code 500, message Internal Server Error')

        text = self.console_text()
        self.assertEqual(text.count('WebUI 500'), 3)
        self.assertEqual(self.file_text().count('code 500'), 3)

    def test_message_without_status_code_still_passes(self):
        """没匹配到 code 的行（例如自定义 error）不能凭空吞掉。"""
        self.install()
        self.wlog.error('something exploded')

        self.assertIn('something exploded', self.console_text())
        self.assertIn('something exploded', self.file_text())

    def test_silent_when_console_level_is_error(self):
        """`--quiet=error` 时聚合提示不该再打扰用户。"""
        self.console.setLevel(logging.ERROR)
        self.install()
        self.wlog.error('1.1.1.1 - - [x] code 400, message A')

        self.assertEqual(self.console_text(), '')
        # 但日志文件照常留证据
        self.assertIn('code 400', self.file_text())

    def test_hint_covers_unknown_4xx(self):
        self.install()
        self.wlog.error('1.1.1.1 - - [x] code 429, message Too Many Requests')

        text = self.console_text()
        self.assertIn('WebUI 429', text)
        self.assertIn('不合法', text)


class WerkzeugRealisticFlowTestCase(DMRTestCase):
    """更贴近真实链路：只挂 file_handler 与聚合器，用 logger.error() 驱动。

    真实调用栈是 ``werkzeug._log('error', ...)`` → ``logger.error(msg)``，
    这里省掉 werkzeug 内部，直接打 logger，验证的是「接线是否正确」。
    """

    def test_peer_ip_is_extracted(self):
        wlog = logging.getLogger('werkzeug')
        saved = (list(wlog.handlers), wlog.level, wlog.propagate)
        self.addCleanup(lambda: (setattr(wlog, 'handlers', saved[0]),
                                 wlog.setLevel(saved[1]),
                                 setattr(wlog, 'propagate', saved[2])))
        wlog.handlers = []
        wlog.setLevel(logging.ERROR)

        out = io.StringIO()
        console = logging.StreamHandler(out)
        console.setLevel(logging.INFO)
        from DMR.utils.werkzeuglog import install

        install(wlog, logging.NullHandler(), console)

        wlog.error('192.168.5.31 - - [x] code 400, message Bad request syntax')
        self.assertIn('192.168.5.31', out.getvalue())


class ThirdPartyLogTestCase(DMRTestCase):
    """第三方库（urllib3 / aiohttp …）的告警也要能落盘。

    同一个根因：handler 只挂在 ``DMR`` logger 上，root 是空的。
    werkzeug 的 400 之所以"控制台有、日志没有"是这个原因，而其余第三方库
    的 WARNING/ERROR 其实**一直**没进日志，只是没人注意到。
    """

    def setUp(self):
        super().setUp()
        self.root = logging.getLogger()
        self._saved_root = (list(self.root.handlers), self.root.level)
        self.root.handlers = []
        self.root.setLevel(logging.WARNING)

        self.dmr = logging.getLogger('DMR')
        self._saved_dmr = (list(self.dmr.handlers), self.dmr.level, self.dmr.propagate)
        self.dmr.handlers = []
        self.dmr.setLevel(logging.DEBUG)

        self.wlog = logging.getLogger('werkzeug')
        self._saved_w = (list(self.wlog.handlers), self.wlog.level, self.wlog.propagate)
        self.wlog.handlers = []
        self.wlog.setLevel(logging.ERROR)

        self.addCleanup(self._restore)

        self.file_stream = io.StringIO()
        self.file_h = logging.StreamHandler(self.file_stream)
        self.file_h.setFormatter(logging.Formatter('[%(name)s][%(message)s]'))
        self.console = logging.StreamHandler(io.StringIO())
        self.console.setLevel(logging.INFO)

    def _restore(self):
        for logger, saved in ((self.root, self._saved_root),
                              (self.dmr, self._saved_dmr),
                              (self.wlog, self._saved_w)):
            logger.handlers = saved[0]
        self.root.setLevel(self._saved_root[1])
        self.dmr.setLevel(self._saved_dmr[1])
        self.wlog.setLevel(self._saved_w[1])
        self.dmr.propagate = self._saved_dmr[2]
        self.wlog.propagate = self._saved_w[2]

    def test_third_party_warning_reaches_file(self):
        from DMR.utils.werkzeuglog import install

        install(self.dmr, self.file_h, self.console)
        logging.getLogger('urllib3.connectionpool').warning('Connection pool is full')

        self.assertIn('Connection pool is full', self.file_stream.getvalue())

    def test_dmr_own_log_is_not_duplicated(self):
        """``DMR`` 自己的日志由它自己的 handler 写一次，不能被 root 那份再写一次。"""
        from DMR.utils.werkzeuglog import install

        # 复刻 main.py：file_handler 同时挂在 'DMR' 自己身上
        self.dmr.addHandler(self.file_h)
        install(self.dmr, self.file_h, self.console)
        logging.getLogger('DMR.engine').info('DMR 自己的一条')

        self.assertEqual(self.file_stream.getvalue().count('DMR 自己的一条'), 1)

    def test_werkzeug_log_is_not_duplicated(self):
        from DMR.utils.werkzeuglog import install

        install(self.dmr, self.file_h, self.console)
        self.wlog.error('1.1.1.1 - - [x] code 400, message Bad')

        self.assertEqual(self.file_stream.getvalue().count('code 400'), 1)

    def test_root_file_handler_is_idempotent(self):
        from DMR.utils.werkzeuglog import install

        install(self.dmr, self.file_h, self.console)
        install(self.dmr, self.file_h, self.console)
        install(self.dmr, self.file_h, self.console)

        logging.getLogger('aiohttp.client').error('boom')
        self.assertEqual(self.file_stream.getvalue().count('boom'), 1)


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
