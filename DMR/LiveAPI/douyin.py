import logging
import random
import re
import os
import threading
import time
from typing import Optional
import requests
import urllib
import json
try:
    from .BaseAPI import BaseAPI, RadioOnlyStreamError
except ImportError:
    from BaseAPI import BaseAPI, RadioOnlyStreamError
try:
    from .abogus import ABogus
except ImportError:
    from abogus import ABogus
from DMR.utils import random_user_agent
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse


logger = logging.getLogger(__name__)


def is_radio_url(url) -> bool:
    """是否为抖音 radio（语音直播/电台）线路地址。

    实测（2026-12-19）：
      · radio 线路：``http://pull-flv-l1.douyincdn.com/radio/stream-<id>_or4.flv``
      · 视频线路：  ``http://pull-flv-l26.douyincdn.com/stage/stream-<id>_Stage0T000hd.flv``
                    ``http://pull-flv-l1.douyincdn.com/stage/stream-<id>_or4.flv``（origin 档）

    ⚠️ 只看路径段 ``/radio/``。**不要**用 ``_or4`` 后缀当判据：
    ``_or4`` 是 origin 画质的正常后缀（2026-12-20 曾误过滤过 stage 的 origin flv，
    导致接口只剩 hls/lls(.sdp)，ffmpeg 拿到 .sdp 直接 403）。
    """
    s = str(url or '')
    try:
        path = urllib.parse.urlparse(s).path
    except ValueError:
        path = s
    return '/radio/' in path.lower()


class douyin_utils():
    base_headers = {
        'authority': 'live.douyin.com',
        'accept-encoding': 'gzip, deflate',         # brotli 会导致返回内容无法解码
        'Referer': "https://live.douyin.com/",
        'user-agent': random_user_agent(),
    }
    cookies = {}

    _douyin_ttwid: Optional[str] = None
    _ttwid_lock = threading.Lock()
    _ttwid_ts: float = 0.0
    _TTWID_TTL = 6 * 3600
    # DOUYIN_USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/92.0.4515.159 Safari/537.36'
    CHARSET = "abcdef0123456789"
    LONG_CHATSET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"

    @staticmethod
    def get_ttwid(force_refresh: bool = False) -> Optional[str]:
        now = time.time()
        if (not force_refresh
                and douyin_utils._douyin_ttwid
                and now - douyin_utils._ttwid_ts < douyin_utils._TTWID_TTL):
            return douyin_utils._douyin_ttwid
        with douyin_utils._ttwid_lock:
            now = time.time()
            if (not force_refresh
                    and douyin_utils._douyin_ttwid
                    and now - douyin_utils._ttwid_ts < douyin_utils._TTWID_TTL):
                return douyin_utils._douyin_ttwid
            try:
                page = requests.get("https://live.douyin.com/1-2-3-4-5-6-7-8-9-0", timeout=15, 
                                    headers=douyin_utils.base_headers)
                douyin_utils._douyin_ttwid = page.cookies.get("ttwid")
                douyin_utils._ttwid_ts = time.time()
            except Exception as e:
                logger.exception(f'获取抖音ttwid失败: {e}')
                raise e
        return douyin_utils._douyin_ttwid

    @staticmethod
    def generate_ms_token() -> str:
        '''生成随机 msToken'''
        return ''.join(random.choice(douyin_utils.LONG_CHATSET) for _ in range(184))


    @staticmethod
    def generate_nonce() -> str:
        """生成 21 位随机十六进制小写 nonce"""
        return ''.join(random.choice(douyin_utils.CHARSET) for _ in range(21))


    @staticmethod
    def generate_odin_ttid() -> str:
        """生成 160 位随机十六进制小写 odin_ttid"""
        return ''.join(random.choice(douyin_utils.CHARSET) for _ in range(160))
    
    @classmethod
    def get_headers(cls, extra_cookies:dict=None) -> dict:
        headers = cls.base_headers.copy()
        cookies = {
            'ttwid': cls.get_ttwid(),
            '__ac_nonce': cls.generate_nonce(),
            'odin_ttid': cls.generate_odin_ttid(),
        }
        if extra_cookies:
            cookies.update(extra_cookies)
        headers['cookie'] = '; '.join(f'{k}={v}' for k,v in cookies.items())
        return headers
    
    @classmethod
    def build_request_url(cls, url:str, query:dict=None) -> str:
        user_agent = cls.base_headers.get('user-agent', '')
        
        parsed_url = urlparse(url)
        params_to_encode = (query or parse_qs(parsed_url.query)).copy()
        
        try:
            browser_info = user_agent.split(' ')[-1]
            browser_name = browser_info.split('/')[0]
            browser_version = browser_info.split('/')[1]
        except IndexError:
            browser_name = "Edge"
            browser_version = "124.0.0.0"
        params_to_encode.update({
            'aid': '6383',
            'enter_from': random.choice(['link_share', 'web_live']),
            'device_platform': 'web',
            'browser_language': 'zh-CN',
            'browser_platform': 'Win32',
            'browser_name': browser_name,
            'browser_version': browser_version,
        })
        
        encoded_params_str = urlencode(params_to_encode, doseq=True)
        abogus_generator = ABogus(user_agent=user_agent)
        abogus_value = abogus_generator.generate_abogus(params=encoded_params_str, body="")[1]
        final_params = params_to_encode
        final_params['a_bogus'] = abogus_value
        new_query_string = urlencode(final_params, doseq=True)
        new_url = urlunparse((
            parsed_url.scheme,
            parsed_url.netloc,
            parsed_url.path,
            parsed_url.params,
            new_query_string,
            parsed_url.fragment
        ))
        return new_url


class douyin(BaseAPI):
    def __init__(self, rid:str) -> None:
        from .coordinator import get_coordinator
        self.web_rid = rid
        self._coord = get_coordinator('douyin')
        self.sess = self._coord.session
        self._uses_shared_session = True
        self._lock = threading.RLock()
        self._resp_cache = None  # (monotonic_ts, data)
        self.headers = douyin_utils.get_headers()
        if len(rid) == 19:
            self.real_rid = rid
        else:
            try:
                resp = self._get_response_douyin()
                self.real_rid = resp['data'][0]['id_str']
            except:
                raise Exception(f'解析抖音房间号{rid}错误.')
    
    def __del__(self):
        # 共享连接池 Session 由 PlatformCoordinator 托管，不能在单任务析构时关闭
        if not getattr(self, '_uses_shared_session', False):
            sess = getattr(self, 'sess', None)
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass

    def is_available(self) -> bool:
        return len(self.real_rid) == 19
    
    def _get_response_douyin(self, use_cache: bool = True, cache_ttl: float = 8.0):
        use_shared = bool(getattr(self, '_uses_shared_session', False))
        coord = getattr(self, '_coord', None) if use_shared else None
        with self._lock:
            now = time.monotonic()
            if use_cache and self._resp_cache is not None:
                cached_ts, cached_data = self._resp_cache
                if now - cached_ts < cache_ttl:
                    return cached_data
            if use_cache and coord is not None:
                snap = coord.get_snapshot(self.web_rid, ttl=cache_ttl)
                if snap is not None:
                    self._resp_cache = (now, snap)
                    return snap
            if coord is not None:
                coord.acquire(timeout=5.0)
            url = 'https://live.douyin.com/webcast/room/web/enter/'
            params = {
                'web_rid': self.web_rid,
            }
            self.headers = douyin_utils.get_headers()
            url = douyin_utils.build_request_url(url, query=params)
            # 2026-10-23：5 秒 → 10 秒。实测 5 秒偏短，抖音侧一慢就 ReadTimeout，
            # 而这个异常发生在 StreamDownloadTask 构造瞬间，会直接让该主播本次开播
            # 录不到（Downloader.newtask 抛异常 → 消息被丢弃）。配合 newtask 的
            # 自动重试（30/60/90 秒）使用，误重启风险可控。
            text = self.sess.get(url, headers=self.headers, timeout=10).text
            # ⚠️ 2026-11-29：不要再传 params=params —— build_request_url 已经把
            #    web_rid 写进 URL 的查询串（并参与签名），再传一次会让 requests
            #    追加重复参数（web_rid 出现两遍），签名与参数对不上时抖音会返回
            #    风控页，表现为 Onair 拿不到 data。
            data = json.loads(text)['data']
            if isinstance(data, dict) and data.get('data'):
                self._resp_cache = (time.monotonic(), data)
                if coord is not None:
                    coord.set_snapshot(self.web_rid, data)
            elif coord is not None and isinstance(data, dict) and not data.get('data'):
                coord.maybe_refresh_ttwid()
            return data

    def onair(self) -> bool:
        resp = self._get_response_douyin()
        code = resp['data'][0]['status']
        return code == 2

    def get_stream_urls(self, **kwargs) -> str:
        resp = self._get_response_douyin()
        stream_info = resp['data'][0]['stream_url']
        real_urls = []
        try:
            extra_data = stream_info['live_core_sdk_data']['pull_data']['stream_data']
            extra_data = json.loads(urllib.parse.unquote(extra_data))
            qualities = stream_info['live_core_sdk_data']['pull_data']['options']['qualities']
            this_quality = qualities[-1]['sdk_key']
            url_dict = extra_data['data']
            for stype, url in url_dict[this_quality]['main'].items():
                if not str(url).startswith('http'):
                    continue
                real_urls.append({
                    'quality': this_quality,
                    'stream_type': stype,
                    'stream_url': url,
                })
        except Exception as e:
            logger.debug(e)
            url = list(stream_info['flv_pull_url'].items())[0]
            real_urls = [{
                    'quality': url[0],
                    'stream_type': 'flv',
                    'stream_url': url[1],
                }]

        # ⚠️ 2026-12-20：过滤 radio（语音直播/电台）线路，只保留可录制的视频流。
        #    2026-12-19 实测：房间切到语音直播后接口只给
        #    ``pull-flv-l1.douyincdn.com/radio/stream-<id>_or4.flv`` ——
        #    画面是 256x256 纯白占位视频轨 + AAC 音频，源站时钟只有实时 ~0.78x，
        #    会被 0.8x 慢速熔断反复掐断（一夜 39 次告警、成品全是白底占位）。
        #    全被过滤光时抛 RadioOnlyStreamError，由下载器按「跳过不录」处理。
        radio_urls = [u for u in real_urls if is_radio_url(u['stream_url'])]
        if radio_urls:
            real_urls = [u for u in real_urls if not is_radio_url(u['stream_url'])]
            if not real_urls:
                raise RadioOnlyStreamError(
                    f'抖音{self.web_rid}当前只有 radio 语音线路（{len(radio_urls)} 条），没有可录制的视频流')
            logger.debug(
                f'抖音{self.web_rid}忽略 {len(radio_urls)} 条 radio 语音线路，保留 {len(real_urls)} 条视频线路')
        return real_urls
    
    def get_stream_url(self, stream_type=None, **kwargs) -> str:
        # ⚠️ 2026-11-29：原来无条件写死 'flv'，配置里的 stream_type 被静默忽略
        #    （文档说可选，实际永远只有 flv）。现在只做**默认值**，显式配置仍生效。
        if not stream_type:
            stream_type = 'flv'
        
        avail_urls = self.get_stream_urls()
        selected_urls = []
        for url_info in avail_urls:
            if url_info['stream_type'] != stream_type:
                continue
            uri = url_info['stream_url']
            selected_urls.append(uri)
        
        if not selected_urls:
            logger.warning(f'抖音{self.web_rid}没有{stream_type}流，将使用默认选项.')
            return random.choice(avail_urls)['stream_url']
        else:
            return random.choice(selected_urls)

    def get_info(self) -> tuple:
        resp = self._get_response_douyin()
        title = resp['data'][0]['title']
        uname = resp['user']['nickname']
        face_url = resp['user']['avatar_thumb']['url_list'][0]
        keyframe_url = None
        return title, uname, face_url, keyframe_url

if __name__ == '__main__':
    api = douyin('458897981613')
    print(api.get_stream_url())
