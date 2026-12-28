"""WebUI 可观测性指标采集（磁盘 / 24h 产出 / SQLite WAL / 进程线程）。

全部为只读、带 5s 缓存、失败降级（绝不影响录制或让 API 500）。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time

from DMR.paths import data_root, p

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, dict]] = {}


def _disk_info() -> dict:
    try:
        root = data_root()
        if not os.path.exists(root):
            root = p()
        usage = shutil.disk_usage(root)
        free_gb = round(usage.free / (1024 ** 3), 1)
        total_gb = round(usage.total / (1024 ** 3), 1)
        used_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0
        if free_gb < 20:
            level = 'emergency'
        elif free_gb < 60:
            level = 'critical'
        elif free_gb < 120:
            level = 'warn'
        else:
            level = 'ok'
        return {
            'path': root,
            'free_gb': free_gb,
            'total_gb': total_gb,
            'used_pct': used_pct,
            'level': level,
        }
    except OSError:
        return {'path': '', 'free_gb': None, 'total_gb': None, 'used_pct': None, 'level': 'unknown'}


def _db_and_pipeline_info(db_path: str | None = None, pending_path: str | None = None) -> tuple[dict, dict]:
    db_file = db_path or p('logs', 'dmr_state.db')
    wal_file = f'{db_file}-wal'
    pend_file = pending_path or p('logs', 'pending_clean.json')

    db_info = {'size_mb': None, 'wal_mb': None, 'pending_clean': 0}
    try:
        if os.path.exists(db_file):
            db_info['size_mb'] = round(os.path.getsize(db_file) / 1048576.0, 2)
        if os.path.exists(wal_file):
            db_info['wal_mb'] = round(os.path.getsize(wal_file) / 1048576.0, 2)
        else:
            db_info['wal_mb'] = 0.0
    except OSError:
        pass

    try:
        if os.path.exists(pend_file):
            with open(pend_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, list):
                db_info['pending_clean'] = len(data)
    except Exception:
        pass

    pipe = {'sessions': 0, 'uploaded': 0, 'cleaned': 0, 'failed': 0}
    if os.path.exists(db_file):
        cutoff = int(time.time()) - 86400
        conn = None
        try:
            conn = sqlite3.connect(f'file:{db_file}?mode=ro', uri=True, timeout=1.0)
            cur = conn.cursor()
            row = cur.execute(
                'SELECT COUNT(*) FROM sessions WHERE started_at >= ?', (cutoff,)
            ).fetchone()
            pipe['sessions'] = int(row[0] or 0) if row else 0
            for kind, state, cnt in cur.execute(
                'SELECT kind, state, COUNT(*) FROM artifacts WHERE updated_at >= ? GROUP BY kind, state',
                (cutoff,),
            ).fetchall():
                if kind == 'dm_video' and state == 'uploaded':
                    pipe['uploaded'] += int(cnt)
                elif kind == 'src_video' and state == 'cleaned':
                    pipe['cleaned'] += int(cnt)
                elif state == 'failed':
                    pipe['failed'] += int(cnt)
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return db_info, pipe


def _process_info() -> dict:
    rss_mb = None
    try:
        import psutil
        rss_mb = round(psutil.Process(os.getpid()).memory_info().rss / 1048576.0, 1)
    except Exception:
        rss_mb = None
    return {
        'rss_mb': rss_mb,
        'threads': threading.active_count(),
    }


def collect_system_metrics(engine=None, *, ttl: float = 5.0,
                           db_path: str | None = None,
                           pending_path: str | None = None) -> dict:
    """采集系统与流水线指标（默认缓存 5 秒）。"""
    cache_key = f'{db_path or ""}|{pending_path or ""}'
    now = time.monotonic()
    if ttl > 0:
        with _CACHE_LOCK:
            hit = _CACHE.get(cache_key)
            if hit is not None and (now - hit[0]) < ttl:
                return hit[1]

    db_info, pipe_24h = _db_and_pipeline_info(db_path=db_path, pending_path=pending_path)
    data = {
        'ok': True,
        'ts': time.time(),
        'disk': _disk_info(),
        'pipeline_24h': pipe_24h,
        'db': db_info,
        'process': _process_info(),
    }
    if ttl > 0:
        with _CACHE_LOCK:
            if len(_CACHE) > 16:
                _CACHE.clear()
            _CACHE[cache_key] = (now, data)
    return data
