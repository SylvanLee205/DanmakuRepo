# 抖音的弹幕录制参考了 https://github.com/LyzenX/DouyinLiveRecorder 和 https://github.com/YunzhiYike/live-tool
# 抖音的弹幕录制参考了 https://github.com/biliup/biliup/blob/master/biliup/plugins/Danmaku/douyin.py
# 2024.6.23 抖音的弹幕录制参考了 https://github.com/SecPhases/DanmakuRender/commit/fd6d85afede5845274ad699bbcdf5db98e68977e

from datetime import datetime
import os
import threading
import asyncio
import gzip
import re
import time
import requests
import urllib
import json
import logging
import random
import websocket
from google.protobuf import json_format
from concurrent.futures import ThreadPoolExecutor, as_completed

from DMR.LiveAPI.douyin import douyin_utils
from DMR.utils import split_url, SimpleDanmaku, GiftDanmaku, EntryDanmaku
from .dy_pb2 import PushFrame, Response, ChatMessage, GiftMessage, MemberMessage
from .utils import DouyinDanmakuUtils
import aiohttp

logger = logging.getLogger(__name__)


def _parse_cookie_str(raw: str) -> dict[str, str]:
    """把浏览器 Cookie 字符串解析为 dict（容错空格、可选 Cookie: 前缀与无等号段）。"""
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    if text.lower().startswith('cookie:'):
        text = text[len('cookie:'):].strip()
    cookies: dict[str, str] = {}
    for part in text.split(';'):
        seg = part.strip()
        if not seg or '=' not in seg:
            continue
        k, v = seg.split('=', 1)
        k = k.strip()
        if k:
            cookies[k] = v.strip()
    return cookies


def load_douyin_cookies(source: str | None) -> dict[str, str]:
    """加载抖音弹幕 Cookie，支持文件路径或内联字符串；空/注释/缺失均降级为空 dict。

    支持三种内容格式：
      1) JSON 对象：``{"ttwid": "...", "sessionid": "..."}``
      2) 浏览器扩展导出的 JSON 数组：``[{"name": "...", "value": "..."}, ...]``
      3) 原始 Cookie 字符串：``ttwid=...; sessionid=...``（可带 ``Cookie:`` 前缀）

    安全约定：任何错误日志都绝不打印原始 Cookie 内容。
    """
    if source is None:
        return {}
    if isinstance(source, dict):
        return {str(k).strip(): str(v).strip() for k, v in source.items() if str(k).strip()}
    if not isinstance(source, str):
        logger.warning('抖音弹幕 Cookie 参数类型无效（%s），已降级为匿名模式。', type(source).__name__)
        return {}

    text = source.strip()
    if not text:
        return {}

    looks_like_path = (
        '/' in text or '\\' in text or text.lower().endswith(('.json', '.txt'))
    ) and '=' not in text

    content = text
    if os.path.isfile(text):
        try:
            with open(text, 'r', encoding='utf-8-sig') as f:
                content = f.read()
        except Exception as e:
            logger.warning('读取抖音弹幕 Cookie 文件失败（%s），已降级为匿名模式。', type(e).__name__)
            return {}
    elif looks_like_path:
        logger.debug('未找到抖音弹幕 Cookie 文件 %s，使用匿名模式。', text)
        return {}

    # 逐行剔除空行和 # 注释行，允许占位模板文件静默降级匿名
    lines = [
        line.strip()
        for line in content.splitlines()
        if line.strip() and not line.lstrip().startswith('#')
    ]
    cleaned = '\n'.join(lines).strip()
    if not cleaned:
        return {}

    if cleaned.startswith('{') or cleaned.startswith('['):
        try:
            parsed = json.loads(cleaned)
        except Exception as e:
            logger.warning('解析抖音弹幕 Cookie JSON 失败（%s），已降级为匿名模式。', type(e).__name__)
            return {}
        if isinstance(parsed, dict):
            return {
                str(k).strip(): str(v).strip()
                for k, v in parsed.items()
                if str(k).strip() and v is not None
            }
        if isinstance(parsed, list):
            out: dict[str, str] = {}
            for item in parsed:
                if isinstance(item, dict) and item.get('name'):
                    k = str(item['name']).strip()
                    v = '' if item.get('value') is None else str(item['value']).strip()
                    if k:
                        out[k] = v
            return out
        logger.warning('抖音弹幕 Cookie JSON 格式不支持，已降级为匿名模式。')
        return {}

    return _parse_cookie_str(cleaned)


def _nick(data: dict) -> str:
    """从抖音消息里安全取用户名。

    为什么需要（2026-12-13 事故）：原先三处都写 ``data['user']['nickName']``，
    抖音下发的部分 ``User`` 只带 ``id``（甚至整个 ``user`` 字段缺失），
    ``json_format.MessageToDict`` 只输出**已设置**的字段，于是 KeyError
    直接把整条弹幕线程打死（实测 12 次，房间 626273811313 / 65364179156），
    日志里是 ``弹幕下载线程异常退出，正在重试``，且每次都要等退避重连。

    降级顺序：昵称 → 短号 → 数字 id → 空串。带货/机器人号常有昵称缺失，
    用短号或 id 至少能看出是谁，比空串有用。
    """
    user = data.get('user') or {}
    return (user.get('nickName')
            or user.get('shortId')
            or str(user.get('id') or '')
            or '')


def _gift_field(data: dict, key: str, default=''):
    """安全取 ``gift`` 子对象字段（gift 字段本身也可能缺失或为 None）。

    与 ``_nick`` 同理：``gift`` 里的 ``name`` / ``diamondCount`` 在
    「粉丝团灯牌」「互动礼物」这类无实物礼上并不存在，硬取同样 KeyError。
    """
    gift = data.get('gift') or {}
    value = gift.get(key, default)
    return default if value is None else value


class GiftComboAggregator:
    """聚合抖音连击礼物（``combo=True``），并在 ``repeatEnd`` 缺失时按 TTL 兜底结算。

    抖音 webcast5 推送对可连击礼物经常不发 ``repeatEnd=1``，旧逻辑直接丢弃所有
    ``'combo' in gift and 'repeatEnd' not in data`` 的消息，导致礼物弹幕几乎全军覆没。
    这里按 ``(groupId, userId, giftId)`` 聚合连击数量；若 ``repeatEnd`` 到来则立即输出，
    否则在超过 ``ttl`` 秒无更新后由 ``flush_expired()`` 结算输出。
    """

    def __init__(self, ttl: float = 4.0) -> None:
        self.ttl = float(ttl)
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str, str], tuple[float, GiftDanmaku]] = {}

    def ingest(self, key: tuple[str, str, str], dm: GiftDanmaku,
               now: float, *, combo: bool, repeat_end: bool) -> GiftDanmaku | None:
        if not combo or repeat_end:
            with self._lock:
                self._pending.pop(key, None)
            return dm
        with self._lock:
            existing = self._pending.get(key)
            if existing is not None and dm.gift_count < existing[1].gift_count:
                dm = existing[1]
            self._pending[key] = (now, dm)
        return None

    def flush_expired(self, now: float) -> list[GiftDanmaku]:
        flushed: list[GiftDanmaku] = []
        with self._lock:
            expired_keys = [
                k for k, (last_seen, _) in self._pending.items()
                if now - last_seen >= self.ttl
            ]
            for k in expired_keys:
                flushed.append(self._pending.pop(k)[1])
        return flushed

    def clear(self) -> None:
        with self._lock:
            self._pending.clear()


class Douyin:
    heartbeat = b':\x02hb'
    heartbeatInterval = 10
    VERSION_CODE = 180800
    WEBCAST_SDK_VERSION = "1.0.15"
    _default_combo_aggregator = GiftComboAggregator()

    def __init__(self, douyin_dm_cookies:str=None) -> None:
        self._combo_aggregator = GiftComboAggregator()
        cookies = load_douyin_cookies(douyin_dm_cookies)
        if cookies:
            self._using_custom_cookies = True
            self.headers = douyin_utils.get_headers(extra_cookies=cookies)
            has_login = bool(cookies.get('sessionid') or cookies.get('sessionid_ss'))
            logger.debug('已加载抖音弹幕 Cookie（%d 项，含登录态=%s）', len(cookies), has_login)
        else:
            self._using_custom_cookies = False
            self.headers = douyin_utils.get_headers()

    async def get_ws_info(self, url, **kwargs):
        from DMR.LiveAPI.coordinator import get_coordinator
        _, room_id = split_url(url)
        coord = get_coordinator('douyin')
        snap = coord.get_snapshot(room_id, ttl=15.0)
        room_info = None
        if isinstance(snap, dict) and snap.get('data'):
            room_info = snap['data'][0]
        if room_info is None:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                        douyin_utils.build_request_url(f"https://live.douyin.com/webcast/room/web/enter/?web_rid={room_id}"),
                        headers=self.headers, timeout=5) as resp:
                    payload = json.loads(await resp.text())['data']
                    if isinstance(payload, dict) and payload.get('data'):
                        coord.set_snapshot(room_id, payload)
                    room_info = payload['data'][0]
        USER_UNIQUE_ID = DouyinDanmakuUtils.get_user_unique_id()
        VERSION_CODE = self.VERSION_CODE
        WEBCAST_SDK_VERSION = self.WEBCAST_SDK_VERSION
        sig_params = {
            "live_id": "1",
            "aid": "6383",
            "version_code": VERSION_CODE,
            "webcast_sdk_version": WEBCAST_SDK_VERSION,
            "room_id": room_info['id_str'],
            "sub_room_id": "",
            "sub_channel_id": "",
            "did_rule": "3",
            "user_unique_id": USER_UNIQUE_ID,
            "device_platform": "web",
            "device_type": "",
            "ac": "",
            "identity": "audience"
        }
        try:
            signature = await asyncio.to_thread(
                DouyinDanmakuUtils.get_signature,
                DouyinDanmakuUtils.get_x_ms_stub(sig_params),
            )
        except Exception as e:
            signature = 0
            logger.exception('获取抖音弹幕签名失败:')
            logger.exception(e)
        webcast5_params = {
            "app_name": "douyin_web",
            "room_id": room_info['id_str'],
            "compress": 'gzip',
            "version_code": VERSION_CODE,
            "webcast_sdk_version": WEBCAST_SDK_VERSION,
            "update_version_code": WEBCAST_SDK_VERSION,
            "live_id": "1",
            "did_rule": "3",
            "user_unique_id": USER_UNIQUE_ID,
            "identity": "audience",
            "signature": signature,
        }
        wss_url = f"wss://webcast5-ws-web-lf.douyin.com/webcast/im/push/v2/?{'&'.join([f'{k}={v}' for k, v in webcast5_params.items()])}"
        url = douyin_utils.build_request_url(wss_url)
        return url, []

    @classmethod
    def decode_msg(cls, data, combo_aggregator: GiftComboAggregator | None = None,
                   now: float | None = None):
        wss_package = PushFrame()
        wss_package.ParseFromString(data)
        log_id = wss_package.logId
        decompressed = gzip.decompress(wss_package.payload)
        payload_package = Response()
        payload_package.ParseFromString(decompressed)

        ack = None
        if payload_package.needAck:
            obj = PushFrame()
            obj.payloadType = 'ack'
            obj.logId = log_id
            obj.payload = payload_package.internalExt.encode('utf-8')
            ack = obj.SerializeToString()

        agg = combo_aggregator if combo_aggregator is not None else cls._default_combo_aggregator
        ts_now = datetime.now().timestamp() if now is None else now
        msgs = []
        for msg in payload_package.messagesList:
            try:
                msg_dict = cls._decode_one(msg, ts_now, combo_aggregator=agg)
            except Exception as e:                                # noqa: BLE001
                # 单条消息解析失败**不能**打死整条弹幕连接：decode_msg 由
                # websocket 收包循环直接调用，异常会顺着 fetch_danmaku →
                # asyncio.gather 冒到 dmc_task，触发 15~60 秒退避重连，
                # 期间该场次弹幕全丢。抖音上新消息类型/字段时，正确反应是
                # 丢掉这一条并继续收。
                logger.warning('抖音弹幕单条解析失败，已跳过（method=%s）: %r',
                               getattr(msg, 'method', '?'), e)
                continue
            if msg_dict is not None:
                msgs.append(msg_dict)

        msgs.extend(agg.flush_expired(ts_now))
        return msgs, ack

    def flush_pending(self, now: float | None = None):
        ts_now = datetime.now().timestamp() if now is None else now
        return self._combo_aggregator.flush_expired(ts_now)

    @classmethod
    def _decode_one(cls, msg, now: float,
                    combo_aggregator: GiftComboAggregator | None = None):
        """解析单条 payload，返回弹幕对象；不需要产出的（如 combo 未结束）返回 None。"""
        method = msg.method
        if method == 'WebcastChatMessage':
            chatMessage = ChatMessage()
            chatMessage.ParseFromString(msg.payload)
            data = json_format.MessageToDict(chatMessage, preserving_proto_field_name=True)
            name = _nick(data)
            content = data.get('content', '')
            return SimpleDanmaku(
                timestamp=now,
                uname=name,
                content=content,
                dtype='danmaku',
                color='ffffff'
            )
        elif method == 'WebcastMemberMessage':
            memberMessage = MemberMessage()
            memberMessage.ParseFromString(msg.payload)
            data = json_format.MessageToDict(memberMessage, preserving_proto_field_name=True)
            name = _nick(data)
            if not name:
                # 连 id 都没有的入场消息，模板渲染出来只有「来了」两个字，
                # 纯噪音，直接丢。
                return None
            return EntryDanmaku(
                timestamp=now,
                uname=name,
                content=f"{name}来了",
                dtype='entry',
                color='ffffff'
            )
        elif method == 'WebcastGiftMessage':
            giftMessage = GiftMessage()
            giftMessage.ParseFromString(msg.payload)
            data = json_format.MessageToDict(giftMessage, preserving_proto_field_name=True)
            gift = data.get('gift') or {}
            name = _nick(data)
            # 不能硬取：部分礼物消息不带 gift / diamondCount
            # （「粉丝团灯牌」「互动礼物」这类无实物礼）。
            gift_name = _gift_field(data, 'name')
            diamondCount = str(_gift_field(data, 'diamondCount', 0) or 0)
            repeatCount = int(data.get('repeatCount')
                              or data.get('comboCount')
                              or data.get('groupCount')
                              or 1)
            if gift_name:
                content = (f"{name}送给主播{repeatCount}个{gift_name}"
                           f"每个价值抖币{diamondCount}")
            else:
                content = f"{name}送出礼物"
            dm = GiftDanmaku(
                timestamp=now,
                uname=name,
                content=content,
                gift_name=gift_name,
                gift_count=repeatCount,
                gift_price=diamondCount,
                price_unit='抖币',
                dtype='gift',
                color='ffffff'
            )
            agg = combo_aggregator if combo_aggregator is not None else cls._default_combo_aggregator
            is_combo = bool(gift.get('combo'))
            repeat_end = bool(data.get('repeatEnd'))
            user = data.get('user') or {}
            combo_key = (
                str(data.get('groupId') or ''),
                str(user.get('id') or name),
                str(data.get('giftId') or gift.get('id') or gift_name),
            )
            return agg.ingest(combo_key, dm, now, combo=is_combo, repeat_end=repeat_end)
        else:
            return {"timestamp": now, "name": "", "content": "",
                    "msg_type": "other", "raw_data": msg}
