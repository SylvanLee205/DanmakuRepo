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


if __name__ == '__main__':                                    # pragma: no cover
    unittest.main()
