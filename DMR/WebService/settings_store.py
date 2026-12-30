# -*- coding: utf-8 -*-
"""可视化全局设置与单主播表单读写（保留 YAML 注释、原子写、自动备份）。

原则：
  - 不使用 ``yaml.safe_dump`` 整份覆写 ``global.yml``，避免抹掉所有中文说明注释；
  - 用缩进路径栈做行级替换（``patch_yaml_lines``），支持标量、单行列表与多行 ``[...]`` 流式列表；
  - 修改前后均经过 ``yaml.safe_load`` 校验；
  - 写 ``global.yml`` 前自动备份到 ``.temp/global.yml.bak-<timestamp>``，再原子替换；
  - 敏感信息（Bark URL / 抖音弹幕 Cookie）绝不在界面或日志里明文回显。
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import time
from typing import Any

import yaml

from DMR.paths import TEMP

logger = logging.getLogger(__name__)

_KEY_RE = re.compile(r'^([ \t]*)([A-Za-z0-9_.-]+):(.*)$')
_HEX6_RE = re.compile(r'^[0-9a-fA-F]{6}$')
_COOKIE_PLACEHOLDER = """# 抖音弹幕专用小号 Cookie（此文件位于 .login_info/，已被 .gitignore 忽略，绝不会进入 git）
#
# 使用方法：
#   1. 用浏览器登录一个【抖音小号】（不建议用主号），打开任意 https://live.douyin.com/ 直播间
#   2. 按 F12 -> Network（网络）-> 刷新页面 -> 点开任意 live.douyin.com 请求 -> 复制 Request Headers 里的 Cookie 值
#   3. 直接粘贴到本文件下面（支持整行 Cookie 字符串、JSON 字典，或浏览器扩展导出的 JSON 数组）
#
# 说明：
#   - 留空或只保留 # 注释行时，程序会自动降级为匿名免登录模式，不会报错。
#   - 仅用于弹幕 WebSocket 连接，不用于开播状态轮询，降低小号风控概率。
"""


def _atomic_write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write(content)
    os.replace(tmp, path)


def _split_inline_comment(rest: str) -> tuple[str, str]:
    """把 YAML 冒号后的 ``value  # comment`` 拆成 ``(value_part, comment_part)``，忽略引号内 ``#``。"""
    in_quote = None
    for i, ch in enumerate(rest):
        if ch in ("'", '"'):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == '#' and in_quote is None:
            if i == 0 or rest[i - 1].isspace():
                return rest[:i].rstrip(), rest[i:]
    return rest.rstrip(), ''


def _bracket_delta(text: str) -> int:
    """按引号状态统计一行内方括号 ``[`` 与 ``]`` 的净深度变化（忽略注释与引号内字符）。"""
    val_part, _ = _split_inline_comment(text)
    in_quote = None
    depth = 0
    for i, ch in enumerate(val_part):
        if ch in ("'", '"'):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                # 处理单引号转义 ''
                if ch == "'" and i + 1 < len(val_part) and val_part[i + 1] == "'":
                    continue
                in_quote = None
        elif in_quote is None:
            if ch == '[':
                depth += 1
            elif ch == ']':
                depth -= 1
    return depth


def _quote_yaml_str(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _format_yaml_flow_list(items: list[Any], indent_str: str) -> str:
    """将参数列表格式化为易读的 YAML 流式列表（按 ``-flag value`` 成对换行）。"""
    if not items:
        return '[]'
    str_items = [str(x) for x in items]
    if len(str_items) <= 2 and sum(len(x) for x in str_items) <= 28:
        return '[' + ', '.join(_quote_yaml_str(x) for x in str_items) + ']'
    inner = indent_str + '  '
    lines: list[str] = []
    idx = 0
    while idx < len(str_items):
        cur = str_items[idx]
        if cur.startswith('-') and idx + 1 < len(str_items) and not str_items[idx + 1].startswith('-'):
            lines.append(f'{inner}{_quote_yaml_str(cur)}, {_quote_yaml_str(str_items[idx + 1])},')
            idx += 2
        else:
            lines.append(f'{inner}{_quote_yaml_str(cur)},')
            idx += 1
    return '[\n' + '\n'.join(lines) + f'\n{indent_str}]'


def _format_yaml_value(val: Any, *, indent_str: str = '', multiline_list: bool = False,
                       force_quote: bool = False) -> str:
    if val is None:
        return '~'
    if isinstance(val, bool):
        return 'true' if val else 'false'
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return f'{val:g}'
    if isinstance(val, list):
        if multiline_list:
            return _format_yaml_flow_list(val, indent_str)
        return '[' + ', '.join(_quote_yaml_str(item) for item in val) + ']'
    s = str(val)
    if s == '':
        return "''"
    if force_quote:
        return _quote_yaml_str(s)
    if re.fullmatch(r'[A-Za-z0-9_.:/-]+', s) and s.lower() not in (
        'true', 'false', 'null', 'none', 'yes', 'no', 'on', 'off'
    ) and not s.isdigit():
        return s
    return _quote_yaml_str(s)


_MULTILINE_LIST_KEYS = frozenset({
    'render_args.dmrender.vencoder_args',
    'render_args.dmrender.aencoder_args',
    'render_args.dmrender.fallback_vencoder_args',
})
_FORCE_QUOTE_KEYS = frozenset({
    'download_args.live.outlinecolor',
    'download_args.live.font',
})


def patch_yaml_lines(text: str, updates: dict[str, Any]) -> str:
    """按点分隔路径就地更新 YAML 标量、单行列表及多行 ``[...]`` 流式列表，保留注释与排版。

    更新完成后用 ``yaml.safe_load`` 校验，确保产物一定是合法 YAML。
    """
    normalized = text.replace('\r\n', '\n')
    lines = normalized.split('\n')
    pending = dict(updates)

    stack: list[tuple[int, str]] = []
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip(' \t')
        if not stripped or stripped.startswith('#') or stripped.startswith('- '):
            out.append(line)
            i += 1
            continue

        m = _KEY_RE.match(line)
        if not m:
            out.append(line)
            i += 1
            continue

        indent_str, key, rest = m.group(1), m.group(2), m.group(3)
        indent = len(indent_str.expandtabs(2))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key))
        path = '.'.join(k for _, k in stack)

        if path in pending:
            val_part, comment_part = _split_inline_comment(rest)
            raw_new = pending.pop(path)
            new_val = _format_yaml_value(
                raw_new,
                indent_str=indent_str,
                multiline_list=(path in _MULTILINE_LIST_KEYS),
                force_quote=(path in _FORCE_QUOTE_KEYS),
            )
            suffix = f'  {comment_part}' if comment_part else ''
            out.append(f'{indent_str}{key}: {new_val}{suffix}')

            # 若原值是未闭合的多行流式列表 `key: [\n ... \n]`，跳到对应闭合 `]` 行
            depth = _bracket_delta(rest)
            if val_part.lstrip().startswith('[') and depth > 0:
                j = i + 1
                while j < len(lines) and depth > 0:
                    depth += _bracket_delta(lines[j])
                    j += 1
                i = j
                continue

            # 若原值是块级列表（值为空且下一行缩进更深且以 `- ` 开头），跳过旧列表行
            if val_part.strip() == '' and isinstance(raw_new, list):
                j = i + 1
                while j < len(lines):
                    nxt = lines[j]
                    ns = nxt.lstrip(' \t')
                    ni = len(nxt[:len(nxt) - len(ns)].expandtabs(2))
                    if not ns:
                        break
                    if ns.startswith('#') and ni > indent:
                        out.append(nxt)
                        j += 1
                        continue
                    if ns.startswith('- ') and ni > indent:
                        j += 1
                        continue
                    break
                i = j
                continue
        else:
            out.append(line)
            # 若普通未修改键恰好是多行流式列表，直接透传内部行，防止误解析内部缩进
            val_part, _ = _split_inline_comment(rest)
            depth = _bracket_delta(rest)
            if val_part.lstrip().startswith('[') and depth > 0:
                j = i + 1
                while j < len(lines) and depth > 0:
                    out.append(lines[j])
                    depth += _bracket_delta(lines[j])
                    j += 1
                i = j
                continue
        i += 1

    # 对缺失的键做安全补插
    if pending:
        missing_by_parent: dict[str, list[tuple[str, Any, str]]] = {}
        for path, val in pending.items():
            if '.' in path:
                parent, leaf = path.rsplit('.', 1)
                missing_by_parent.setdefault(parent, []).append((leaf, val, path))
            else:
                missing_by_parent.setdefault('', []).append((path, val, path))

        for parent, kv_list in missing_by_parent.items():
            if not parent:
                if out and out[-1].strip():
                    out.append('')
                for leaf, val, full_path in kv_list:
                    out.append(f'{leaf}: {_format_yaml_value(val, multiline_list=(full_path in _MULTILINE_LIST_KEYS), force_quote=(full_path in _FORCE_QUOTE_KEYS))}')
                continue
            inserted = False
            p_stack: list[tuple[int, str]] = []
            for idx, line in enumerate(out):
                st = line.lstrip(' \t')
                if not st or st.startswith('#') or st.startswith('- '):
                    continue
                m = _KEY_RE.match(line)
                if not m:
                    continue
                ind = len(m.group(1).expandtabs(2))
                while p_stack and p_stack[-1][0] >= ind:
                    p_stack.pop()
                p_stack.append((ind, m.group(2)))
                if '.'.join(k for _, k in p_stack) == parent:
                    child_indent = ' ' * (ind + 2)
                    insert_lines = [
                        f'{child_indent}{leaf}: {_format_yaml_value(val, indent_str=child_indent, multiline_list=(full_path in _MULTILINE_LIST_KEYS), force_quote=(full_path in _FORCE_QUOTE_KEYS))}'
                        for leaf, val, full_path in kv_list
                    ]
                    out[idx + 1:idx + 1] = insert_lines
                    inserted = True
                    break
            if not inserted and '.' not in parent:
                if out and out[-1].strip():
                    out.append('')
                out.append(f'{parent}:')
                for leaf, val, full_path in kv_list:
                    out.append(f'  {leaf}: {_format_yaml_value(val, indent_str="  ", multiline_list=(full_path in _MULTILINE_LIST_KEYS), force_quote=(full_path in _FORCE_QUOTE_KEYS))}')

    result = '\n'.join(out)
    parsed = yaml.safe_load(result)
    if not isinstance(parsed, dict):
        raise ValueError('修改后的 YAML 顶层不是字典结构，已取消保存。')
    return result


def _deep_get(data: dict, path: str, default=None):
    cur: Any = data
    for part in path.split('.'):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _format_cli_args(items: Any) -> str:
    """把 ffmpeg 参数列表按 ``-flag value`` 成对换行显示，方便阅读与修改。"""
    if not isinstance(items, list):
        return ''
    vals = [str(x) for x in items]
    lines: list[str] = []
    idx = 0
    while idx < len(vals):
        cur = vals[idx]
        if cur.startswith('-') and idx + 1 < len(vals) and not vals[idx + 1].startswith('-'):
            lines.append(f'{cur} {vals[idx + 1]}')
            idx += 2
        else:
            lines.append(cur)
            idx += 1
    return '\n'.join(lines)


def _parse_cli_args(raw: str, label: str) -> list[str]:
    """解析空格/换行分隔的 ffmpeg 参数列表。"""
    text = (raw or '').strip()
    if not text:
        return []
    try:
        return shlex.split(text, posix=True)
    except ValueError as e:
        raise ValueError(f'{label} 格式有误（检查引号是否闭合）：{e}')


def _mask_bark_url(url: str) -> str:
    raw = str(url or '').strip()
    if not raw:
        return ''
    if '/' in raw:
        prefix, tail = raw.rsplit('/', 1)
        if len(tail) > 6:
            return f'{prefix}/{tail[:3]}***{tail[-3:]}'
        return f'{prefix}/***'
    return '***'


def get_cookie_status(cookie_path: str) -> dict:
    """只读检测抖音弹幕 Cookie 文件状态（绝不返回 Cookie 原文）。"""
    try:
        from DMR.LiveAPI.danmaku.douyin import load_douyin_cookies
        cookies = load_douyin_cookies(cookie_path)
    except Exception:
        cookies = {}
    return {
        'exists': os.path.isfile(cookie_path),
        'count': len(cookies),
        'has_ttwid': bool(cookies.get('ttwid')),
        'has_session': bool(cookies.get('sessionid') or cookies.get('sessionid_ss')),
        'has_mstoken': bool(cookies.get('msToken')),
    }


def save_douyin_cookie_file(cookie_path: str, raw_text: str, *, clear: bool = False) -> dict:
    """原子更新或清空 `.login_info/douyin_dm_cookies.txt`，返回脱敏状态。"""
    if clear:
        _atomic_write(cookie_path, _COOKIE_PLACEHOLDER)
    else:
        body = (raw_text or '').strip()
        if not body:
            _atomic_write(cookie_path, _COOKIE_PLACEHOLDER)
        else:
            content = _COOKIE_PLACEHOLDER + '\n' + body + '\n'
            _atomic_write(cookie_path, content)
    return get_cookie_status(cookie_path)


def _clean_delay_path(data: dict) -> str:
    if isinstance(_deep_get(data, 'clean_args_task_default.dm_video'), dict):
        return 'clean_args_task_default.dm_video.delay'
    if isinstance(_deep_get(data, 'clean_args.dm_video'), dict):
        return 'clean_args.dm_video.delay'
    return 'clean_args_task_default.dm_video.delay'


def _normalize_hex6(raw: Any, default: str = '222222') -> str:
    s = str(raw if raw is not None else default).strip().lstrip('#')
    if _HEX6_RE.match(s):
        return s.lower()
    return default


def read_global_settings(global_path: str, cookie_path: str | None = None) -> dict:
    """读取 global.yml 常用核心设置（脱敏，用于 `/settings` 表单展示）。"""
    data = {}
    if os.path.isfile(global_path):
        with open(global_path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}

    dm_types = _deep_get(data, 'download_args.live.dm_filter.dm_type') or ['danmaku']
    if isinstance(dm_types, str):
        dm_types = [dm_types]
    seg_sec = int(_deep_get(data, 'download_args.live.segment', 3600) or 3600)
    clean_sec = int(_deep_get(data, _clean_delay_path(data), 86400) or 86400)
    bark_url = str(_deep_get(data, 'notify.bark_url', '') or '').strip()
    bark_group = str(_deep_get(data, 'notify.bark_group', 'DMR录播') or 'DMR录播').strip()
    bark_file_set = False
    try:
        from DMR.paths import ROOT
        bf = os.path.join(ROOT, '.login_info', 'bark_url.txt')
        if os.path.isfile(bf):
            with open(bf, encoding='utf-8') as f:
                bark_file_set = any(l.strip() for l in f.read().splitlines())
    except Exception:
        pass

    gop = _deep_get(data, 'render_args.dmrender.gop_multiplier', 4)
    vencoder_args = _deep_get(data, 'render_args.dmrender.vencoder_args') or []
    aencoder_args = _deep_get(data, 'render_args.dmrender.aencoder_args') or []
    fb_args = _deep_get(data, 'render_args.dmrender.fallback_vencoder_args') or []

    return {
        # 录制与守护
        'segment_min': max(1, round(seg_sec / 60)),
        'stop_wait_time': int(_deep_get(data, 'download_args.live.stop_wait_time', 120) or 120),
        'discard_bad_stream': bool(_deep_get(data, 'download_args.live.advanced_video_args.discard_bad_stream', True)),
        'segment_on_resolution_change': bool(_deep_get(data, 'download_args.live.advanced_video_args.segment_on_resolution_change', True)),
        # 弹幕完整样式
        'dm_format': str(_deep_get(data, 'download_args.live.dm_format', 'ass') or 'ass'),
        'font': str(_deep_get(data, 'download_args.live.font', 'Source Han Sans SC') or 'Source Han Sans SC'),
        'fontsize': int(_deep_get(data, 'download_args.live.fontsize', 30) or 30),
        'auto_fontsize': bool(_deep_get(data, 'download_args.live.auto_fontsize', True)),
        'margin_h': float(_deep_get(data, 'download_args.live.margin_h', 2) if _deep_get(data, 'download_args.live.margin_h') is not None else 2),
        'margin_w': float(_deep_get(data, 'download_args.live.margin_w', 0.14) if _deep_get(data, 'download_args.live.margin_w') is not None else 0.14),
        'dmrate': float(_deep_get(data, 'download_args.live.dmrate', 0.2) or 0.2),
        'dst': int(_deep_get(data, 'download_args.live.dst', 12) if _deep_get(data, 'download_args.live.dst') is not None else 12),
        'dmduration': int(_deep_get(data, 'download_args.live.dmduration', 12) or 12),
        'opacity': float(_deep_get(data, 'download_args.live.opacity', 0.84) or 0.84),
        'outlinecolor': _normalize_hex6(_deep_get(data, 'download_args.live.outlinecolor', '222222')),
        'outlinesize': float(_deep_get(data, 'download_args.live.outlinesize', 0.44) if _deep_get(data, 'download_args.live.outlinesize') is not None else 0.44),
        'gift_enabled': ('gift' in dm_types) or ('all' in dm_types),
        # 渲染与编码参数
        'vencoder': str(_deep_get(data, 'render_args.dmrender.vencoder', 'hevc_qsv') or 'hevc_qsv'),
        'vencoder_args_text': _format_cli_args(vencoder_args),
        'aencoder': str(_deep_get(data, 'render_args.dmrender.aencoder', 'libopus') or 'libopus'),
        'aencoder_args_text': _format_cli_args(aencoder_args),
        'fallback_vencoder': str(_deep_get(data, 'render_args.dmrender.fallback_vencoder') or ''),
        'fallback_vencoder_args_text': _format_cli_args(fb_args),
        'gop_multiplier': '' if gop is None else str(gop),
        'source_health_check': bool(_deep_get(data, 'render_args.dmrender.source_health_check', True)),
        'hw_retry': int(_deep_get(data, 'render_args.dmrender.hw_retry', 2) or 0),
        'hw_retry_delay': int(_deep_get(data, 'render_args.dmrender.hw_retry_delay', 60) or 60),
        # 跳过上传
        'skip_enabled': bool(_deep_get(data, 'render_args.dmrender.skip_upload_rule.enabled', True)),
        'skip_landscape': bool(_deep_get(data, 'render_args.dmrender.skip_upload_rule.skip_landscape', True)),
        'skip_require_landscape': bool(_deep_get(data, 'render_args.dmrender.skip_upload_rule.skip_require_landscape', True)),
        'skip_bitrate_kbps': int(_deep_get(data, 'render_args.dmrender.skip_upload_rule.skip_bitrate_kbps', 2500) or 0),
        'skip_fps': int(_deep_get(data, 'render_args.dmrender.skip_upload_rule.skip_fps', 40) or 0),
        # 清理与磁盘水位
        'clean_delay_hours': max(1, round(clean_sec / 3600)),
        'disk_guard_enabled': bool(_deep_get(data, 'maintenance.disk_guard.enabled', True)),
        'warn_gb': int(_deep_get(data, 'maintenance.disk_guard.warn_gb', 120) or 120),
        'critical_gb': int(_deep_get(data, 'maintenance.disk_guard.critical_gb', 60) or 60),
        'emergency_gb': int(_deep_get(data, 'maintenance.disk_guard.emergency_gb', 20) or 20),
        'log_keep_days': int(_deep_get(data, 'maintenance.log_keep_days', 14) or 14),
        'doctor_enabled': bool(_deep_get(data, 'maintenance.doctor.enabled', True)),
        'doctor_at': str(_deep_get(data, 'maintenance.doctor.at', '05:00') or '05:00'),
        # 通知与 Cookie
        'bark_configured': bool(bark_url) or bark_file_set,
        'bark_masked': _mask_bark_url(bark_url) if bark_url else ('（使用 .login_info/bark_url.txt）' if bark_file_set else '未配置'),
        'bark_group': bark_group,
        'cookie_status': get_cookie_status(cookie_path) if cookie_path else {'exists': False, 'count': 0, 'has_ttwid': False, 'has_session': False, 'has_mstoken': False},
    }


def _parse_int_range(form, key: str, label: str, lo: int, hi: int) -> int:
    raw = str(form.get(key, '')).strip()
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        raise ValueError(f'{label} 必须是数字。')
    if not (lo <= v <= hi):
        raise ValueError(f'{label} 必须在 {lo}～{hi} 之间。')
    return v


def _parse_float_range(form, key: str, label: str, lo: float, hi: float) -> float:
    raw = str(form.get(key, '')).strip()
    try:
        v = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f'{label} 必须是数字。')
    if not (lo <= v <= hi):
        raise ValueError(f'{label} 必须在 {lo}～{hi} 之间。')
    r = round(v, 3)
    return int(r) if r.is_integer() and '.' not in raw else r


def save_global_settings(global_path: str, form) -> dict:
    """校验表单、备份原文件并保留注释原子写回 ``global.yml``。

    新增加的渲染编码与弹幕样式字段在旧表单未提交时自动跳过（向后兼容）。
    """
    if not os.path.isfile(global_path):
        raise ValueError(f'找不到全局配置文件：{global_path}')

    with open(global_path, 'r', encoding='utf-8') as f:
        orig_text = f.read()
    orig_data = yaml.safe_load(orig_text) or {}

    segment_min = _parse_int_range(form, 'segment_min', '分段时长(分钟)', 5, 240)
    stop_wait_time = _parse_int_range(form, 'stop_wait_time', '下播合并等待(分钟)', 0, 360)
    fontsize = _parse_int_range(form, 'fontsize', '弹幕字号', 12, 72)
    dmrate = _parse_float_range(form, 'dmrate', '弹幕占屏比例', 0.05, 0.8)
    opacity = _parse_float_range(form, 'opacity', '弹幕不透明度', 0.1, 1.0)
    dmduration = _parse_int_range(form, 'dmduration', '弹幕停留秒数', 3, 40)
    hw_retry = _parse_int_range(form, 'hw_retry', 'QSV 硬编重试次数', 0, 5)
    skip_bitrate_kbps = _parse_int_range(form, 'skip_bitrate_kbps', '跳过上传码率阈值(kbps)', 0, 50000)
    skip_fps = _parse_int_range(form, 'skip_fps', '跳过上传帧率阈值(fps)', 0, 240)
    clean_delay_hours = _parse_int_range(form, 'clean_delay_hours', '源视频延迟清理(小时)', 1, 720)
    warn_gb = _parse_int_range(form, 'warn_gb', '磁盘告警水位(GB)', 20, 2000)
    critical_gb = _parse_int_range(form, 'critical_gb', '磁盘清理水位(GB)', 10, 1500)
    emergency_gb = _parse_int_range(form, 'emergency_gb', '磁盘紧急停录水位(GB)', 5, 1000)
    if not (emergency_gb < critical_gb < warn_gb):
        raise ValueError('磁盘水位必须满足：紧急停录 < 清理水位 < 告警水位。')
    log_keep_days = _parse_int_range(form, 'log_keep_days', '日志保留天数', 1, 365)

    doctor_at = str(form.get('doctor_at') or '05:00').strip()
    if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', doctor_at):
        raise ValueError('定时体检时间格式必须是 HH:MM（例如 05:00）。')

    gift_enabled = form.get('gift_enabled') == 'on'
    old_types = _deep_get(orig_data, 'download_args.live.dm_filter.dm_type') or ['danmaku']
    if isinstance(old_types, str):
        old_types = [old_types]
    if 'all' in old_types and gift_enabled:
        new_types = ['all']
    else:
        kept = [t for t in old_types if t not in ('gift', 'all')]
        if 'danmaku' not in kept:
            kept.insert(0, 'danmaku')
        if gift_enabled:
            kept.append('gift')
        new_types = kept

    updates: dict[str, Any] = {
        'download_args.live.segment': segment_min * 60,
        'download_args.live.stop_wait_time': stop_wait_time,
        'download_args.live.advanced_video_args.discard_bad_stream': form.get('discard_bad_stream') == 'on',
        'download_args.live.advanced_video_args.segment_on_resolution_change': form.get('segment_on_resolution_change') == 'on',
        'download_args.live.fontsize': fontsize,
        'download_args.live.dmrate': dmrate,
        'download_args.live.opacity': opacity,
        'download_args.live.dmduration': dmduration,
        'download_args.live.dm_filter.dm_type': new_types,
        'render_args.dmrender.source_health_check': form.get('source_health_check') == 'on',
        'render_args.dmrender.hw_retry': hw_retry,
        'render_args.dmrender.skip_upload_rule.enabled': form.get('skip_enabled') == 'on',
        'render_args.dmrender.skip_upload_rule.skip_landscape': form.get('skip_landscape') == 'on',
        'render_args.dmrender.skip_upload_rule.skip_require_landscape': form.get('skip_require_landscape') == 'on',
        'render_args.dmrender.skip_upload_rule.skip_bitrate_kbps': skip_bitrate_kbps,
        'render_args.dmrender.skip_upload_rule.skip_fps': skip_fps,
        _clean_delay_path(orig_data): clean_delay_hours * 3600,
        'maintenance.disk_guard.enabled': form.get('disk_guard_enabled') == 'on',
        'maintenance.disk_guard.warn_gb': warn_gb,
        'maintenance.disk_guard.critical_gb': critical_gb,
        'maintenance.disk_guard.emergency_gb': emergency_gb,
        'maintenance.log_keep_days': log_keep_days,
        'maintenance.doctor.enabled': form.get('doctor_enabled') == 'on',
        'maintenance.doctor.at': doctor_at,
    }

    # ── 扩展弹幕样式参数（仅当表单中携带时更新，兼容旧表单） ──
    if 'font' in form:
        font = str(form.get('font') or '').strip()
        if not font:
            raise ValueError('弹幕字体名称不能为空。')
        updates['download_args.live.font'] = font
    if 'margin_h' in form:
        updates['download_args.live.margin_h'] = _parse_float_range(form, 'margin_h', '弹幕行距 (margin_h)', 0, 500)
    if 'margin_w' in form:
        updates['download_args.live.margin_w'] = _parse_float_range(form, 'margin_w', '弹幕左右间距 (margin_w)', -1, 500)
    if 'dst' in form:
        updates['download_args.live.dst'] = _parse_int_range(form, 'dst', '距顶部距离 (dst)', 0, 1080)
    if 'outlinesize' in form:
        updates['download_args.live.outlinesize'] = _parse_float_range(form, 'outlinesize', '弹幕描边宽度', 0, 10)
    if 'outlinecolor' in form:
        oc = str(form.get('outlinecolor') or '').strip().lstrip('#')
        if not _HEX6_RE.match(oc):
            raise ValueError('弹幕描边颜色必须是 6 位十六进制（例如 222222）。')
        updates['download_args.live.outlinecolor'] = oc.lower()
    # checkbox 只有在新版完整表单提交（带 _dm_full_form 标记）时才覆盖，避免旧提交误关
    if form.get('_dm_full_form') == '1':
        updates['download_args.live.auto_fontsize'] = form.get('auto_fontsize') == 'on'

    # ── 扩展渲染编码参数 ──
    if 'vencoder' in form:
        ve = str(form.get('vencoder') or '').strip()
        if not ve:
            raise ValueError('视频编码器不能为空。')
        updates['render_args.dmrender.vencoder'] = ve
    if 'vencoder_args' in form:
        updates['render_args.dmrender.vencoder_args'] = _parse_cli_args(form.get('vencoder_args') or '', '视频编码参数')
    if 'aencoder' in form:
        ae = str(form.get('aencoder') or '').strip()
        if not ae:
            raise ValueError('音频编码器不能为空。')
        updates['render_args.dmrender.aencoder'] = ae
    if 'aencoder_args' in form:
        updates['render_args.dmrender.aencoder_args'] = _parse_cli_args(form.get('aencoder_args') or '', '音频编码参数')
    if 'fallback_vencoder' in form:
        fb = str(form.get('fallback_vencoder') or '').strip()
        updates['render_args.dmrender.fallback_vencoder'] = fb or None
    if 'fallback_vencoder_args' in form:
        updates['render_args.dmrender.fallback_vencoder_args'] = _parse_cli_args(
            form.get('fallback_vencoder_args') or '', '降级软编参数'
        )
    if 'gop_multiplier' in form:
        gm = str(form.get('gop_multiplier') or '').strip()
        if not gm:
            updates['render_args.dmrender.gop_multiplier'] = None
        else:
            updates['render_args.dmrender.gop_multiplier'] = _parse_int_range(form, 'gop_multiplier', '关键帧间隔 (秒)', 1, 30)
    if 'hw_retry_delay' in form:
        updates['render_args.dmrender.hw_retry_delay'] = _parse_int_range(form, 'hw_retry_delay', '硬编重试间隔(秒)', 5, 600)

    bark_group = str(form.get('bark_group') or '').strip()
    if bark_group:
        updates['notify.bark_group'] = bark_group
    new_bark_url = str(form.get('bark_url') or '').strip()
    if new_bark_url:
        if not (new_bark_url.startswith('https://') or new_bark_url.startswith('http://')):
            raise ValueError('Bark URL 必须以 https:// 或 http:// 开头。')
        updates['notify.bark_url'] = new_bark_url

    new_text = patch_yaml_lines(orig_text, updates)

    try:
        os.makedirs(TEMP, exist_ok=True)
        bak_path = os.path.join(TEMP, f'global.yml.bak-{time.strftime("%Y%m%d-%H%M%S")}')
        with open(bak_path, 'w', encoding='utf-8', newline='\n') as bf:
            bf.write(orig_text)
    except OSError as e:
        logger.warning(f'备份 global.yml 失败（继续写入）: {e}')

    _atomic_write(global_path, new_text)
    return {'ok': True, 'updated': len(updates)}


def _tri_state(val: Any) -> str:
    if val is True:
        return 'on'
    if val is False:
        return 'off'
    return 'inherit'


def extract_task_form(yaml_text: str) -> dict:
    """从单主播 YAML 提取可视化表单字段。"""
    try:
        data = yaml.safe_load(yaml_text or '') or {}
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    cea = data.get('common_event_args') or {}
    da = data.get('download_args') or {}
    seg = da.get('segment')
    swt = da.get('stop_wait_time')
    return {
        'url': str(da.get('url') or ''),
        'output_dir': str(da.get('output_dir') or ''),
        'auto_render': _tri_state(cea.get('auto_render')),
        'auto_upload': _tri_state(cea.get('auto_upload')),
        'auto_clean': _tri_state(cea.get('auto_clean')),
        'danmaku': _tri_state(da.get('danmaku')),
        'segment': '' if seg is None else str(seg),
        'stop_wait_time': '' if swt is None else str(swt),
    }


def apply_task_form(yaml_text: str, form) -> str:
    """把单主播可视化表单写回 YAML（保留原文件头注释及其余自定义段）。"""
    try:
        data = yaml.safe_load(yaml_text or '') or {}
        if not isinstance(data, dict):
            data = {}
    except Exception as e:
        raise ValueError(f'原配置 YAML 解析失败，请先切到源码模式修复：{e}')

    url = str(form.get('url') or '').strip()
    output_dir = str(form.get('output_dir') or '').strip()
    if not url:
        raise ValueError('直播间地址不能为空。')

    header_lines = []
    for line in (yaml_text or '').replace('\r\n', '\n').splitlines():
        if line.strip().startswith('#'):
            header_lines.append(line)
        elif header_lines and not line.strip():
            break
        else:
            break

    cea = dict(data.get('common_event_args') or {})
    for key in ('auto_render', 'auto_upload', 'auto_clean'):
        st = str(form.get(key) or 'inherit')
        if st == 'on':
            cea[key] = True
        elif st == 'off':
            cea[key] = False
        else:
            cea.pop(key, None)
    if cea:
        data['common_event_args'] = cea
    else:
        data.pop('common_event_args', None)

    da = dict(data.get('download_args') or {})
    da['url'] = url
    if output_dir:
        da['output_dir'] = output_dir

    dm_st = str(form.get('danmaku') or 'inherit')
    if dm_st == 'on':
        da['danmaku'] = True
    elif dm_st == 'off':
        da['danmaku'] = False
    else:
        da.pop('danmaku', None)

    seg_raw = str(form.get('segment') or '').strip()
    if seg_raw:
        try:
            seg_v = int(float(seg_raw))
        except ValueError:
            raise ValueError('覆盖分段时长（秒）必须是整数。')
        if not (60 <= seg_v <= 14400):
            raise ValueError('覆盖分段时长（秒）建议在 60～14400 之间。')
        da['segment'] = seg_v
    else:
        da.pop('segment', None)

    swt_raw = str(form.get('stop_wait_time') or '').strip()
    if swt_raw:
        try:
            swt_v = int(float(swt_raw))
        except ValueError:
            raise ValueError('覆盖下播等待（分钟）必须是整数。')
        if not (0 <= swt_v <= 360):
            raise ValueError('覆盖下播等待（分钟）必须在 0～360 之间。')
        da['stop_wait_time'] = swt_v
    else:
        da.pop('stop_wait_time', None)

    data['download_args'] = da
    dumped = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    if header_lines:
        return '\n'.join(header_lines) + '\n' + dumped
    return dumped
