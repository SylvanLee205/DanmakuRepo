# -*- coding: utf-8 -*-
"""可视化全局设置与单主播表单读写（保留 YAML 注释、原子写、自动备份）。

原则：
  - 不使用 ``yaml.safe_dump`` 整份覆写 ``global.yml``，避免抹掉所有中文说明注释；
  - 用缩进路径栈做行级替换（``patch_yaml_lines``），修改前后均经过 ``yaml.safe_load`` 校验；
  - 写 ``global.yml`` 前自动备份到 ``.temp/global.yml.bak-<timestamp>``，再原子替换；
  - 敏感信息（Bark URL / 抖音弹幕 Cookie）绝不在界面或日志里明文回显。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any

import yaml

from DMR.paths import TEMP

logger = logging.getLogger(__name__)

_KEY_RE = re.compile(r'^([ \t]*)([A-Za-z0-9_.-]+):(.*)$')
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


def _format_yaml_value(val: Any) -> str:
    if val is None:
        return '~'
    if isinstance(val, bool):
        return 'true' if val else 'false'
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return f'{val:g}'
    if isinstance(val, list):
        items = []
        for item in val:
            s = str(item).replace("'", "''")
            items.append(f"'{s}'")
        return '[' + ', '.join(items) + ']'
    s = str(val)
    if s == '':
        return "''"
    if re.fullmatch(r'[A-Za-z0-9_.:/-]+', s) and s.lower() not in ('true', 'false', 'null', 'none', 'yes', 'no', 'on', 'off'):
        return s
    return "'" + s.replace("'", "''") + "'"


def patch_yaml_lines(text: str, updates: dict[str, Any]) -> str:
    """按点分隔路径就地更新 YAML 标量/行内列表，保留注释与排版。

    更新完成后用 ``yaml.safe_load`` 校验，确保产物一定是合法 YAML。
    """
    normalized = text.replace('\r\n', '\n')
    lines = normalized.split('\n')
    pending = dict(updates)
    updated_keys: set[str] = set()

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
            new_val = _format_yaml_value(pending.pop(path))
            updated_keys.add(path)
            suffix = f'  {comment_part}' if comment_part else ''
            out.append(f'{indent_str}{key}: {new_val}{suffix}')

            # 若原本是块级列表（值为空且下一行缩进更深且以 `- ` 开头），跳过旧列表行
            if val_part.strip() == '' and isinstance(updates[path], list):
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
        i += 1

    # 对缺失的键做安全补插（支持最多 2 层，如 notify.bark_url / notify.bark_group）
    if pending:
        missing_by_parent: dict[str, list[tuple[str, Any]]] = {}
        for path, val in pending.items():
            if '.' in path:
                parent, leaf = path.rsplit('.', 1)
                missing_by_parent.setdefault(parent, []).append((leaf, val))
            else:
                missing_by_parent.setdefault('', []).append((path, val))

        for parent, kv_list in missing_by_parent.items():
            if not parent:
                if out and out[-1].strip():
                    out.append('')
                for leaf, val in kv_list:
                    out.append(f'{leaf}: {_format_yaml_value(val)}')
                continue
            # 找父级所在行并插在其后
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
                    insert_lines = [f'{child_indent}{leaf}: {_format_yaml_value(val)}' for leaf, val in kv_list]
                    out[idx + 1:idx + 1] = insert_lines
                    inserted = True
                    break
            if not inserted and '.' not in parent:
                if out and out[-1].strip():
                    out.append('')
                out.append(f'{parent}:')
                for leaf, val in kv_list:
                    out.append(f'  {leaf}: {_format_yaml_value(val)}')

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
    # 检查 .login_info/bark_url.txt 是否也有配置
    bark_file_set = False
    try:
        from DMR.paths import ROOT
        bf = os.path.join(ROOT, '.login_info', 'bark_url.txt')
        if os.path.isfile(bf):
            with open(bf, encoding='utf-8') as f:
                bark_file_set = any(l.strip() for l in f.read().splitlines())
    except Exception:
        pass

    return {
        'segment_min': max(1, round(seg_sec / 60)),
        'stop_wait_time': int(_deep_get(data, 'download_args.live.stop_wait_time', 120) or 120),
        'discard_bad_stream': bool(_deep_get(data, 'download_args.live.advanced_video_args.discard_bad_stream', True)),
        'segment_on_resolution_change': bool(_deep_get(data, 'download_args.live.advanced_video_args.segment_on_resolution_change', True)),
        'fontsize': int(_deep_get(data, 'download_args.live.fontsize', 30) or 30),
        'dmrate': float(_deep_get(data, 'download_args.live.dmrate', 0.2) or 0.2),
        'opacity': float(_deep_get(data, 'download_args.live.opacity', 0.84) or 0.84),
        'dmduration': int(_deep_get(data, 'download_args.live.dmduration', 12) or 12),
        'gift_enabled': ('gift' in dm_types) or ('all' in dm_types),
        'source_health_check': bool(_deep_get(data, 'render_args.dmrender.source_health_check', True)),
        'hw_retry': int(_deep_get(data, 'render_args.dmrender.hw_retry', 2) or 0),
        'skip_enabled': bool(_deep_get(data, 'render_args.dmrender.skip_upload_rule.enabled', True)),
        'skip_landscape': bool(_deep_get(data, 'render_args.dmrender.skip_upload_rule.skip_landscape', True)),
        'skip_require_landscape': bool(_deep_get(data, 'render_args.dmrender.skip_upload_rule.skip_require_landscape', True)),
        'skip_bitrate_kbps': int(_deep_get(data, 'render_args.dmrender.skip_upload_rule.skip_bitrate_kbps', 2500) or 0),
        'skip_fps': int(_deep_get(data, 'render_args.dmrender.skip_upload_rule.skip_fps', 40) or 0),
        'clean_delay_hours': max(1, round(clean_sec / 3600)),
        'disk_guard_enabled': bool(_deep_get(data, 'maintenance.disk_guard.enabled', True)),
        'warn_gb': int(_deep_get(data, 'maintenance.disk_guard.warn_gb', 120) or 120),
        'critical_gb': int(_deep_get(data, 'maintenance.disk_guard.critical_gb', 60) or 60),
        'emergency_gb': int(_deep_get(data, 'maintenance.disk_guard.emergency_gb', 20) or 20),
        'log_keep_days': int(_deep_get(data, 'maintenance.log_keep_days', 14) or 14),
        'doctor_enabled': bool(_deep_get(data, 'maintenance.doctor.enabled', True)),
        'doctor_at': str(_deep_get(data, 'maintenance.doctor.at', '05:00') or '05:00'),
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
    return round(v, 2)


def save_global_settings(global_path: str, form) -> dict:
    """校验表单、备份原文件并保留注释原子写回 ``global.yml``。"""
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

    bark_group = str(form.get('bark_group') or '').strip()
    if bark_group:
        updates['notify.bark_group'] = bark_group
    new_bark_url = str(form.get('bark_url') or '').strip()
    if new_bark_url:
        if not (new_bark_url.startswith('https://') or new_bark_url.startswith('http://')):
            raise ValueError('Bark URL 必须以 https:// 或 http:// 开头。')
        updates['notify.bark_url'] = new_bark_url

    new_text = patch_yaml_lines(orig_text, updates)

    # 先自动备份到 .temp/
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

    # 保留顶部注释行
    header_lines = []
    for line in (yaml_text or '').replace('\r\n', '\n').splitlines():
        if line.strip().startswith('#') or (header_lines and not line.strip()):
            if line.strip().startswith('#'):
                header_lines.append(line)
            else:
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
