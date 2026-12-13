# 抖音的弹幕录制参考了 https://github.com/LyzenX/DouyinLiveRecorder 和 https://github.com/YunzhiYike/live-tool
# 抖音的弹幕录制参考了 https://github.com/biliup/biliup/blob/master/biliup/plugins/Danmaku/douyin.py
# 2024.6.23 抖音的弹幕录制参考了 https://github.com/SecPhases/DanmakuRender/commit/fd6d85afede5845274ad699bbcdf5db98e68977e

from datetime import datetime
import threading
import asyncio
import gzip
import re
import time
import re
import requests
import urllib
import json
import logging
import random
import websocket
from google.protobuf import json_format
from concurrent.futures import ThreadPoolExecutor, as_completed

from DMR.LiveAPI.douyin import douyin_utils
from DMR.utils import split_url, cookiestr2dict, SimpleDanmaku, GiftDanmaku, EntryDanmaku
from .dy_pb2 import PushFrame, Response, ChatMessage, GiftMessage, MemberMessage
from .utils import DouyinDanmakuUtils
import aiohttp

logger = logging.getLogger(__name__)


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


class Douyin:
    heartbeat = b':\x02hb'
    heartbeatInterval = 10

    def __init__(self, douyin_dm_cookies:str=None) -> None:
        if not douyin_dm_cookies:
            self.headers = douyin_utils.get_headers()
        else:
            try:
                if douyin_dm_cookies.endswith('.json'):
                    with open(douyin_dm_cookies, 'r', encoding='utf-8') as f:
                        cookies = json.load(f)
                else:
                    cookies = cookiestr2dict(douyin_dm_cookies)
                self.headers = douyin_utils.get_headers(extra_cookies=cookies)
            except Exception as e:
                logger.exception(f'解析抖音cookies错误: {e}, 使用默认cookies.')
                self.headers = douyin_utils.get_headers()

    async def get_ws_info(self, url, **kwargs):
        async with aiohttp.ClientSession() as session:
            _, room_id = split_url(url)
            async with session.get(
                    douyin_utils.build_request_url(f"https://live.douyin.com/webcast/room/web/enter/?web_rid={room_id}"),
                    headers=self.headers, timeout=5) as resp:
                room_info = json.loads(await resp.text())['data']['data'][0]
                USER_UNIQUE_ID = DouyinDanmakuUtils.get_user_unique_id()
                VERSION_CODE = 180800 # https://lf-cdn-tos.bytescm.com/obj/static/webcast/douyin_live/7697.782665f8.js -> a.ry
                WEBCAST_SDK_VERSION = "1.0.14-beta.0" # https://lf-cdn-tos.bytescm.com/obj/static/webcast/douyin_live/7697.782665f8.js -> ee.VERSION
                # logger.info(f"user_unique_id: {USER_UNIQUE_ID}")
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
                    signature = DouyinDanmakuUtils.get_signature(DouyinDanmakuUtils.get_x_ms_stub(sig_params))
                except Exception as e:
                    signature = 0
                    logger.exception('获取抖音弹幕签名失败:')
                    logger.exception(e)
                # logger.info(f"signature: {signature}")
                webcast5_params = {
                    "room_id": room_info['id_str'],
                    "compress": 'gzip',
                    # "app_name": "douyin_web",
                    "version_code": VERSION_CODE,
                    "webcast_sdk_version": WEBCAST_SDK_VERSION,
                    # "update_version_code": "1.0.14-beta.0",
                    # "cookie_enabled": "true",
                    # "screen_width": "1920",
                    # "screen_height": "1080",
                    # "browser_online": "true",
                    # "tz_name": "Asia/Shanghai",
                    # "cursor": "t-1718899404570_r-1_d-1_u-1_h-7382616636258522175",
                    # "internal_ext": "internal_src:dim|wss_push_room_id:7382580251462732598|wss_push_did:7344670681018189347|first_req_ms:1718899404493|fetch_time:1718899404570|seq:1|wss_info:0-1718899404570-0-0|wrds_v:7382616716703957597",
                    # "host": "https://live.douyin.com",
                    "live_id": "1",
                    "did_rule": "3",
                    # "endpoint": "live_pc",
                    # "support_wrds": "1",
                    "user_unique_id": USER_UNIQUE_ID,
                    # "im_path": "/webcast/im/fetch/",
                    "identity": "audience",
                    # "need_persist_msg_count": "15",
                    # "insert_task_id": "",
                    # "live_reason": "",
                    # "heartbeatDuration": "0",
                    "signature": signature,
                }
                wss_url = f"wss://webcast5-ws-web-lf.douyin.com/webcast/im/push/v2/?{'&'.join([f'{k}={v}' for k, v in webcast5_params.items()])}"
                url = douyin_utils.build_request_url(wss_url)
                return url, []

    @classmethod
    def decode_msg(cls, data):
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
            obj.payloadType = payload_package.internalExt
            ack = obj.SerializeToString()
        
        msgs = []
        for msg in payload_package.messagesList:
            now = datetime.now().timestamp()
            try:
                msg_dict = cls._decode_one(msg, now)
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

        return msgs, ack

    @classmethod
    def _decode_one(cls, msg, now: float):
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
            if 'combo' in gift and 'repeatEnd' not in data:
                return None
            name = _nick(data)
            # 不能硬取：部分礼物消息不带 gift / diamondCount
            # （「粉丝团灯牌」「互动礼物」这类无实物礼）。
            gift_name = _gift_field(data, 'name')
            diamondCount = str(_gift_field(data, 'diamondCount', 0) or 0)
            repeatCount = data.get('repeatCount', 1) or 1
            if gift_name:
                content = (f"{name}送给主播{repeatCount}个{gift_name}"
                           f"每个价值抖币{diamondCount}")
            else:
                content = f"{name}送出礼物"
            return GiftDanmaku(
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
        else:
            return {"timestamp": now, "name": "", "content": "",
                    "msg_type": "other", "raw_data": msg}
