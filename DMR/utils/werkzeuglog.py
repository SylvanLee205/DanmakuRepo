"""把 werkzeug（WebUI 的 HTTP 服务）的日志接进 DMR 的日志体系。

## 为什么需要这个模块（2026-12-13 实查事故）

用户在控制台看到「一堆 code 400」，翻 `logs/*.log` 却**一条都没有**，
以为是日志漏写或者被谁删了。实测复现后确认：**两边看到的是两个不同的流**。

根因藏在 Python logging 的层级里：

1. `main.py` 把 handler 挂在**具名 logger `DMR`** 上，**root logger 一个 handler 都没有**；
2. `webapi.create_app()` 把 `werkzeug` logger 设成 `ERROR`（为了压掉正常访问日志），
   `werkzeug` 自己**没有 handler**、`propagate=True`；
3. werkzeug 的 `_log()` 在第一次打日志时检查「整条 logger 链上有没有 handler 能处理这个级别」
   （`_has_level_handler`）。因为 root 是空的 → 判定为「没有」→
   自己挂一个 `_ColorStreamHandler`，而那个 handler 写的是 **`sys.stderr`**。

于是：werkzeug 的所有输出（包括 `code 400, message Bad request syntax`）
**只进 stderr（= 控制台窗口），永远不进 `logs/DMR-*.log`**。
`Start_Render.bat` 里 stderr 和 stdout 都指向同一个控制台，所以控制台看得见、
日志里查不到 —— 现象完全对得上。

## 这些 400 到底是什么

不是程序出错，是 **HTTP 解析器拒绝了不合法请求**。最常见的一种正是我们自己踩的坑：
把 `https://<IP>:5000` 打进浏览器 → 浏览器先发 **TLS ClientHello**
（`16 03 01 ...`），而 5000 是**明文端口**，werkzeug 把它当 HTTP 请求行解析 →
`Bad request syntax` → 回 400。其余来源是局域网/互联网的端口扫描器。

## 这个模块做两件事

1. **落盘**：把 werkzeug 的原始日志行接上 `file_handler`，以后再出现就能在
   `logs/` 里查到（含对端 IP 与原因短语），不再"控制台有、日志没有"。
2. **降噪**：控制台不再一条一条刷屏，而是**每个状态码每个窗口只提示一次**，
   并附上「此前还有 N 次同类已合并」。提示文案里直接给排查方向，
   省得下次又被"一堆 400"吓一遍。

正常访问日志（2xx/3xx）仍然由 `webapi` 的 `setLevel(ERROR)` 压掉，不受影响。
"""
from __future__ import annotations

import logging
import re
import sys
import threading
import time

#: werkzeug 的 4xx 文案形如 ``127.0.0.1 - - [13/Dec/2026 11:39:58] code 400, message Bad request syntax ('...')``
_CODE_RE = re.compile(r'\bcode (\d{3})\b')

#: 4xx 的成因提示。给的是**排查方向**，不是复述状态码名称 ——
#: 用户看到的"一堆 400"里，90% 是把 https 打到明文端口，直接说破最省事。
_HINTS = {
    '400': ('请求语法不合法：最常见的是把 https:// 打到明文端口（5000 不收 TLS，'
            '浏览器发来的是 TLS 握手包），其次是端口扫描。已忽略，不影响录制。'),
    '404': '路径不存在（浏览器书签过期 / 爬虫探测），已忽略。',
    '405': 'HTTP 方法不被该路径允许，已忽略。',
    '408': '客户端请求超时，已忽略。',
    '413': '请求体过大，已忽略。',
    '414': '请求 URI 过长（扫描器特征），已忽略。',
    '505': 'HTTP 版本号不被支持（例如请求行里写 HTTP/9.9），已忽略。',
}


class _AggregateHandler(logging.Handler):
    """控制台侧的聚合器：4xx 按「状态码 + 时间窗」合并，其余原样透出。

    为什么不用 ``Filter`` 而用 ``Handler``：Filter 只能决定"这条要不要"，
    没法表达"这一类我攒够 N 条再说一句"。聚合必须自己持有状态。
    """

    #: 标记：用于 ``install()`` 里识别并清理自己上次挂的 handler（避免重复安装）
    _dmr_werkzeug = True

    def __init__(self, console_handler: logging.Handler, stream=None,
                 window: float = 60.0) -> None:
        super().__init__(logging.DEBUG)
        self._console = console_handler
        # 默认写进 console_handler 自己那个流（main.py 里就是 sys.stdout）。
        # 之前写成 ``sys.stdout``：那是 import 时刻的快照，测试里替换成
        # StringIO 的就写不进去；而且重定向 stdout 后也会写丢。
        self._stream = stream if stream is not None else getattr(
            console_handler, 'stream', sys.stdout)
        self._window = float(window)
        #: 时钟可注入（单测里推进时间，验证「窗口过后真的会再提示一次」）
        self._clock = time.monotonic
        self._lock = threading.Lock()
        #: code -> {'pending': 窗口内已抑制的条数, 'last': 上次提示的 monotonic 时刻}
        self._state: dict[str, dict] = {}

    # -- 对外 ---------------------------------------------------------

    def emit(self, record: logging.LogRecord) -> None:      # noqa: D102
        try:
            msg = record.getMessage()
        except Exception:                                   # noqa: BLE001
            return
        m = _CODE_RE.search(msg)
        code = m.group(1) if m else ''
        peer = msg.split(' - - ', 1)[0].strip() or '?'

        if not code:
            # 不是 HTTP 状态码日志（例如 werkzeug 内部其它 error），原样透出
            self._write(f'WebUI {msg}')
            return

        if not code.startswith('4'):
            # 5xx 是**真问题**（服务端出错），绝不聚合、绝不吞：一条一条留
            self._write(f'WebUI {code} 来自 {peer}: {msg}')
            return

        now = self._clock()
        with self._lock:
            st = self._state.setdefault(code, {'pending': 0, 'last': 0.0})
            # 窗口内已经提示过 → 只累计，不再刷屏
            if st['last'] and now - st['last'] < self._window:
                st['pending'] += 1
                return
            merged, st['pending'] = st['pending'], 0
            st['last'] = now
        hint = _HINTS.get(code, '客户端请求不合法，已忽略。')
        text = f'WebUI {code} 来自 {peer}：{hint}'
        if merged:
            text += f'（此前 {self._window:.0f} 秒内另 {merged} 次同类已合并）'
        self._write(text)

    # -- 内部 ---------------------------------------------------------

    def _write(self, text: str) -> None:
        """直接写控制台流。

        不走 ``logger.warning``：那条路会同时写进日志文件，而文件里已经有
        werkzeug 的**原始行**（由 ``file_handler`` 提供）。原文 + 摘要各留一份
        已经够用，再叠一条摘要进文件只会让日志更难读。
        """
        # 用户显式要求只留 ERROR 时不该被这条 WARNING 打扰
        try:
            if self._console.level > logging.WARNING:
                return
        except Exception:                                   # noqa: BLE001
            pass
        try:
            stamp = time.strftime('%Y-%m-%d %H:%M:%S')
            self._stream.write(f'[{stamp}][WARNING]: {text}\n')
            self._stream.flush()
        except Exception:                                   # noqa: BLE001
            pass


class _NotOwnedFilter(logging.Filter):
    """放行「不归 DMR 管」的记录，给 root 上那份 file_handler 用。

    背景：`main.py` 的 handler 只挂在具名 logger ``DMR`` 上，root 是空的。
    于是**所有第三方库**（urllib3 / aiohttp / requests / websockets …）
    的 WARNING、ERROR 都进不了日志文件 —— werkzeug 的 400 就是这么丢的
    （同一个根因，只是它更显眼）。

    这里把 file_handler 也挂到 root，但用 filter 排除两类：
      · ``DMR*``     —— 已经由 ``DMR`` logger 自己的 handler 写过一遍
      · ``werkzeug`` —— 已经由 ``install()`` 装的 relay 写过一遍（并改了 module 名）
    否则同一条日志会在文件里出现两三次。
    """

    _PREFIXES = ('DMR', 'werkzeug')

    def filter(self, record: logging.LogRecord) -> bool:      # noqa: D102
        name = record.name or ''
        return not any(name == p or name.startswith(p + '.')
                       for p in self._PREFIXES)


class _NamedRelayHandler(logging.Handler):
    """把记录转发给另一个 handler，同时把「模块名」改成 ``werkzeug``。

    为什么需要：`main.py` 的文件 formatter 用的是 ``%(module)s``，
    而 werkzeug 的日志是在 ``werkzeug._internal`` 里创建的，
    直接落盘会写成 ``[_internal][ERROR]:`` —— 事后翻日志根本认不出这是谁打的。
    改成 ``[werkzeug][ERROR]:`` 才一眼能懂。
    """

    #: 标记：用于 ``install()`` 里识别并清理自己上次挂的 handler
    _dmr_werkzeug = True

    def __init__(self, target: logging.Handler) -> None:
        super().__init__(logging.DEBUG)
        self._target = target

    def emit(self, record: logging.LogRecord) -> None:      # noqa: D102
        # 浅拷贝后改字段：直接改原 record 会连带影响同一条日志的其它 handler
        clone = logging.makeLogRecord(record.__dict__.copy())
        clone.module = 'werkzeug'
        clone.name = 'werkzeug'
        try:
            self._target.handle(clone)
        except Exception:                                   # noqa: BLE001
            self.handleError(record)


def install(dmr_logger: logging.Logger, file_handler: logging.Handler,
            console_handler: logging.Handler, *, window: float = 60.0):
    """把 werkzeug 日志接到 DMR 的 handler 上。

    必须在**任何** WebUI 请求之前调用（`main.py` 里紧跟 handler 创建之后）。
    重复调用是安全的：会先清掉自己上次装的 handler。

    :returns: 装好的聚合 handler（测试可直接驱动它）
    """
    wlog = logging.getLogger('werkzeug')

    # 清掉 werkzeug 自己挂的 stderr handler（_ColorStreamHandler）以及本函数
    # 上次装的那两份。否则一条日志会走多个 handler：既进聚合器，又原样打到
    # stderr —— 正是我们要消除的刷屏。
    for h in list(wlog.handlers):
        wlog.removeHandler(h)

    # ① 原始行落盘：以后在 logs/ 里能查到对端 IP 与原因短语
    wlog.addHandler(_NamedRelayHandler(file_handler))

    # ② 控制台走聚合，避免 4xx 刷屏
    agg = _AggregateHandler(console_handler, window=window)
    agg.setFormatter(logging.Formatter('%(message)s'))
    wlog.addHandler(agg)

    # ③ 别再往 root 冒：root 上没有给 'DMR.*' 用的 handler，冒上去只会触发
    #    lastResort（最后兜底的 stderr handler），又是一次重复输出。
    wlog.propagate = False

    # ④ 把第三方库的告警也接进日志文件（root 平时是空的）。
    #    这一步不是"顺手做的"：werkzeug 的 400 丢失只是同一个根因最显眼的那例，
    #    urllib3 / aiohttp 的重试与告警同样一直没落盘。
    _attach_root_file_handler(dmr_logger, file_handler)

    return agg


def _attach_root_file_handler(dmr_logger: logging.Logger,
                              file_handler: logging.Handler) -> None:
    """给 root 挂一份只收「第三方库」的 file_handler（幂等）。"""
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, '_dmr_root_file', False):
            root.removeHandler(h)

    relay = _NamedRelayHandler(file_handler)
    relay._dmr_root_file = True
    relay.addFilter(_NotOwnedFilter())
    root.addHandler(relay)

    # 'DMR' 不再往上冒，避免同一条日志被 root 那份再写一次
    dmr_logger.propagate = False
