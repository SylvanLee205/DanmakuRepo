import os
import subprocess
import json
import logging
import math
import threading
import warnings
import re
import copy

from .toolsmgr import ToolsList

logger = logging.getLogger(__name__)

_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[str, int, int], dict] = {}
_PROBE_CACHE_MAX = 256

class FFprobe():
    header = {
                'Content-Type': 'application/x-www-form-urlencoded',
                'User-Agent': 'Mozilla/5.0 (Linux; Android 5.0; SM-G900P Build/LRX21T) AppleWebKit/537.36 '
                                '(KHTML, like Gecko) Chrome/75.0.3770.100 Mobile Safari/537.36 '
            }

    @classmethod
    def ffprobe(cls) -> str:
        return ToolsList.get('ffprobe')
    
    @classmethod
    def clear_cache(cls) -> None:
        """清空 ``run_ffprobe`` 元数据缓存（主要供测试使用）。"""
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE.clear()

    @classmethod
    def run_ffprobe(cls, fpath, timeout: float = 60):
        """跑 ffprobe 读容器/流信息（按 ``(abspath, size, mtime_ns)`` 缓存）。

        ⚠️ 2026-11-16：加 timeout。这里在**渲染线程池**里被调用，遇到损坏
        文件或网络盘挂起时，无超时的 check_output 会永久占住一个渲染线程；
        线程池满之后后续所有渲染都排队，表现为"渲染不动了但进程还活着"。
        """
        cache_key = None
        try:
            st = os.stat(fpath)
            cache_key = (os.path.abspath(fpath), st.st_size, st.st_mtime_ns)
            with _PROBE_CACHE_LOCK:
                hit = _PROBE_CACHE.get(cache_key)
            if hit is not None:
                return copy.deepcopy(hit)
        except OSError:
            cache_key = None

        out = subprocess.check_output([
            cls.ffprobe(),
            '-i', fpath,
            '-print_format','json',
            '-select_streams', 'v:0',
            '-show_format','-show_streams',
            '-v','quiet'
            ], timeout=timeout)
        out = out.decode('utf8')
        res = json.loads(out)
        if cache_key is not None and isinstance(res, dict) and res:
            with _PROBE_CACHE_LOCK:
                if len(_PROBE_CACHE) >= _PROBE_CACHE_MAX:
                    _PROBE_CACHE.clear()
                _PROBE_CACHE[cache_key] = copy.deepcopy(res)
        return res

    #: ``probe_status`` 的三种结论
    PROBE_OK = 'ok'                   #: 解析成功，detail 是容器时长（秒）
    PROBE_UNREADABLE = 'unreadable'   #: ffprobe 能跑，但确实读不了这个文件（缺 moov / 非媒体文件）
    PROBE_UNAVAILABLE = 'unavailable'  #: 探测本身不成立（没装 ffprobe / 超时 / 权限），调用方必须 fail-open

    @classmethod
    def probe_status(cls, fpath, timeout: float = 60):
        """三态探测：文件可读 / 文件读不了 / 探测本身不可用。

        为什么必须区分（2026-11-16 第二轮复审 N-2）：
            ``get_duration`` 与 ``get_media_duration`` 把所有异常都吞成 ``-1``，
            调用方根本分不清"这台机器没装 ffprobe / 超时"和"这个 mp4 真的没有
            moov"。而恢复流程的判断是「读不出时长 → 删掉重新渲染」——
            在探测本身失效的那一天，它会**批量删掉好成品**。

        判据来源可靠：ffprobe 正常跑起来但文件读不了时，退出码非 0 且 stderr
        有具体信息（``moov atom not found`` / ``Invalid data found``）；
        没装 / 超时 / 无权限则在启动子进程阶段就抛异常，两者不会混淆。

        :returns: ``(status, detail)``
            * ``('ok', 时长秒数)``
            * ``('unreadable', 错误文本)``
            * ``('unavailable', 原因)``
        """
        try:
            exe = cls.ffprobe()
        except Exception as e:                                   # noqa: BLE001
            return cls.PROBE_UNAVAILABLE, f'找不到 ffprobe: {type(e).__name__}: {e}'
        try:
            proc = subprocess.run(
                [exe, '-v', 'error',
                 '-show_entries', 'format=duration',
                 '-of', 'default=nw=1:nk=1', str(fpath)],
                capture_output=True, text=True, timeout=timeout,
                encoding='utf-8', errors='replace',
            )
        except FileNotFoundError as e:
            return cls.PROBE_UNAVAILABLE, f'ffprobe 不存在: {e}'
        except subprocess.TimeoutExpired:
            return cls.PROBE_UNAVAILABLE, f'ffprobe 探测超时（{timeout}s）'
        except OSError as e:
            return cls.PROBE_UNAVAILABLE, f'ffprobe 无法启动: {type(e).__name__}: {e}'
        except Exception as e:                                   # noqa: BLE001
            return cls.PROBE_UNAVAILABLE, f'ffprobe 异常: {type(e).__name__}: {e}'

        if proc.returncode != 0:
            err = (proc.stderr or '').strip().replace('\n', ' ')[-300:]
            return cls.PROBE_UNREADABLE, err or f'ffprobe 退出码 {proc.returncode}'
        try:
            return cls.PROBE_OK, float((proc.stdout or '').strip().splitlines()[0])
        except (ValueError, IndexError):
            err = (proc.stderr or '').strip().replace('\n', ' ')[-300:]
            return cls.PROBE_UNREADABLE, err or 'ffprobe 未返回时长'

    @classmethod
    def is_playable(cls, path) -> bool:
        """这个文件是否**像个能播的媒体**（0 字节 / 缺索引的半截 mp4 都算不能）。

        用途：所有"看到成品就允许删源"的闸门（清理工具、磁盘紧急清理）
        都必须先过这一关，否则一个 0 字节或被中途杀掉的成品就能让源视频
        （唯一原始画质副本）被删掉。

        探测工具不可用时返回 ``True``（放行）：环境问题不该被当成"文件坏了"，
        否则 ffprobe 一缺，整个恢复/清理流程会集体误判。
        """
        try:
            if not path or not os.path.exists(path):
                return False
            if os.path.getsize(path) <= 0:
                return False
        except OSError:
            return False
        if str(path).lower().endswith(('.mp4', '.mov', '.m4v')):
            status, _detail = cls.probe_status(path)
            if status == cls.PROBE_UNREADABLE:
                return False
        return True

    @classmethod
    def get_duration(cls,fpath) -> float:
        try:
            res = cls.run_ffprobe(fpath)
            # ffprobe 的 format.duration 本身就是 end_time - start_time（媒体跨度），
            # 不是 end_time；TS 录制流的 start_time 常非零，减去它会把时长算短甚至归零。
            duration = float(res['format']['duration'])
            return max(duration, 0)
        except subprocess.TimeoutExpired:
            warnings.warn(f'ffprobe 读取超时（{fpath}）')
            return -1
        except Exception:                                        # noqa: BLE001
            return -1

    @classmethod
    def get_media_duration(cls, fpath, timeout=300) -> float:
        """按视频包时长求和，得到「可解码媒体时长」（秒），失败返回 -1。

        为什么需要这个口径（2026-11-16）：
            ``get_duration()`` 读的是 ``format.duration``，那是**时间轴跨度**，
            包含断流、卡顿、重连留下的空洞；而渲染时 ``-fflags +genpts``
            会把空洞压掉，产物时长对应的是**真正解码出来的画面总长**。
            拿跨度当基准，就会把完整产物判成残缺：
              实测 vvu 11-07 14:19：跨度 3601s，中间 21 处缺口共 514s，
              实际可解码 3060s，产物 3096s —— 被判成 86% 误删。
            视频包 ``duration_time`` 求和 ≈ 可解码总长，与产物语义一致。

        :returns: 秒数；拿不到有效包时长时返回 -1（调用方需自行兜底）。
        """
        try:
            out = subprocess.check_output(
                [
                    cls.ffprobe(),
                    '-v', 'error',
                    '-select_streams', 'v:0',
                    '-show_entries', 'packet=duration_time',
                    '-of', 'csv=p=0',
                    fpath,
                ],
                timeout=timeout,
            )
        except Exception:
            return -1

        total = 0.0
        count = 0
        for line in out.decode('utf8', 'replace').splitlines():
            value = line.strip().strip(',')
            if not value or value in ('N/A', 'nan', 'NaN'):
                continue
            try:
                total += float(value)
                count += 1
            except ValueError:
                continue
        if count <= 0 or total <= 0:
            return -1
        return total

    @classmethod
    def run_ffprobe_livestream(cls, url, header=None):
        if header is None:
            header = cls.header
        out = subprocess.check_output([
            cls.ffprobe(),
            '-headers', ''.join('%s: %s\r\n' % x for x in header.items()),
            '-i', url,
            '-select_streams', 'v:0', 
            '-print_format','json',
            '-show_format','-show_streams',
            '-v','quiet'
            ],
            timeout=15,
        )
        out = out.decode('utf8')
        res = json.loads(out)
        return res

    @classmethod
    def get_livestream_info(cls,url,header=None) -> dict:
        res = cls.run_ffprobe_livestream(url,header)
        return res['streams'][0]
        
    @classmethod
    def get_resolution(cls, url:str, header=None) -> tuple:
        try:
            if url.startswith('http'):
                res = cls.run_ffprobe_livestream(url, header)
            else:
                res = cls.run_ffprobe(url)
            resolution = res['streams'][0]['width'],res['streams'][0]['height']
            return resolution
        except Exception:                                        # noqa: BLE001
            return 0,0

    #: 帧率合理性上限（fps）。超过即视为「声明值不可信」。
    #:
    #: 为什么是 240：DMR 实际处理的是直播回放（抖音/B站/YouTube），
    #: 现实最高也就 120fps（高刷手游推流），240 已给了两倍余量；
    #: 电影级高帧率实验片（120fps）也在范围内。宁可放过极少数真·超高帧，
    #: 也不能再让 2000fps 这种 SPS 垃圾值进入编码器 —— 后者必然导致 QSV
    #: 拒绝编码 + 白等两轮 60 秒 + 降级软编，代价远大于误判风险。
    FPS_SANE_MAX = 240.0

    #: 帧率合理性下限（fps）。低于此值视为声明值异常（静止画面/损坏流）。
    FPS_SANE_MIN = 0.1

    @classmethod
    def _parse_rate(cls, rate) -> float:
        """把 ``"30000/1001"`` / ``"22"`` 这类帧率字符串解析成 float，失败返回 0。

        单独抽出来是为了让「取值」与「判定合理性」两件事解耦：
        ``get_fps`` 需要对每个候选值都先解析、再判合理性。
        """
        if not rate:
            return 0.0
        text = str(rate).strip()
        if text in ('0/0', '0', 'N/A', ''):
            return 0.0
        num, _, den = text.partition('/')
        den = den or '1'
        try:
            num_f = float(num)
            den_f = float(den)
        except (TypeError, ValueError):
            return 0.0
        if den_f == 0:
            return 0.0
        fps = num_f / den_f
        # nan / inf 也要挡掉：ffprobe 偶尔会给出 inf 这种垃圾值
        if not math.isfinite(fps) or fps <= 0:
            return 0.0
        return fps

    @classmethod
    def _is_sane_fps(cls, fps: float) -> bool:
        """帧率是否落在可信区间内。"""
        return bool(fps) and cls.FPS_SANE_MIN <= fps <= cls.FPS_SANE_MAX

    @classmethod
    def get_fps(cls, url:str, header=None, fallback:float=0.0, strict:bool=False) -> float:
        """获取视频帧率（浮点数）。

        取值策略（2026-12-09 重写，原实现「无条件优先 r_frame_rate」有缺陷）：

            ``r_frame_rate`` 是**容器/码流里声明**的基础帧率，``avg_frame_rate``
            是**按实际帧数/时长算出**的平均帧率。大多数文件两者一致，用前者更准
            （VFR 文件上 avg 会被时长摊薄）。但抖音的 TS 分段存在一种坏情况：
            流里没有逐包时长，ffmpeg 扫完就丢掉按时间戳量出来的真实帧率，
            改用 SPS 里声明的 ``time_scale/num_units_in_tick = 2000/1``，
            而同一份 SPS 又写着 ``fixed_frame_rate_flag=0``（变帧率）——
            也就是说 2000 这个值**本身就没有意义**。

            原实现无条件先取 ``r_frame_rate``，于是把这个 2000 原样返回。
            后果有两处（都已在生产复现）：
              1. ``-build_gop_args`` 算出 ``-g 8000``，24fps 下等于 333 秒一个
                 关键帧，成品拖动进度条极难定位（实测 12-07 鱼子那一条）；
              2. 「补 -r 修帧率」那条兜底逻辑，用 ``get_fps`` 取修正值 ——
                 正是那个坏的 2000，于是 ``-r 2000`` 必然再次被 QSV 拒绝，
                 白等两轮 60 秒后降级软件编码（历史 21 次触发，全部如此）。

            现在的策略：**先取合理的那个**。
              * ``r_frame_rate`` 合理 → 用它（保持原有精度优势）；
              * 否则 ``avg_frame_rate`` 合理 → 用它；
              * 两个都不合理 → 返回 ``fallback``，并把原始值打进 debug 日志，
                便于事后定位是哪个文件出的问题。

        :param strict: 为 ``True`` 时**不接受任何超出可信区间**的值，
            也不回退到 ``fallback``（直接返回 0）。用于「拿它当修正值去补 -r」
            这种容错要求极高的场景 —— 此时宁可走软编，也不能给编码器喂垃圾值。
        :returns: 帧率；拿不到可信值时返回 ``fallback``（``strict`` 下强制 0）。
        """
        raw_r = raw_avg = None
        try:
            if str(url).startswith('http'):
                res = cls.run_ffprobe_livestream(url, header)
            else:
                res = cls.run_ffprobe(url)
            stream = res['streams'][0]
            raw_r = stream.get('r_frame_rate')
            raw_avg = stream.get('avg_frame_rate')

            fps_r = cls._parse_rate(raw_r)
            fps_avg = cls._parse_rate(raw_avg)

            if cls._is_sane_fps(fps_r):
                return fps_r
            if cls._is_sane_fps(fps_avg):
                # 只有 r 不可信时才用 avg：avg 在 VFR 上会被时长摊薄，
                # 正常情况下仍然优先用 r。
                return fps_avg

            # 两个都不可信或读不到。
            # 注意用 debug 而不是 warning：这个函数在**每个分段渲染前**都会被
            # 调至少一次（GOP 计算 + 补 -r 兜底），用 warning 会把日志刷爆。
            reason = (f'r_frame_rate={raw_r!r} avg_frame_rate={raw_avg!r}'
                      f'（均不在 {cls.FPS_SANE_MIN:g}~{cls.FPS_SANE_MAX:g} 可信区间内）')
            logger.debug(f'无法从 {url} 取得可信帧率：{reason}')
        except Exception as e:                                   # noqa: BLE001
            # 同上：探测失败是常态（文件被清理、网络盘抖动），不该刷 warning
            logger.debug(f'读取 {url} 帧率失败: {type(e).__name__}: {e}')

        if strict:
            return 0.0
        return fallback