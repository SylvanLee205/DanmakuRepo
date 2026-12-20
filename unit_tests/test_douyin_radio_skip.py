"""抖音 radio（语音直播/电台）线路过滤 + 跳过录制 的测试（2026-12-20）。

背景（2026-12-19 线上，TG家里蹲）：
    房间切到语音直播后，抖音接口只返回 radio 线路
    ``pull-flv-l1.douyincdn.com/radio/stream-<id>_or4.flv`` ——
    256x256 纯白占位视频轨 + AAC 音频，源站时钟只有实时 ~0.78x。
    DMR 的 0.8x 慢速熔断把它掐成「录 20 秒 → 断流 → 重连」死循环（一夜 39 次告警），
    还产出一堆 256x256 白底「弹幕版」。

修复（用户要求：radio 线路直接跳过，不录）：
    1. ``DMR/LiveAPI/douyin.py``：``is_radio_url`` 识别 radio 地址；
       ``get_stream_urls`` 过滤 radio；只剩 radio 时抛 ``RadioOnlyStreamError``。
    2. ``DMR/LiveAPI/__init__.py``：``GetStreamURL`` 对该异常原样透传（不吞成 None）。
    3. ``DMR/Downloader/stream_downloader.py``：``start_helper`` 在发 livestart
       **之前**预取地址，遇到 ``RadioOnlyStreamError`` 只记一条 info、不建场次、
       不发 liveerror，按 ``start_check_interval`` 定时复查。

用例不联网：接口响应与 LiveAPI 均为替身。
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import types
import unittest
import urllib.parse

from unit_tests.support import DMRTestCase

RADIO_URL = ('http://pull-flv-l1.douyincdn.com/radio/'
             'stream-697101740865486882_or4.flv?sign=abc')
STAGE_URL = ('http://pull-flv-l26.douyincdn.com/stage/'
             'stream-697101698179793035_Stage0T000hd.flv?sign=def')


def _make_douyin(urls_main, *, quality='hd', with_sdk=True):
    """构造不联网的 ``douyin`` 实例：``_get_response_douyin`` 直接返回假响应。"""
    from DMR.LiveAPI.douyin import douyin

    api = douyin.__new__(douyin)
    api.web_rid = 'test_room'
    api.real_rid = '0' * 19
    api.sess = types.SimpleNamespace(close=lambda: None)
    if with_sdk:
        stream_data = urllib.parse.quote(json.dumps({'data': {quality: {'main': urls_main}}}))
        stream_info = {
            'live_core_sdk_data': {'pull_data': {
                'stream_data': stream_data,
                'options': {'qualities': [{'sdk_key': 'origin'}, {'sdk_key': quality}]},
            }},
            'flv_pull_url': {'FULL_HD1': list(urls_main.values())[0]},
        }
    else:
        stream_info = {'flv_pull_url': {'FULL_HD1': list(urls_main.values())[0]}}
    resp = {'data': [{'stream_url': stream_info}]}
    api._get_response_douyin = lambda: resp
    return api


class RadioUrlTestCase(DMRTestCase):
    def test_is_radio_url(self):
        from DMR.LiveAPI.douyin import is_radio_url

        self.assertTrue(is_radio_url(RADIO_URL))
        self.assertTrue(is_radio_url('http://pull-flv-l1.douyincdn.com/radio/stream-1_or4.flv'))
        self.assertTrue(is_radio_url('https://pull-flv-l1.douyincdn.com/radio/stream-1.flv?k=v'))
        self.assertFalse(is_radio_url(STAGE_URL))
        self.assertFalse(is_radio_url('http://pull-flv-l26.douyincdn.com/stage/stream-1_Stage0T000hd.flv'))
        # ⚠️ `_or4` 是 origin 画质的正常后缀，不是 radio（2026-12-20 误过滤教训）
        self.assertFalse(is_radio_url(
            'http://pull-flv-l1.douyincdn.com/stage/stream-408876947165151262_or4.flv?keeptime=1'))
        self.assertFalse(is_radio_url(
            'http://pull-hls-l1.douyincdn.com/stage/stream-408876947165151262_or4/playlist.m3u8'))
        self.assertFalse(is_radio_url(
            'http://pull-lls-l1.douyincdn.com/stage/stream-408876947165151262_or4.sdp?keeptime=1'))
        self.assertFalse(is_radio_url(''))
        self.assertFalse(is_radio_url(None))

    def test_stage_origin_or4_flv_is_kept(self):
        """stage 线路的 origin 档（_or4.flv）绝不能被当成 radio 过滤掉。"""
        origin_flv = ('http://pull-flv-l1.douyincdn.com/stage/'
                      'stream-408876947165151262_or4.flv?keeptime=1')
        api = _make_douyin({'flv': origin_flv, 'hls': 'http://pull-hls-l1.douyincdn.com/stage/x_or4/playlist.m3u8'})
        self.assertEqual([u['stream_url'] for u in api.get_stream_urls()],
                         [origin_flv, 'http://pull-hls-l1.douyincdn.com/stage/x_or4/playlist.m3u8'])
        self.assertEqual(api.get_stream_url(), origin_flv)
        self.assertEqual(api.get_stream_url(stream_type='flv'), origin_flv)

    def test_only_radio_urls_raise(self):
        from DMR.LiveAPI.BaseAPI import RadioOnlyStreamError

        api = _make_douyin({'flv': RADIO_URL})
        with self.assertRaises(RadioOnlyStreamError):
            api.get_stream_urls()
        with self.assertRaises(RadioOnlyStreamError):
            api.get_stream_url()

    def test_radio_filtered_out_when_video_available(self):
        api = _make_douyin({'flv': STAGE_URL, 'hls': RADIO_URL})
        urls = api.get_stream_urls()
        self.assertEqual([u['stream_url'] for u in urls], [STAGE_URL])
        self.assertEqual(api.get_stream_url(), STAGE_URL)
        self.assertEqual(api.get_stream_url(stream_type='flv'), STAGE_URL)

    def test_video_only_unchanged(self):
        api = _make_douyin({'flv': STAGE_URL})
        self.assertEqual([u['stream_url'] for u in api.get_stream_urls()], [STAGE_URL])
        self.assertEqual(api.get_stream_url(), STAGE_URL)

    def test_fallback_branch_radio_only_raises(self):
        from DMR.LiveAPI.BaseAPI import RadioOnlyStreamError

        api = _make_douyin({'flv': RADIO_URL}, with_sdk=False)
        with self.assertRaises(RadioOnlyStreamError):
            api.get_stream_urls()


class LiveAPIPassthroughTestCase(DMRTestCase):
    def test_get_stream_url_reraises_radio_only(self):
        from DMR.LiveAPI import LiveAPI
        from DMR.LiveAPI.BaseAPI import RadioOnlyStreamError

        class _Api:
            def get_stream_url(self, **kwargs):
                raise RadioOnlyStreamError('只有 radio')

        wrapper = LiveAPI.__new__(LiveAPI)
        wrapper.platform, wrapper.rid = 'douyin', '1'
        wrapper.api_class = _Api()
        with self.assertRaises(RadioOnlyStreamError):
            wrapper.GetStreamURL()

    def test_get_stream_url_still_swallows_other_errors(self):
        from DMR.LiveAPI import LiveAPI

        class _Api:
            def get_stream_url(self, **kwargs):
                raise ValueError('风控')

        wrapper = LiveAPI.__new__(LiveAPI)
        wrapper.platform, wrapper.rid = 'douyin', '1'
        wrapper.api_class = _Api()
        self.assertIsNone(wrapper.GetStreamURL())


class _RadioOnlyAPI:
    def __init__(self):
        self.url_calls = 0

    def Onair(self):
        return True

    def GetStreamURL(self, **kwargs):
        from DMR.LiveAPI.BaseAPI import RadioOnlyStreamError

        self.url_calls += 1
        raise RadioOnlyStreamError('抖音123当前只有 radio 语音线路（1 条），没有可录制的视频流')


class StreamDownloaderRadioSkipTestCase(DMRTestCase):
    def _make_task(self, liveapi):
        from DMR.Downloader.stream_downloader import StreamDownloadTask

        task = StreamDownloadTask.__new__(StreamDownloadTask)
        task.taskname = 'radiotask'
        task.plat, task.rid = 'douyin', '123'
        task.url = 'https://live.douyin.com/123'
        task.liveapi = liveapi
        task.stream_option = {}
        task.send_queue = queue.Queue()
        task.logger = logging.getLogger('test.dmr.radio')
        task.advanced_video_args = {'start_check_interval': 0.01, 'stop_check_interval': 0.01}
        task.stop_wait_time = 0
        task.loop = True
        return task

    def test_prefetched_url_consumed_once(self):
        class _Api:
            def __init__(self):
                self.calls = 0

            def GetStreamURL(self, **kwargs):
                self.calls += 1
                return STAGE_URL

        api = _Api()
        task = self._make_task(api)
        task._prefetched_stream_url = STAGE_URL
        self.assertEqual(task._fetch_stream_url(), STAGE_URL)
        self.assertNotIn('_prefetched_stream_url', task.__dict__)
        self.assertEqual(api.calls, 0)
        # 没有预取结果时才真正去请求接口
        self.assertEqual(task._fetch_stream_url(), STAGE_URL)
        self.assertEqual(api.calls, 1)

    def test_start_helper_skips_radio_without_livestart(self):
        api = _RadioOnlyAPI()
        task = self._make_task(api)
        with self.assertLogs('test.dmr.radio', level='INFO') as cm:
            t = threading.Thread(target=task.start_helper, daemon=True)
            t.start()
            time.sleep(0.08)
            task.loop = False
            t.join(3)
        self.assertFalse(t.is_alive())
        self.assertGreaterEqual(api.url_calls, 1)
        # 不建场次、不发任何事件（尤其不能有 livestart / liveerror）
        self.assertTrue(task.send_queue.empty(), 'radio 跳过时不应发送任何事件')
        joined = '\n'.join(cm.output)
        self.assertIn('跳过本次，不录制', joined)
        self.assertNotIn('流中断', joined)
