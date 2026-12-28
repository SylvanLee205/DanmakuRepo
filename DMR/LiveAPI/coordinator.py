"""跨任务共享的平台请求协调器（连接池 / 令牌桶限速 / 房间快照缓存 / ttwid 刷新闸门）。

为什么需要（2026-12-28 架构升级）：
  原先 51 个直播间各自持有一个独立的 ``requests.Session``、各自打 ``/web/enter/``、
  遇到风控/空响应各自刷新 ``ttwid``。开播瞬间甚至连打 5 次同房间接口
  （``Onair`` → ``GetStreamURL`` → ``GetRoomInfo`` → ``GetStreamerInfo`` → ``get_ws_info``）。

  协调器把这些横切能力收拢成每个平台一个单例：
    * 共享 ``requests.Session``（HTTPAdapter 连接池 16/32，复用 TCP/TLS）
    * 线程安全 ``TokenBucket``（默认抖音 2.5 req/s、burst 5）
    * 共享 ``RoomSnapshot`` 缓存（默认 8~15s 短 TTL，让 REST 与弹幕 WS 共享同一次查询）
    * 全局节流 ``maybe_refresh_ttwid()``（60s 内最多刷新一次）
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)


class TokenBucket:
    """线程安全令牌桶限速器。"""

    def __init__(self, rate: float = 2.5, capacity: float = 5.0) -> None:
        self.rate = max(0.1, float(rate))
        self.capacity = max(1.0, float(capacity))
        self._tokens = self.capacity
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, tokens: float = 1.0, timeout: float = 5.0) -> bool:
        need = max(0.0, float(tokens))
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self._last)
                self._last = now
                self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
                if self._tokens >= need:
                    self._tokens -= need
                    return True
                wait = (need - self._tokens) / self.rate
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(wait, remaining, 0.5))


class PlatformCoordinator:
    """单个平台的请求协调器。"""

    def __init__(self, platform: str, rate: float = 2.5, capacity: float = 5.0,
                 pool_connections: int = 16, pool_maxsize: int = 32) -> None:
        self.platform = platform
        self.bucket = TokenBucket(rate=rate, capacity=capacity)
        self.session = requests.Session()
        adapter = HTTPAdapter(pool_connections=pool_connections,
                              pool_maxsize=pool_maxsize)
        self.session.mount('https://', adapter)
        self.session.mount('http://', adapter)

        self._snap_lock = threading.Lock()
        self._snapshots: dict[str, tuple[float, Any]] = {}
        self._ttwid_refresh_lock = threading.Lock()
        self._last_ttwid_refresh = 0.0
        self._ttwid_refresh_times: list[float] = []

    def acquire(self, timeout: float = 5.0) -> bool:
        return self.bucket.acquire(1.0, timeout=timeout)

    def get_snapshot(self, rid: str, ttl: float = 8.0) -> Optional[Any]:
        key = str(rid or '')
        if not key:
            return None
        now = time.monotonic()
        with self._snap_lock:
            hit = self._snapshots.get(key)
            if hit is not None and (now - hit[0]) < ttl:
                return hit[1]
        return None

    def set_snapshot(self, rid: str, data: Any) -> None:
        key = str(rid or '')
        if not key:
            return
        now = time.monotonic()
        with self._snap_lock:
            if len(self._snapshots) > 512:
                self._snapshots.clear()
            self._snapshots[key] = (now, data)

    def clear_snapshots(self) -> None:
        with self._snap_lock:
            self._snapshots.clear()

    def maybe_refresh_ttwid(self, min_interval: float = 60.0,
                            warn_window: float = 600.0,
                            warn_threshold: int = 3) -> bool:
        """空响应/风控时触发全局节流的 ttwid 刷新（min_interval 秒内最多 1 次）。

        单次成功刷新记 DEBUG，避免终端被正常的偶发自愈刷屏；
        只有 ``warn_window`` 秒内累计达到 ``warn_threshold`` 次才升级为 WARNING。
        """
        if self.platform != 'douyin':
            return False
        now = time.monotonic()
        with self._ttwid_refresh_lock:
            if now - self._last_ttwid_refresh < min_interval:
                return False
            self._last_ttwid_refresh = now
            self._ttwid_refresh_times = [
                ts for ts in self._ttwid_refresh_times
                if now - ts <= warn_window
            ]
            self._ttwid_refresh_times.append(now)
            recent_count = len(self._ttwid_refresh_times)
        try:
            from DMR.LiveAPI.douyin import douyin_utils
            douyin_utils.get_ttwid(force_refresh=True)
            window_min = max(1, int(warn_window // 60))
            if recent_count >= warn_threshold:
                logger.warning(
                    '抖音接口近 %d 分钟内连续 %d 次返回空数据，已全局刷新 ttwid（请关注风控状态）。',
                    window_min, recent_count,
                )
            else:
                logger.debug(
                    '抖音接口返回空数据，已全局刷新 ttwid（近 %d 分钟第 %d 次）。',
                    window_min, recent_count,
                )
            return True
        except Exception as e:                                   # noqa: BLE001
            logger.warning(f'全局刷新抖音 ttwid 失败: {e}')
            return False


_REGISTRY_LOCK = threading.Lock()
_REGISTRY: dict[str, PlatformCoordinator] = {}

_PLATFORM_DEFAULTS = {
    'douyin': (2.5, 5.0),
    'bilibili': (4.0, 8.0),
    'douyu': (3.0, 6.0),
    'huya': (3.0, 6.0),
}


def get_coordinator(platform: str = 'douyin') -> PlatformCoordinator:
    key = str(platform or 'default').lower()
    with _REGISTRY_LOCK:
        coord = _REGISTRY.get(key)
        if coord is None:
            rate, cap = _PLATFORM_DEFAULTS.get(key, (3.0, 6.0))
            coord = PlatformCoordinator(key, rate=rate, capacity=cap)
            _REGISTRY[key] = coord
        return coord
