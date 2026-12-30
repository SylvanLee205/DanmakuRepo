# -*- coding: utf-8 -*-
"""WebUI 白名单运维工具执行器（把桌面分散脚本安全收进控制台）。

仅允许执行 ``OPS_TOOLS`` 里预定义的脚本与参数，绝不接受用户传入任意命令。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
import uuid

from DMR.paths import ROOT

MAX_OUTPUT_BYTES = 200 * 1024
MAX_JOBS = 20
DEFAULT_TIMEOUT = 180

OPS_TOOLS: dict[str, dict] = {
    'doctor': {
        'label': '一键体检',
        'script': os.path.join('tools', 'doctor.py'),
        'args': [],
        'use_proxy': False,
    },
    'post_boot': {
        'label': '重启后检查',
        'script': os.path.join('tools', 'post_boot_check.py'),
        'args': [],
        'use_proxy': False,
    },
    'check_cookie': {
        'label': 'Cookie 自检',
        'script': os.path.join('tools', 'check_douyin_cookie.py'),
        'args': [],
        'use_proxy': False,
    },
    'push_preview': {
        'label': '推送预览',
        'script': os.path.join('tools', 'push_all.py'),
        'args': [],
        'use_proxy': True,
    },
    'push_apply': {
        'label': '推送双仓',
        'script': os.path.join('tools', 'push_all.py'),
        'args': ['--apply'],
        'use_proxy': True,
    },
}


def _port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class OpsRunner:
    """线程安全白名单后台命令执行器。"""

    def __init__(self, root: str = ROOT, timeout: int = DEFAULT_TIMEOUT) -> None:
        self.root = root
        self.timeout = int(timeout)
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}

    def start(self, tool_key: str) -> dict:
        spec = OPS_TOOLS.get(tool_key)
        if spec is None:
            return {'ok': False, 'message': f'不支持的运维操作：{tool_key}'}
        script_path = os.path.join(self.root, spec['script'])
        if not os.path.isfile(script_path):
            return {'ok': False, 'message': f'找不到脚本：{spec["script"]}'}

        with self._lock:
            for existing in self._jobs.values():
                if existing['tool'] == tool_key and existing['status'] == 'running':
                    return {
                        'ok': True,
                        'job_id': existing['id'],
                        'tool': tool_key,
                        'label': spec['label'],
                        'reused': True,
                    }
            if len(self._jobs) >= MAX_JOBS:
                oldest = sorted(self._jobs.values(), key=lambda j: j['started_at'])[0]
                if oldest['status'] != 'running':
                    self._jobs.pop(oldest['id'], None)

            job_id = uuid.uuid4().hex[:12]
            job = {
                'id': job_id,
                'tool': tool_key,
                'label': spec['label'],
                'status': 'running',
                'exit_code': None,
                'output': '',
                'truncated': False,
                'started_at': time.time(),
                'ended_at': None,
            }
            self._jobs[job_id] = job

        th = threading.Thread(
            target=self._run_worker,
            args=(job_id, script_path, list(spec['args']), bool(spec['use_proxy'])),
            name=f'ops-{tool_key}-{job_id}',
            daemon=True,
        )
        th.start()
        return {'ok': True, 'job_id': job_id, 'tool': tool_key, 'label': spec['label']}

    def _run_worker(self, job_id: str, script_path: str, args: list[str], use_proxy: bool) -> None:
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['PYTHONUTF8'] = '1'
        if use_proxy and _port_open('127.0.0.1', 7890):
            env['HTTP_PROXY'] = 'http://127.0.0.1:7890'
            env['HTTPS_PROXY'] = 'http://127.0.0.1:7890'

        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
        cmd = [sys.executable, script_path] + args
        buf = bytearray()
        truncated = False
        exit_code = None

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=self.root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=flags,
            )
            deadline = time.monotonic() + self.timeout

            def _reader():
                nonlocal truncated
                if proc.stdout is None:
                    return
                for chunk in iter(lambda: proc.stdout.readline(), b''):
                    if len(buf) < MAX_OUTPUT_BYTES:
                        remain = MAX_OUTPUT_BYTES - len(buf)
                        buf.extend(chunk[:remain])
                        if len(chunk) > remain:
                            truncated = True
                    else:
                        truncated = True
                    with self._lock:
                        j = self._jobs.get(job_id)
                        if j is not None:
                            j['output'] = buf.decode('utf-8', errors='replace')
                            j['truncated'] = truncated

            rt = threading.Thread(target=_reader, daemon=True)
            rt.start()
            while proc.poll() is None:
                if time.monotonic() >= deadline:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    buf.extend(f'\n[超时] 超过 {self.timeout}s，已终止执行。\n'.encode('utf-8'))
                    exit_code = -1
                    break
                time.sleep(0.2)
            rt.join(timeout=3.0)
            if exit_code is None:
                exit_code = proc.returncode
        except Exception as e:                                   # noqa: BLE001
            buf.extend(f'\n[执行异常] {type(e).__name__}: {e}\n'.encode('utf-8'))
            exit_code = -1

        with self._lock:
            j = self._jobs.get(job_id)
            if j is not None:
                j['output'] = buf.decode('utf-8', errors='replace')
                j['truncated'] = truncated
                j['exit_code'] = exit_code
                j['status'] = 'done' if exit_code == 0 else 'error'
                j['ended_at'] = time.time()

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            j = self._jobs.get(job_id)
            return dict(j) if j is not None else None


_DEFAULT_RUNNER = OpsRunner()


def get_ops_runner() -> OpsRunner:
    return _DEFAULT_RUNNER
