from abc import ABC, abstractmethod
import random


class RadioOnlyStreamError(RuntimeError):
    """房间当前只提供 radio（语音直播/电台）线路，没有可录制的视频流。

    2026-12-19 实测（抖音 TG家里蹲）：房间切到语音直播后接口只给
    ``.../radio/stream-<id>_or4.flv``，画面是 256x256 纯白占位视频轨 + AAC 音频，
    且源站时钟只有实时 ~0.78x。上层捕获此异常后应**跳过录制**（不建场次、不上报错误），
    等房间恢复视频线路再录。由 ``LiveAPI.GetStreamURL`` 原样透传，不能被吞成 None。
    """


class BaseAPI(ABC):
    _default_header = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'User-Agent': 'Mozilla/5.0 (Linux; Android 5.0; SM-G900P Build/LRX21T) AppleWebKit/537.36 '
                            '(KHTML, like Gecko) Chrome/75.0.3770.100 Mobile Safari/537.36 '
        }
    
    @abstractmethod
    def is_available(self) -> bool:
        pass

    @abstractmethod
    def onair(self) -> bool:
        pass
    
    @abstractmethod
    def get_info(self) -> tuple:
        """
        return: title,uname,face_url,keyframe_url
        """
        pass
    
    def get_stream_url(self, **kwargs) -> str:
        return random.choice(self.get_stream_urls(**kwargs))['stream_url']

    @abstractmethod
    def get_stream_urls(self, **kwargs) -> list:
        pass

    def get_stream_header(self) -> dict:
        """
        return: HTTP header of stream url
        """
        return self._default_header
    
