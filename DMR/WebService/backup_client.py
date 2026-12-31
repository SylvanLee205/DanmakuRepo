"""BaiduBackupd（本机 rclone 冷备守护引擎）只读状态与白名单动作客户端。

仅供 DMR WebUI「网盘备份」页（/backup-panel）同源代理调用：
  * 只访问本机/配置的 BaiduBackupd HTTP API（默认 ``http://127.0.0.1:19810``）；
  * 严禁代理 ``/api/config``（防止 Bark / Webhook URL 等敏感字段流出 DMR 接口）；
  * 动作严格白名单：``rescan`` / ``verify`` / ``test-notify``；
  * 任何网络或解析异常显式记录 WARNING 并返回降级字典，绝不吞异常也不拖垮 DMR。
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any, Optional
import re
from urllib.parse import urlencode, urlparse


DEFAULT_BACKUPD_URL = 'http://127.0.0.1:19810'
ALLOWED_ACTIONS = ('rescan', 'verify', 'test-notify')
FILE_STATUSES = ('all', 'confirmed', 'pending', 'unverified')
EVENT_LEVELS = ('all', 'warn', 'error')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def resolve_backupd_url(explicit_url: Optional[str] = None) -> str:
    """解析 BaiduBackupd 基地址，确保是 http(s) URL 且无尾斜杠。"""
    raw = (explicit_url or os.environ.get('DMR_BACKUPD_URL') or DEFAULT_BACKUPD_URL).strip()
    if not raw:
        raw = DEFAULT_BACKUPD_URL
    parsed = urlparse(raw)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise ValueError(f'Invalid backupd URL: {raw!r}')
    return raw.rstrip('/')


class BackupdClient:
    """BaiduBackupd 轻量 HTTP 客户端（纯标准库，可测试注入）。"""

    def __init__(
        self,
        explicit_url: Optional[str] = None,
        timeout: float = 4.0,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.base_url = resolve_backupd_url(explicit_url)
        self.timeout = max(0.5, float(timeout))
        self.logger = logger or logging.getLogger(__name__)

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        url = self.base_url + path
        data = None
        headers = {'Accept': 'application/json'}
        if payload is not None:
            data = json.dumps(payload).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode('utf-8', errors='replace')
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                return {'available': False, 'error': 'BaiduBackupd 返回了非对象 JSON'}
            out = dict(parsed)
            out['available'] = True
            return out
        except urllib.error.HTTPError as e:
            self.logger.warning('BaiduBackupd HTTP %s on %s %s', e.code, method, path)
            # 引擎在业务失败时（如通知发送失败 400、扫描失败 500）也会回 JSON 说明，
            # 引擎本身是在线的：把说明透传给前端，而不是笼统地报「HTTP 400」。
            body: Any = None
            try:
                raw_err = e.read().decode('utf-8', errors='replace')
                body = json.loads(raw_err) if raw_err.strip() else None
            except (ValueError, OSError):
                body = None
            if isinstance(body, dict):
                out = dict(body)
                out['available'] = True
                out['ok'] = False
                out['http_status'] = e.code
                out.setdefault('error', f'HTTP {e.code}')
                return out
            return {'available': False, 'error': f'HTTP {e.code}'}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            self.logger.warning('BaiduBackupd unreachable on %s %s: %s', method, path, e)
            return {'available': False, 'error': f'连接失败：{e}'}
        except (ValueError, json.JSONDecodeError) as e:
            self.logger.warning('BaiduBackupd invalid JSON on %s %s: %s', method, path, e)
            return {'available': False, 'error': f'响应解析失败：{e}'}

    def get_status(self) -> dict[str, Any]:
        return self._request_json('GET', '/api/status')

    def get_runs(self, limit: int = 20) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 100))
        res = self._request_json('GET', '/api/runs')
        if not res.get('available'):
            return res
        runs = res.get('runs')
        if isinstance(runs, list):
            res['runs'] = runs[:safe_limit]
        return res

    def get_log_tail(self, lines: int = 60) -> dict[str, Any]:
        safe_lines = max(10, min(int(lines), 200))
        return self._request_json('GET', f'/api/log-tail?lines={safe_lines}')

    def get_files(self, q: str = '', status: str = 'all', limit: int = 120) -> dict[str, Any]:
        """只读查询冷备文件索引（路径/大小/云端确认状态）。"""
        safe_status = status if status in FILE_STATUSES else 'all'
        safe_limit = max(1, min(int(limit), 500))
        safe_q = (q or '').strip()[:200]
        query = urlencode({'q': safe_q, 'status': safe_status, 'limit': safe_limit})
        return self._request_json('GET', f'/api/files?{query}')

    def get_events(self, level: str = 'all', date: str = '', limit: int = 200) -> dict[str, Any]:
        """只读查询引擎结构化事件；date 仅接受 YYYY-MM-DD。"""
        safe_level = level if level in EVENT_LEVELS else 'all'
        safe_date = date if (date and _DATE_RE.match(date)) else ''
        safe_limit = max(1, min(int(limit), 500))
        query = urlencode({'level': safe_level, 'date': safe_date, 'limit': safe_limit})
        return self._request_json('GET', f'/api/events?{query}')

    def public_port(self) -> int:
        """BaiduBackupd 监听端口（用于把浏览器跳转到完整面板）。"""
        port = urlparse(self.base_url).port
        return int(port) if port else 19810

    def trigger_action(self, action: str) -> dict[str, Any]:
        if action not in ALLOWED_ACTIONS:
            raise ValueError(f'Unsupported backupd action: {action!r}')
        return self._request_json('POST', f'/api/action/{action}', payload={})
