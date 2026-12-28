"""抖音弹幕解码（``DMR/LiveAPI/danmaku/douyin/__init__.py``）的健壮性测试。

覆盖点（对应 2026-12-13 线上事故）：

- ``user`` 里没有 ``nickName`` 时**不再 KeyError**（原先是 ``data['user']['nickName']`` 硬取，
  抖音下发的 User 只带 id 的情况直接把整条弹幕线程打死，实测 12 次）；
- ``user`` 字段整体缺失时也能解析，昵称降级为短号/数字 id/空串；
- 礼物消息缺 ``gift`` / ``diamondCount`` 时不再 KeyError；
- 连 id 都没有的入场消息直接丢弃（否则渲染出来只有「来了」两个字）；
- **单条消息解析失败只丢这一条**，同一帧里的其它消息照常返回
  （若让异常冒出去，会顺着 fetch_danmaku → asyncio.gather 打死整个连接，
  触发 15~60 秒退避重连，期间该场次弹幕全丢）。

用例不联网：直接构造 protobuf + gzip 帧喂给 ``decode_msg``。
"""
from __future__ import annotations

import gzip
import unittest

from unit_tests.support import DMRTestCase


def _frame(*messages) -> bytes:
    """把若干 ``Message`` 打包成一个真实的 PushFrame（gzip 压缩 payload）。"""
    from DMR.LiveAPI.danmaku.douyin.dy_pb2 import PushFrame, Response

    resp = Response(messagesList=list(messages))
    return PushFrame(payload=gzip.compress(resp.SerializeToString())).SerializeToString()


def _msg(method: str, payload):
    from DMR.LiveAPI.danmaku.douyin.dy_pb2 import Message

    return Message(method=method, payload=payload.SerializeToString())


class DouyinDecodeTestCase(DMRTestCase):
    @classmethod
    def setUpClass(cls):
        # 缺依赖时（未装 protobuf）整组跳过，而不是让 discover 报 ImportError
        try:
            from DMR.LiveAPI.danmaku.douyin import Douyin  # noqa: F401
        except Exception as exc:                                  # noqa: BLE001
            raise unittest.SkipTest(f'douyin 解码依赖不可用: {exc}')

    def decode(self, *messages):
        from DMR.LiveAPI.danmaku.douyin import Douyin

        return Douyin.decode_msg(_frame(*messages))

    # --- 用户名降级 -------------------------------------------------------

    def test_chat_without_nickname_falls_back_to_short_id(self):
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import ChatMessage, User

        chat = ChatMessage(user=User(id=8888, shortId=12345), content='你好')
        msgs, _ = self.decode(_msg('WebcastChatMessage', chat))

        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].uname, '12345')
        self.assertEqual(msgs[0].content, '你好')
        self.assertEqual(msgs[0].dtype, 'danmaku')

    def test_chat_without_short_id_falls_back_to_numeric_id(self):
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import ChatMessage, User

        chat = ChatMessage(user=User(id=8888), content='hi')
        msgs, _ = self.decode(_msg('WebcastChatMessage', chat))

        self.assertEqual(msgs[0].uname, '8888')

    def test_chat_prefers_nickname_when_present(self):
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import ChatMessage, User

        chat = ChatMessage(user=User(id=8888, shortId=12345, nickName='涛哥'), content='hi')
        msgs, _ = self.decode(_msg('WebcastChatMessage', chat))

        self.assertEqual(msgs[0].uname, '涛哥')

    def test_chat_without_user_at_all_still_decodes(self):
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import ChatMessage

        chat = ChatMessage(content='空用户')
        msgs, _ = self.decode(_msg('WebcastChatMessage', chat))

        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].uname, '')

    def test_chat_without_content_still_decodes(self):
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import ChatMessage, User

        chat = ChatMessage(user=User(nickName='甲'))
        msgs, _ = self.decode(_msg('WebcastChatMessage', chat))

        self.assertEqual(msgs[0].content, '')

    # --- 入场消息 ---------------------------------------------------------

    def test_entry_message_uses_nickname(self):
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import MemberMessage, User

        member = MemberMessage(user=User(nickName='乙'))
        msgs, _ = self.decode(_msg('WebcastMemberMessage', member))

        self.assertEqual(msgs[0].uname, '乙')
        self.assertEqual(msgs[0].content, '乙来了')
        self.assertEqual(msgs[0].dtype, 'entry')

    def test_entry_without_any_identity_is_dropped(self):
        """连 id 都没有的入场消息渲染出来只有「来了」，属噪音，直接丢。"""
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import MemberMessage

        msgs, _ = self.decode(_msg('WebcastMemberMessage', MemberMessage()))

        self.assertEqual(msgs, [])

    # --- 礼物消息 ---------------------------------------------------------

    def test_gift_without_diamond_count(self):
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import GiftMessage, GiftStruct, User

        gift = GiftMessage(user=User(nickName='涛哥'), gift=GiftStruct(name='小心心'),
                           repeatCount=3)
        msgs, _ = self.decode(_msg('WebcastGiftMessage', gift))

        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].dtype, 'gift')
        self.assertEqual(msgs[0].uname, '涛哥')
        self.assertEqual(msgs[0].gift_name, '小心心')
        self.assertEqual(msgs[0].gift_count, 3)
        self.assertIn('小心心', msgs[0].content)

    def test_gift_without_gift_struct(self):
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import GiftMessage, User

        gift = GiftMessage(user=User(id=777), repeatCount=2)
        msgs, _ = self.decode(_msg('WebcastGiftMessage', gift))

        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].gift_name, '')
        self.assertIn('送出礼物', msgs[0].content)

    def test_unfinished_combo_gift_is_skipped(self):
        """combo 未结束（无 repeatEnd）的礼物不产出，避免连击刷屏。"""
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import GiftMessage, GiftStruct, User

        gift = GiftMessage(user=User(nickName='丙'),
                           gift=GiftStruct(name='玫瑰', combo=True), repeatCount=1)
        msgs, _ = self.decode(_msg('WebcastGiftMessage', gift))

        self.assertEqual(msgs, [])

    # --- 整帧健壮性 -------------------------------------------------------

    def test_unknown_method_is_kept_as_other(self):
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import ChatMessage

        chat = ChatMessage(content='x')
        msgs, _ = self.decode(_msg('WebcastSomeNewMessage', chat))

        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]['msg_type'], 'other')

    def test_one_bad_message_does_not_kill_the_frame(self):
        """坏消息被跳过，同帧的好消息必须照常返回。

        这是本组测试的核心：原先任何一条消息解析异常都会顺着
        fetch_danmaku → asyncio.gather 打死整条连接，退避重连 15~60 秒。
        """
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import ChatMessage, Message, User

        good1 = _msg('WebcastChatMessage',
                     ChatMessage(user=User(nickName='甲'), content='一'))
        # 声明成 ChatMessage 但塞进一段无法按 proto 解析的垃圾字节
        bad = Message(method='WebcastChatMessage', payload=b'\xff\xff\xff\xff\xff\xff')
        good2 = _msg('WebcastChatMessage',
                     ChatMessage(user=User(nickName='乙'), content='二'))

        msgs, _ = self.decode(good1, bad, good2)

        self.assertEqual([m.content for m in msgs], ['一', '二'])

    def test_need_ack_produces_ack_frame(self):
        from DMR.LiveAPI.danmaku.douyin.dy_pb2 import PushFrame, Response

        resp = Response(needAck=True, internalExt='ext-token')
        frame = PushFrame(payload=gzip.compress(resp.SerializeToString())).SerializeToString()

        from DMR.LiveAPI.danmaku.douyin import Douyin

        msgs, ack = Douyin.decode_msg(frame)

        self.assertEqual(msgs, [])
        self.assertIsNotNone(ack)
        parsed = PushFrame()
        parsed.ParseFromString(ack)
        self.assertEqual(parsed.payloadType, 'ack')
        self.assertEqual(parsed.payload, b'ext-token')

    # --- Cookie 加载与 SDK 1.0.15 参数 ------------------------------------

    def test_load_douyin_cookies_formats_and_fallback(self):
        import json
        import os
        import tempfile
        from DMR.LiveAPI.danmaku.douyin import load_douyin_cookies

        self.assertEqual(load_douyin_cookies(None), {})
        self.assertEqual(load_douyin_cookies('   '), {})
        self.assertEqual(load_douyin_cookies('Cookie: ttwid=abc; sessionid=xyz; badseg;'), {
            'ttwid': 'abc',
            'sessionid': 'xyz',
        })
        self.assertEqual(load_douyin_cookies('{"ttwid": "1", "msToken": "2"}'), {
            'ttwid': '1',
            'msToken': '2',
        })

        with tempfile.TemporaryDirectory() as td:
            # 缺失文件路径静默降级匿名
            self.assertEqual(load_douyin_cookies(os.path.join(td, 'missing.txt')), {})

            # 只有注释的占位文件降级匿名
            placeholder = os.path.join(td, 'empty.txt')
            with open(placeholder, 'w', encoding='utf-8') as f:
                f.write('# 注释行\n\n   # 另一行注释\n')
            self.assertEqual(load_douyin_cookies(placeholder), {})

            # Cookie 文件含注释 + 原始 Cookie 行
            raw_fp = os.path.join(td, 'raw.txt')
            with open(raw_fp, 'w', encoding='utf-8') as f:
                f.write('# 仅用于测试\n"Cookie: ttwid=t1; sessionid_ss=s2"\n')
            self.assertEqual(load_douyin_cookies(raw_fp), {
                'ttwid': 't1',
                'sessionid_ss': 's2',
            })

            # 浏览器扩展导出的 JSON 数组格式
            arr_fp = os.path.join(td, 'cookies.json')
            with open(arr_fp, 'w', encoding='utf-8') as f:
                json.dump([{'name': 'ttwid', 'value': 'v1'}, {'name': 'msToken', 'value': 'v2'}], f)
            self.assertEqual(load_douyin_cookies(arr_fp), {'ttwid': 'v1', 'msToken': 'v2'})

            # 坏 JSON 安全降级匿名
            bad_fp = os.path.join(td, 'bad.json')
            with open(bad_fp, 'w', encoding='utf-8') as f:
                f.write('{broken')
            self.assertEqual(load_douyin_cookies(bad_fp), {})

    def test_douyin_ws_params_use_sdk_1_0_15(self):
        import asyncio
        from urllib.parse import parse_qs, urlparse
        from unittest import mock
        from DMR.LiveAPI.danmaku.douyin import Douyin

        self.assertEqual(Douyin.WEBCAST_SDK_VERSION, '1.0.15')
        fake_coord = mock.Mock()
        fake_coord.get_snapshot.return_value = {'data': [{'id_str': '1234567890123456789'}]}
        with mock.patch('DMR.LiveAPI.danmaku.douyin.douyin_utils.get_headers', return_value={}), \
                mock.patch('DMR.LiveAPI.coordinator.get_coordinator', return_value=fake_coord), \
                mock.patch('DMR.LiveAPI.danmaku.douyin.utils.DouyinDanmakuUtils.get_signature', return_value='sig'), \
                mock.patch('DMR.LiveAPI.danmaku.douyin.douyin_utils.build_request_url', side_effect=lambda u, query=None: u):
            dy = Douyin()
            ws_url, _ = asyncio.run(dy.get_ws_info('https://live.douyin.com/123456789012'))
        qs = parse_qs(urlparse(ws_url).query)
        self.assertEqual(qs.get('webcast_sdk_version'), ['1.0.15'])
        self.assertEqual(qs.get('update_version_code'), ['1.0.15'])
        self.assertEqual(qs.get('app_name'), ['douyin_web'])


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
