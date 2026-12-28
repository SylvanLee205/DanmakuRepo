# -*- coding: utf-8 -*-
"""只读验证抖音弹幕小号 Cookie 与礼物弹幕接收情况（绝不打印任何 Cookie 值）。

用法示例:
    python tools/check_douyin_cookie.py                     # 检查默认 Cookie 文件是否有效解析
    python tools/check_douyin_cookie.py --live --seconds 30 # 自动挑一个在播抖音间实测 30 秒
    python tools/check_douyin_cookie.py --room <web_rid>    # 指定房间号实测
    python tools/check_douyin_cookie.py --live --anonymous  # 强制匿名模式对比
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import gzip
import os
import ssl
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass


def _find_live_douyin_room() -> tuple[str, str] | None:
    """从 configs/*.yml 里挑一个当前正在直播的抖音房间。"""
    import requests
    import yaml
    from DMR.LiveAPI.douyin import douyin_utils

    headers = douyin_utils.get_headers()
    cfg_files = sorted(glob.glob(os.path.join(_ROOT, 'configs', '*.yml')))
    for fp in cfg_files:
        if os.path.basename(fp).lower().startswith('global'):
            continue
        try:
            data = yaml.safe_load(open(fp, encoding='utf-8')) or {}
            url = str(((data.get('download_args') or {}).get('url')) or '')
            if 'live.douyin.com/' not in url:
                continue
            rid = url.rstrip('/').split('/')[-1].split('?')[0]
            if not rid.isdigit():
                continue
            api_url = douyin_utils.build_request_url(
                f'https://live.douyin.com/webcast/room/web/enter/?web_rid={rid}'
            )
            resp = requests.get(api_url, headers=headers, timeout=6).json()
            info = ((resp.get('data') or {}).get('data') or [{}])[0]
            if info.get('status') == 2:
                name = os.path.splitext(os.path.basename(fp))[0]
                return name, rid
        except Exception:
            continue
    return None


async def _probe_ws(room_id: str, cookie_source: str | None, seconds: int) -> None:
    import aiohttp
    from DMR.LiveAPI.danmaku.douyin import Douyin
    from DMR.LiveAPI.danmaku.douyin.dy_pb2 import PushFrame, Response

    dy = Douyin(douyin_dm_cookies=cookie_source)
    mode = '自定义 Cookie' if dy._using_custom_cookies else '匿名模式'
    print(f'连接房间 {room_id}（{mode}，SDK={dy.WEBCAST_SDK_VERSION}，监听 {seconds}s）...')
    ws_url, _ = await dy.get_ws_info(f'https://live.douyin.com/{room_id}')
    ctx = ssl.create_default_context()
    ctx.set_ciphers('DEFAULT')

    methods: dict[str, int] = {}
    raw_gift_count = 0
    decoded_gifts: list[str] = []
    t0 = time.monotonic()

    async with aiohttp.ClientSession() as hs:
        async with hs.ws_connect(ws_url, ssl_context=ctx, headers=dy.headers) as ws:
            print('  ✅ WebSocket 已连接，等待消息...')
            while time.monotonic() - t0 < seconds:
                try:
                    msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                except asyncio.TimeoutError:
                    continue
                if msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    print(f'  ⚠️ WebSocket 断开: {msg.type}')
                    break
                if msg.type != aiohttp.WSMsgType.BINARY:
                    continue

                pf = PushFrame()
                pf.ParseFromString(msg.data)
                resp = Response()
                resp.ParseFromString(gzip.decompress(pf.payload))
                for m in resp.messagesList:
                    methods[m.method] = methods.get(m.method, 0) + 1
                    if m.method == 'WebcastGiftMessage':
                        raw_gift_count += 1

                dms, ack = dy.decode_msg(msg.data, combo_aggregator=dy._combo_aggregator)
                if ack:
                    await ws.send_bytes(ack)
                for dm in dms:
                    if getattr(dm, 'dtype', None) == 'gift':
                        decoded_gifts.append(dm.text)

    for dm in dy.flush_pending(now=time.time() + 10):
        decoded_gifts.append(f'[连击结算] {dm.text}')

    print('\n--- 统计结果 ---')
    print(f'  消息类型数: {len(methods)}，总条数: {sum(methods.values())}')
    for k, v in sorted(methods.items(), key=lambda x: -x[1]):
        print(f'    {k}: {v}')
    print(f'  原始 WebcastGiftMessage: {raw_gift_count}')
    print(f'  解码出 GiftDanmaku: {len(decoded_gifts)}')
    for sample in decoded_gifts[:5]:
        print(f'    礼物样例: {sample}')


def main() -> int:
    parser = argparse.ArgumentParser(description='验证抖音弹幕小号 Cookie（只读、不回显敏感值）')
    parser.add_argument('--file', default=os.path.join('.login_info', 'douyin_dm_cookies.txt'),
                        help='Cookie 文件路径（默认 .login_info/douyin_dm_cookies.txt）')
    parser.add_argument('--room', default='', help='指定抖音 web_rid 进行 WS 实测')
    parser.add_argument('--live', action='store_true', help='自动找一个当前在播的抖音房间实测')
    parser.add_argument('--seconds', type=int, default=30, help='WS 监听秒数（默认 30）')
    parser.add_argument('--anonymous', action='store_true', help='强制匿名模式（用于对比）')
    args = parser.parse_args()

    from DMR.LiveAPI.danmaku.douyin import load_douyin_cookies

    cookie_source = None if args.anonymous else args.file
    cookies = load_douyin_cookies(cookie_source)

    print('=== 抖音弹幕 Cookie 自检 ===')
    if args.anonymous:
        print('  模式: 强制匿名')
    elif not cookies:
        print(f'  文件: {args.file}')
        print('  状态: 未检测到有效 Cookie（当前将自动使用匿名模式）')
    else:
        has_ttwid = bool(cookies.get('ttwid'))
        has_session = bool(cookies.get('sessionid') or cookies.get('sessionid_ss'))
        has_mstoken = bool(cookies.get('msToken'))
        print(f'  文件: {args.file}')
        print(f'  状态: ✅ 已解析 {len(cookies)} 个字段（不回显具体值）')
        print(f'    ttwid:     {"有" if has_ttwid else "无"}')
        print(f'    sessionid: {"有" if has_session else "无（可能仍为游客态）"}')
        print(f'    msToken:   {"有" if has_mstoken else "无"}')

    target_room = args.room.strip()
    if not target_room and args.live:
        print('\n正在从 configs/*.yml 查找当前在播的抖音房间...')
        found = _find_live_douyin_room()
        if not found:
            print('  当前没有检测到在播的抖音直播间，稍后再试或用 --room 指定。')
            return 0
        print(f'  选中: {found[0]} ({found[1]})')
        target_room = found[1]

    if target_room:
        print()
        asyncio.run(_probe_ws(target_room, cookie_source, max(5, args.seconds)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
