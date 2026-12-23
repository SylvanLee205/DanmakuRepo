# -*- coding: utf-8 -*-
"""WebUI「控制台」页的数据源：读日志文件还原终端输出 + 运行状态辅助。

为什么读日志文件，而不是抓进程内的 logging handler：
* 终端（console）只是 INFO 级别的 StreamHandler（见 ``main.py``）；DMR 跑在
  服务层（session 0，没有控制台窗口）时根本没有窗口可看，但日志文件一直在写
  （DEBUG 全量）。
* 从文件 tail 出来的内容不依赖进程内的 handler 状态，重启、换进程后照样能看。
* 「程序是否还在干活」的判断也落在这份文件上：最后写入时间 + 最后一条 [心跳]。

终端视图的过滤规则与 ``main.py::_ConsoleNoiseFilter`` 保持一致：
  · 只显示 INFO 及以上（DEBUG 默认不显示）；
  · engine 的消息字典（以 ``{`` 开头且含 ``source``）不显示，除非含错误关键字。
"""
from __future__ import annotations

import os
import re

#: 日志文件的行格式（file_handler 的 Formatter）：
#:   [2026-12-23 21:31:34,871][liveevents][PROGRESS]: 城堡...
_LINE_RE = re.compile(
    r'^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:,(\d{3}))?\]\[([^\]]+)\]\[([A-Za-z]+)\]: ?(.*)$'
)

#: 文件里的级别名 → 数值（PROGRESS=25 是 main.py 自定义级，落在 INFO 与 WARNING 之间）
LEVEL_NUM = {
    'DEBUG': 10, 'INFO': 20, 'PROGRESS': 25, 'WARNING': 30, 'WARN': 30,
    'ERROR': 40, 'CRITICAL': 50,
}

#: 终端默认级别（main.py ``--quiet`` 默认 info）
CONSOLE_MIN_LEVEL = 20

#: 与 main.py::_ConsoleNoiseFilter._KEEP_KEYWORDS 相同
_ENGINE_NOISE_KEEP = ('error', 'fail', 'warn', 'exception', 'traceback',
                      '错误', '失败', '异常')

#: 单次最多读这么多字节（首次/重置时取文件末尾这么多；增量时单次最多推进这么多）
DEFAULT_TAIL_BYTES = 256 * 1024


def is_log_filename(name: str) -> bool:
    """是否为合法的 DMR 日志文件名。

    只接受单层文件名 ``DMR-*.log``；带路径分隔符、``..``、或轮转后的
    ``.log.2026-12-20`` 一律拒绝 —— 路由参数来自 URL，不能拿它拼任意路径。
    """
    if not name or not isinstance(name, str):
        return False
    if name != os.path.basename(name) or '/' in name or '\\' in name:
        return False
    return name.startswith('DMR-') and name.endswith('.log') and len(name) > len('DMR-.log')


def find_current_log(logs_dir: str = 'logs'):
    """找当前正在写的 DMR 日志：``logs/`` 下 mtime 最新的 ``DMR-*.log``。

    轮转后的文件（``DMR-xxx.log.2026-12-20``）不以 ``.log`` 结尾，天然被排除。
    找不到返回 ``None``。
    """
    try:
        names = os.listdir(logs_dir)
    except OSError:
        return None
    best, best_m = None, -1.0
    for n in names:
        if not is_log_filename(n):
            continue
        p = os.path.join(logs_dir, n)
        try:
            m = os.path.getmtime(p)
        except OSError:
            continue
        if m > best_m:
            best, best_m = p, m
    return best


def parse_line(line: str):
    """解析一行日志为 dict（ts/module/level/msg）；不是标准行返回 ``None``。"""
    m = _LINE_RE.match(line)
    if not m:
        return None
    ts, ms, module, level, msg = m.groups()
    return {
        'ts': ts + (',' + ms if ms else ''),
        'module': module,
        'level': level.upper(),
        'msg': msg,
    }


def console_visible(module: str, level: str, msg: str) -> bool:
    """该条日志在终端（控制台）里会不会显示。规则同 main.py 的 console handler。"""
    if LEVEL_NUM.get(str(level).upper(), 20) < CONSOLE_MIN_LEVEL:
        return False
    if module == 'engine' and str(msg).lstrip().startswith('{'):
        low = str(msg).lower()
        if not any(k in low for k in _ENGINE_NOISE_KEEP):
            if 'source' in str(msg):
                return False
    return True


def _parse_entries(raw_lines):
    """把若干原始行合成条目：续行（traceback 等）挂到上一条的 msg 后面。"""
    entries = []
    for line in raw_lines:
        line = line.rstrip('\r')
        e = parse_line(line)
        if e is not None:
            entries.append(e)
        elif entries:
            entries[-1]['msg'] += '\n' + line
        elif line.strip():
            # 片段开头的续行（增量读取从半条 traceback 中间开始时）：单独成条
            entries.append({'ts': '', 'module': '', 'level': 'INFO', 'msg': line})
    return entries


def _visible(entry: dict, want_debug: bool) -> bool:
    if want_debug:
        return True
    return console_visible(entry['module'], entry['level'], entry['msg'])


def tail_log(path: str, *, offset=None, level: str = 'info', limit: int = 300,
             max_bytes: int = DEFAULT_TAIL_BYTES) -> dict:
    """读取日志尾部，供 WebUI 控制台轮询。

    * ``offset is None``（首次 / 重置）：读文件末尾 ``max_bytes`` 字节，返回其中
      可见条目（最多 ``limit`` 条），``reset=True``，``offset`` 给到文件当前大小。
    * ``offset`` 给定且有效：只返回 ``offset`` 之后**新增的完整行**；没有新行时
      ``lines=[]``。只消费到最后一个换行符为止，半行留到下次。
    * 文件变小（被截断）或 offset 越界：自动按重置处理。

    返回：``{lines, offset, reset, size, mtime, file, more, error}``。
    """
    out = {'lines': [], 'offset': 0, 'reset': False, 'size': 0, 'mtime': 0.0,
           'file': os.path.basename(path) if path else '', 'more': False, 'error': ''}
    if not path:
        out['error'] = 'no log file'
        return out
    try:
        st = os.stat(path)
    except OSError as e:
        out['error'] = str(e)
        return out
    size = st.st_size
    out['size'] = size
    out['mtime'] = st.st_mtime
    want_debug = str(level).lower() == 'debug'
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = 300

    reset = offset is None or offset < 0 or offset > size
    if reset:
        out['reset'] = True
        start = max(0, size - max_bytes)
        with open(path, 'rb') as f:
            f.seek(start)
            chunk = f.read(size - start)
        raw_lines = chunk.decode('utf-8', errors='replace').split('\n')
        if start > 0:
            raw_lines = raw_lines[1:]          # 从文件中间开始，第一行大概率是半行
        if raw_lines and raw_lines[-1] == '':
            raw_lines.pop()                    # 文件以 \n 结尾，split 出来的空尾巴
        visible = [e for e in _parse_entries(raw_lines) if _visible(e, want_debug)]
        out['lines'] = visible[-limit:]
        out['offset'] = size
        return out

    if offset == size:
        out['offset'] = offset
        return out
    try:
        with open(path, 'rb') as f:
            f.seek(offset)
            chunk = f.read(min(max_bytes, size - offset))
    except OSError as e:
        out['error'] = str(e)
        out['offset'] = offset
        return out
    nl = chunk.rfind(b'\n')
    if nl < 0:
        out['offset'] = offset                 # 还没写完整一行，下次再来
        return out
    consumed = nl + 1
    raw_lines = chunk[:consumed].decode('utf-8', errors='replace').split('\n')
    if raw_lines and raw_lines[-1] == '':
        raw_lines.pop()
    visible = [e for e in _parse_entries(raw_lines) if _visible(e, want_debug)]
    out['lines'] = visible[-limit:]
    out['offset'] = offset + consumed
    out['more'] = out['offset'] < size
    return out


def scan_last_heartbeat(path: str, max_bytes: int = 512 * 1024):
    """从日志尾部找最近一条 ``[心跳]`` 记录，返回 ``{ts, msg}`` 或 ``None``。

    DMR 每 30 分钟打一条「[心跳] 程序运行中，监听 N 个主播。」—— 没有主播开播时
    日志可能长时间没新行，这条是判断「进程还在转」的兜底依据。
    """
    if not path:
        return None
    try:
        st = os.stat(path)
        start = max(0, st.st_size - max_bytes)
        with open(path, 'rb') as f:
            f.seek(start)
            text = f.read(st.st_size - start).decode('utf-8', errors='replace')
    except OSError:
        return None
    lines = text.split('\n')
    if start > 0:
        lines = lines[1:]
    for line in reversed(lines):
        e = parse_line(line)
        if e and '心跳' in e['msg']:
            return {'ts': e['ts'], 'msg': e['msg']}
    return None


def format_uptime(seconds) -> str:
    """把秒数格式化成「X 天 X 小时 X 分」之类的中文时长。"""
    try:
        s = int(max(0, float(seconds)))
    except (TypeError, ValueError):
        return '—'
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f'{d} 天 {h} 小时 {m} 分'
    if h:
        return f'{h} 小时 {m} 分'
    if m:
        return f'{m} 分 {s} 秒'
    return f'{s} 秒'
