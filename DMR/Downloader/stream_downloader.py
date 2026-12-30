import logging
import os
import queue
import threading
import time
import re
import glob

from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError
from os.path import join,exists,splitext,basename
from datetime import datetime
from DMR.Downloader.Danmaku import DanmakuDownloader
from DMR.Downloader.resguard import BadStreamError, SegmentSwitch
from DMR.LiveAPI import *
from DMR.LiveAPI.BaseAPI import RadioOnlyStreamError
from DMR.state import ArtifactKind, encode_video_info, make_artifact_key
from DMR.utils import *


#: 状态库的进程级引用（P1）。
#:
#: 为什么不走配置：``Downloader``/``StreamDownloadTask`` 的配置来自
#: ``download_args``，属于**用户可写的任务配置**；把运行时对象塞进去会污染配置命名
#: 空间、也会让它被意外序列化。这里用模块级引用，由 ``DanmakuRepo.start()``
#: 在启动时设置一次。下载器仍可通过 ``state_repo`` 参数显式覆盖（便于单测）。
_STATE_REPO = None


def set_state_repo(repo) -> None:
    """设置下载器使用的状态库（由 ``DanmakuRepo`` 启动时调用）。"""
    global _STATE_REPO
    _STATE_REPO = repo


class StreamDownloadTask():
    def __init__(self, 
                 url, 
                 output_dir, 
                 send_queue:queue.Queue, 
                 segment:int, 
                 output_name=None, 
                 taskname=None, 
                 danmaku=True, 
                 video=True, 
                 stop_wait_time=0, 
                 output_format='flv', 
                 stream_option=None, 
                 advanced_video_args:dict=None,
                 advanced_dm_args:dict=None,
                 engine='ffmpeg', 
                 debug=False, 
                 state_repo=None,
                 **kwargs
        ) -> None:
        self.taskname = taskname
        self.url = url
        self.plat, self.rid = split_url(url)
        self.liveapi = LiveAPI(url)
        self.output_dir = output_dir or './' + self.taskname
        self.output_format = output_format
        self.output_name = output_name
        self.send_queue = send_queue
        self.logger = logging.getLogger(__name__)
        self.kwargs = kwargs
        self.debug = debug
        # 状态持久化（P1）：登记录制场次与已完成的产物分段，
        # 使进程重启后仍能知道"录过哪些分段、它们在磁盘上的位置"。
        self.state_repo = state_repo if state_repo is not None else _STATE_REPO
        # 房间信息在 start_once() 里才取到，而 _register_session() 会读取这两个属性。
        # 必须先给出默认值，否则 start_helper() 里的登记会抛 AttributeError
        # （真机 dryrun 已复现：场次登记失败 → 后续产物写入触发外键约束错误）。
        self.room_info = None
        self.streamer_info = None
        self.segment = segment
        self.danmaku = danmaku
        self.video = video
        self.stream_option = stream_option
        self.stop_wait_time = stop_wait_time
        self.engine = engine or 'auto'
        self.advanced_video_args = advanced_video_args if advanced_video_args else {}
        self.advanced_dm_args = advanced_dm_args if advanced_dm_args else {}
        self.stoped = True

        # if self.engine not in ['ffmpeg', 'streamlink', 'streamgears', 'pyrequests', 'auto']:
        #     raise NotImplementedError(f'No Downloader Named {self.engine}.')

        os.makedirs(self.output_dir,exist_ok=True)
    
    def _pipeSend(self, event, msg, target=None, dtype=None, data=None, **kwargs):
        if self.send_queue:
            target = target if target else f'replay/{self.taskname}'
            msg = PipeMessage(
                source='downloader',
                target=target,
                event=event,
                msg=msg,
                dtype=dtype,
                data=data,
                **kwargs,
            )
            self.send_queue.put(msg)

    def stable_callback(self, time_error):
        if hasattr(self, 'dmw') and self.dmw:
            self.dmw.time_fix(time_error)

    # ------------------------------------------------------------------ 状态持久化
    #
    # 目标：进程重启后仍能知道"录过哪些分段、文件在哪、哪些需要收尾"。
    #
    # 覆盖范围说明（重要）：
    #   下载引擎（ffmpeg / streamgears / streamlink / pyrequests）**直接写最终文件**，
    #   不经过 .part 中间名。因此这里登记的是**已完成**的分段（segment_callback 触发
    #   时文件已封闭）。录制中途被强杀时，正在写入的那个文件不会被登记 —— 它没有
    #   DB 记录，因此（按"不收养"原则）不会进入后续的文件处理流程，需要人工处理。
    #   要覆盖这一情形需要让各引擎改写 .part 命名，属于独立改动。

    def _register_session(self) -> None:
        """登记本场直播；保存主播/房间元信息，供后续恢复与上传使用。"""
        if self.state_repo is None:
            return
        try:
            room_info = self.room_info or {}
            streamer = self.streamer_info
            self.state_repo.create_session(
                self.sess_id,
                self.taskname,
                group_id=self.kwargs.get('group_id'),
                platform=self.plat,
                room_id=self.rid,
                room_url=self.url,
                streamer_name=getattr(streamer, 'name', None) if streamer else None,
                streamer_uid=getattr(streamer, 'uid', None) if streamer else None,
                title=room_info.get('title'),
            )
            self.logger.debug(f'已登记录制场次 {self.sess_id}（{self.taskname}）。')
        except Exception as e:
            # 状态登记失败不应影响录制本身
            self.logger.warning(f'登记录制场次失败：{e}')

    def _record_segment(self, video_info:VideoInfo) -> None:
        """登记一个已完成的分段。

        弹幕文件（``.ass``）作为该分段视频的**附属字段**记录，而不是独立产物：
        它单独存在没有意义（无法独立上传/清理）。该字段的值由
        ``segment_callback`` 取 ``dmw.split()`` 返回的**实际落盘路径**给出。

        ``video_info`` 整个存进载荷：重启对账后需要**重建**这个产物并重新驱动
        渲染/上传，而输出文件名与视频标题都依赖录制当时的元信息（主播、标题、
        时间），只存路径重建不出来。
        """
        if self.state_repo is None:
            return
        try:
            _bad_reason = getattr(video_info, 'unrecoverable_reason', None)
            _state = 'skipped' if _bad_reason else 'recorded'
            _extra = {'last_error': _bad_reason} if _bad_reason else {}
            self.state_repo.upsert_artifact(
                artifact_id=make_artifact_key(self.sess_id, ArtifactKind.SOURCE,
                                              video_info.segment_id),
                session_id=self.sess_id,
                segment_idx=video_info.segment_id,
                kind=ArtifactKind.SOURCE,
                state=_state,
                path=video_info.path,
                danmaku_path=video_info.dm_file_id,
                size=video_info.size,
                duration=video_info.duration,
                resolution=video_info.resolution,
                video_info=encode_video_info(video_info),
                **_extra,
            )
            self.state_repo.touch_session(self.sess_id)
            self.logger.debug(f'已登记分段 {video_info.segment_id}：{video_info.path}')
        except Exception as e:
            self.logger.warning(f'登记分段 {getattr(video_info, "path", None)} 失败：{e}')

    def inprogress_callback(self, filename:str) -> None:
        """下载引擎开始写入一个新文件时的回调（由引擎调用）。

        为什么需要引擎上报、而不是扫目录：引擎明确知道自己在写哪个文件；而**扫描
        目录无法区分"刚封闭、尚未改名的分段"与"正在写入的下一个分段"** —— 测试里
        刚完成的文件仍带 ``[正在录制]`` 前缀，会被误判为进行中（这是实现中真实踩到
        的坑）。因此这里由引擎给出精确信号。

        为什么这件事重要：所有引擎都**直接写最终文件名**、且只在文件封闭后才通过
        ``segment_callback`` 上报。若不登记"进行中"的文件，进程在录制中途被杀时，
        那个已经写了大半的文件就没有任何 DB 记录，会成为无人认领的残file。
        登记为 ``RECORDING`` 之后，重启对账会把它转为 ``INTERRUPTED`` 并按
        ``recovery.on_interrupted_file`` 处置（ask / keep / discard）。
        """
        if self.state_repo is None:
            return
        # 序号与 segment_id 保持一致（调用方在下一个分段开始时已推进 segment_id）。
        # 二者必须同源：否则"进行中"记录会覆盖已完成的同名记录（真实踩到的坑）。
        next_id = getattr(self, 'segment_id', None) or 1
        try:
            self.state_repo.upsert_artifact(
                artifact_id=make_artifact_key(self.sess_id, ArtifactKind.SOURCE,
                                              next_id),
                session_id=self.sess_id,
                segment_idx=next_id,
                kind=ArtifactKind.SOURCE,
                # 引擎直接写最终名，因此 path 与 part_path 相同；
                # 对账据此知道"文件在、但可能没写完"。
                state='recording',
                path=filename,
                part_path=filename,
            )
            self.logger.debug(f'已登记进行中的分段 {next_id}：{filename}')
        except OSError as e:
            self.logger.debug(f'登记进行中的录制文件失败：{e}')
        except (AttributeError, TypeError, KeyError, ValueError) as e:
            # 可预期的错误不应影响录制，但必须记 warning（不可静默）
            self.logger.warning(f'登记进行中的录制文件失败：{e}')
        # 不捕获 NameError / ImportError 等编程错误 —— 它们必须暴露出来。
        # （早期版本在"扫目录"实现里用了宽泛的 except，把 unbound name 这类
        #   NameError 吞掉，导致功能静默失效且难以定位。）

    def _start_resolution_probe(self) -> None:
        """后台从**本地分段文件**补探真实分辨率，修正 self.width/height。

        ⚠️ 为什么不用 ffprobe 探测直播流地址（原做法）：
            1. 风控 —— 那会对抖音 CDN 额外开一条连接，而 streamgears 马上
               也要连同一个流。抖音接口本身已有风控（日志里 6430 次
               "取不到 data"），没必要多一条可疑连接。
            2. 可靠性 —— 直播流探测容易失败（刚开播 CDN 未吐可解码帧、
               15 秒超时不够、二次连接被限流），失败还被 bare except 吞掉，
               只能静默兜底。历史日志里 20 天出现过一次。

        本地文件探测几乎不会失败，也不需要任何网络连接。
        时序上完全来得及：弹幕渲染发生在分段落盘之后。
        """
        import threading

        # ⚠️ 2026-10-18 调整：
        #   · 超时 3 分钟 → 5 分钟（实测有主播开播后前几分钟写入极慢，
        #     3 分钟内文件到不了 200KB，导致日志频繁出现"未能在3分钟内探测到"）
        #   · 候选文件只挑**视频后缀** —— 原实现用 taskname-* 通配，
        #     会把 .ass 弹幕文件也当成候选；弹幕文件在热门房间几十秒就能
        #     超过 200KB，ffprobe 对它必然失败，等于每轮都在做无用功。
        PROBE_TIMEOUT = 300
        PROBE_MIN_BYTES = 200 * 1024
        VIDEO_EXTS = ('.flv.part', '.flv', '.mkv', '.mp4', '.ts.part', '.ts')

        def _video_candidates():
            # ⚠️ 2026-10-19 修复：glob 里 [ ] 是**字符类**语法，
            #    [正在录制]x-* 会被解释成「匹配 正/在/录/制 中任意一个字符」，
            #    永远匹配不到字面量 [正在录制]x-...。
            #    实测后果：这个分辨率探测从加进来就**从未成功过**，
            #    日志一直打「未能在 N 分钟内探测到分辨率」。
            #    正解：用 glob.escape() 转义（内部会转成 [[] / []]）。
            pat = glob.escape(join(self.output_dir, f'[正在录制]{self.taskname}-')) + '*'
            out = []
            for f in glob.glob(pat):
                if not f.lower().endswith(VIDEO_EXTS):
                    continue
                try:
                    if os.path.getsize(f) > PROBE_MIN_BYTES:
                        out.append(f)
                except OSError:
                    continue
            return sorted(out)

        def _worker():
            deadline = time.time() + PROBE_TIMEOUT
            probed = False
            while time.time() < deadline and not getattr(self, 'stoped', False):
                try:
                    cand = _video_candidates()
                    if cand:
                        # 注意：get_resolution 没有 fallback 参数，失败时返回 (0, 0)
                        w, h = FFprobe.get_resolution(cand[-1])
                        if w and h:
                            if (w, h) != (self.width, self.height):
                                self.logger.info(
                                    f'{self.taskname}: 从本地分段探测到真实分辨率 '
                                    f'{w}x{h}（原用 {self.width}x{self.height}），已修正。')
                                self.width, self.height = w, h
                            else:
                                self.logger.debug(
                                    f'{self.taskname}: 分辨率确认 {w}x{h}。')
                            probed = True
                            break
                except Exception as e:
                    self.logger.debug(f'分辨率探测跳过: {e}')
                time.sleep(3)
            if not probed:
                self.logger.debug(
                    f'{self.taskname}: 未能在 {PROBE_TIMEOUT // 60} 分钟内从本地分段'
                    f'探测到分辨率，继续使用 {self.width}x{self.height}（仅影响弹幕渲染尺寸）。')

        threading.Thread(target=_worker, name='resolution-probe',
                         daemon=True).start()

    def _on_live_end(self) -> None:
        """标记场次结束，使对账可以在产物全部终态后回收该场次。"""
        if self.state_repo is None:
            return
        try:
            self.state_repo.end_session(self.sess_id)
        except Exception as e:
            self.logger.warning(f'标记场次结束失败：{e}')

    def segment_callback(self, filename:str):
        if self.room_info is None or not exists(filename):
            self.logger.debug(f'No video file {filename}')
            return 

        duration = datetime.now().timestamp()-self.segment_start_time.timestamp()
        # 如果视频时长小于60秒，尝试使用ffprobe获取视频时长
        if duration < 60:
            duration = max(duration, FFprobe.get_duration(filename))
        
        video_info = VideoInfo(
            file_id=uuid(),
            dtype='src_video',
            path=filename,
            group_id=self.sess_id,
            segment_id=self.segment_id,
            size=os.path.getsize(filename),
            ctime=self.segment_start_time,
            duration=duration,
            resolution=(self.width, self.height),
            title=self.room_info['title'],
            streamer=self.streamer_info,
            taskname=self.taskname,
        )

        max_fn_length = self.advanced_video_args.get('max_fn_length', 80)
        raw_filename = replace_keywords(self.output_name, video_info, replace_invalid=True)[:max_fn_length]

        newfile = join(self.output_dir, raw_filename+'.'+self.output_format)
        _file = rename_safe(filename, newfile)
        if _file:
            newfile = _file
            self.logger.debug(f'Rename video file {filename} to {newfile}.')
        else:
            newfile = filename
            self.logger.error(f'视频 {newfile} 分段失败，将使用默认名称 {filename}.')
            
        if self.danmaku:
            newdmfile = splitext(newfile)[0]+'.'+self.kwargs.get('dm_format', 'ass')
            # ``dmw.split(newdmfile)`` 会把**当前这一段自己的**弹幕文件改名为 ``newdmfile``
            # （该段的起止与视频分段是同一段），随后才为**下一段**新建一个
            # ``[正在录制]...Part%03d.ass``。也就是说：被改名的不是"上一段"，登记的
            # 也不是"下一段" —— 分段序号与弹幕文件是**配对**的。
            # 依据：``DanmakuDownloader.split()``（先 open 新文件、再 rename ``old_dm_file``），
            # 且录直播时 ``self_segment=False``、不存在内部 monitor 线程，改名只发生在这里。
            #
            # 因此 ``dm_file_id`` 必须记**该段自己的**弹幕文件，而且要用 split 返回的
            # **实际落盘路径**：改名失败时（例如目标名已存在）弹幕会留在
            # ``[正在录制]`` 原名下，此时若仍记 ``newdmfile`` 就会指向其他段落的文件
            # 或一个不存在的路径，渲染（``dmrender`` 会回落到 ``video.dm_file_id``）
            # 与对账都会出错。
            dm_file = None
            try:
                dm_file = self.dmw.split(newdmfile)
            except Exception as e:
                self.logger.warning(f'弹幕分段失败，本轮不登记弹幕文件：{e}')
            newdmfile = dm_file or None
        else:
            newdmfile = None
        
        video_info.path = newfile
        video_info.dm_file_id = newdmfile
        if self.advanced_video_args.get('group_id'):
            group_id = str(self.advanced_video_args['group_id'])
            group_id = replace_keywords(group_id, video_info)
            video_info.upload_group_id = group_id

        min_video_size = self.advanced_video_args.get('min_video_size')
        min_video_duration = self.advanced_video_args.get('min_video_duration')
        # ⚠️ 2026-11-29：size/duration 可能是 None（容器没写时长、探测失败），
        #    原来直接比大小会 TypeError，整个录制线程被打断。
        _size = video_info.size or 0
        _dur = video_info.duration or 0
        _too_small = bool(min_video_size and _size < float(min_video_size) * 1024 * 1024)
        _too_short = bool(min_video_duration and _dur < float(min_video_duration))
        if _too_small or _too_short:
            self.logger.info(f'视频 {video_info.path} 过小, 设置 {min_video_size}MB {min_video_duration}s,'
                             f'实际 {_size/1024/1024:.2f}MB {_dur}s')
            if exists(video_info.path):
                os.remove(video_info.path)
            if video_info.dm_file_id and exists(video_info.dm_file_id):
                os.remove(video_info.dm_file_id)
            # 文件已经删了，状态库里那条"进行中"记录必须一起清掉：
            # 留着它会指向一个不存在的文件，重启对账时被转成 interrupted/missing，
            # 每轮都刷一条告警，而且它还占着这个 segment_id。
            # （segment_id 这里**不推进**：下一段仍复用同一序号。）
            if self.state_repo is not None:
                try:
                    self.state_repo.delete_artifact(make_artifact_key(
                        self.sess_id, ArtifactKind.SOURCE, video_info.segment_id))
                except Exception as e:                           # noqa: BLE001
                    self.logger.debug(f'清理过小分段的记录失败：{e}')
            self.segment_start_time = datetime.now()
            return

        _dl = getattr(self, 'downloader', None)
        _bad_reason = getattr(_dl, 'last_bad_stream_reason', '') if _dl is not None else ''
        if _dl is not None and _bad_reason:
            _dl.last_bad_stream_reason = ''
        if _bad_reason and newfile and exists(newfile):
            try:
                from DMR.utils.mediahealth import (
                    describe as _describe_health,
                    is_bad_full as _is_bad_full,
                    probe_full_decode_errors as _probe_full,
                )
                _ffmpeg_exe = (
                    getattr(_dl, 'ffmpeg', None)
                    or getattr(getattr(_dl, 'guard', None), 'ffmpeg', None)
                )
                if _ffmpeg_exe:
                    _full = _probe_full(_ffmpeg_exe, newfile, timeout=120)
                    if not _full.get('error') and _is_bad_full(_full):
                        _detail = _describe_health(_full)
                        video_info.unrecoverable_reason = f'坏流二次复核确认（{_detail}）'
                        self.logger.warning(
                            f'{self.taskname}: {basename(str(newfile))} 二次复核确认为不可恢复坏流'
                            f'（{_detail}），跳过渲染并转入延迟清理。'
                        )
                    else:
                        self.logger.info(
                            f'{self.taskname}: {basename(str(newfile))} 录制期曾报坏流，'
                            f'但整片顺序复核未超阈值（{_describe_health(_full)}），交由渲染端常规体检兜底。'
                        )
                else:
                    self.logger.info(
                        f'{self.taskname}: 未找到 ffmpeg 执行路径，跳过录制期坏流二次复核，交由渲染端兜底。'
                    )
            except Exception as _e:                              # noqa: BLE001
                self.logger.warning(f'{self.taskname}: 坏流二次复核异常（交由渲染端兜底）: {_e}')

        self._pipeSend(event='livesegment', msg=f'视频分段 {basename(str(newfile))} 录制完成.', target=f'replay/{self.taskname}', dtype='VideoInfo', data=video_info)
        # 登记到状态库：文件已封闭，可以安全记录
        self._record_segment(video_info)
        if not getattr(self, 'stoped', False) and getattr(self, 'loop', True):
            new_room_info = retry_safe(self.liveapi.GetRoomInfo)
            if new_room_info:
                self.room_info = new_room_info
        self.segment_start_time = datetime.now()
        self.segment_id += 1

    def _fetch_stream_url(self):
        """取直播流地址。

        若 start_helper 已预取（抖音专用：为了在发 livestart 之前就识别出
        radio 语音线路），直接复用预取结果，不再重复请求接口。
        抖音只有 radio 线路时抛 ``RadioOnlyStreamError``。
        """
        if '_prefetched_stream_url' in self.__dict__:
            return self.__dict__.pop('_prefetched_stream_url')
        return self.liveapi.GetStreamURL(**self.stream_option)

    def start_once(self):
        self.stoped = False
        
        # init segment info
        self.room_info = retry_safe(self.liveapi.GetRoomInfo)
        self.streamer_info = retry_safe(self.liveapi.GetStreamerInfo)
        if not(self.room_info and self.streamer_info):
            raise RuntimeError(f'{self.taskname}: 获取主播信息出现错误.')
        
        # 登记录制场次（含主播/房间元信息）。必须放在这里而不是 start_helper()：
        # 房间信息此时才拿到，而登记需要写入这些元信息。
        # 幂等 —— 同一个 sess_id 在一次 start/stop 循环中只登记一次。
        if getattr(self, '_registered_sess_id', None) != self.sess_id:
            self._register_session()
            self._registered_sess_id = self.sess_id

        self.segment_start_time = datetime.now()
        os.makedirs(self.output_dir,exist_ok=True)
        
        stream_url = self._fetch_stream_url()
        stream_request_header = self.liveapi.GetStreamHeader()

        # 抖音接口在风控/限流/房间状态异常时返回的结构里没有 stream_url，
        # GetStreamURL() 会返回 None。原来这里直接往下走，会在下面
        # `'.m3u8' in stream_url` 处抛 TypeError: argument of type 'NoneType' is not iterable，
        # 报错信息毫无指向性（历史日志里出现过 26 次，每次都白丢一段录制）。
        # 这里提前判断，抛出能看懂的错误，交给上层的重连退避逻辑处理。
        if not stream_url:
            raise RuntimeError(f'{self.taskname}: 获取直播流地址失败（GetStreamURL 返回 {stream_url!r}），'
                               f'通常是平台风控/限流或直播间状态异常，稍后会自动重试。')

        width, height = 0, 0
        # ── 分辨率获取 ──────────────────────────────────────────────
        # ⚠️ 2026-10-16 改：不再用 ffprobe 去探测**直播流地址**。
        #
        # 原来的做法（FFprobe.get_resolution(stream_url, header)）有两个问题：
        #   1. 【风控】它会对抖音 CDN 额外开一条连接。抖音接口本身就有风控
        #      （日志里 6430 次"取不到 data"），多一条连接只是徒增可疑信号。
        #      而 streamgears 马上也要连同一个流 —— 等于同一份内容连两次。
        #   2. 【可靠性】直播流探测容易失败（刚开播 CDN 还没吐可解码帧、
        #      15 秒超时不够、二次连接被限流），失败就被 bare except 吞掉，
        #      只能静默兜底成 1920x1080。历史日志里 20 天出现过。
        #
        # 新做法：先按默认值继续，**录制开始后从本地分段文件**补探一次
        # （见 _probe_resolution_from_segment）。本地文件探测几乎不会失败，
        # 也不需要额外网络连接。时序上完全来得及 —— 弹幕渲染发生在分段
        # 落盘**之后**，届时 self.width/height 已被修正。
        default_resolution = self.advanced_video_args.get(
            'default_resolution', (1920, 1080))
        width, height = default_resolution
        self._resolution_probing = True

        # 斗鱼和虎牙的直播地址只能用一次，所以要重新获取
        if self.plat == 'douyu' or self.plat == 'huya':
            stream_url = self.liveapi.GetStreamURL(**self.stream_option)

        this_engine = self.engine
        if this_engine == 'auto':
            stream_url_str = str(stream_url)
            # B站规则：带有bluray的hls流使用pyrequests，普通的hls流使用ffmpeg，flv流使用streamgears
            if self.plat == 'bilibili':
                if re.search(r'live_\d+_[a-zA-Z_]{0,10}\d+_[a-zA-Z]{1,10}', stream_url_str)\
                    and '.m3u8' in stream_url_str:
                    this_engine = 'ffmpeg'          # pyrequests强制原画可用率不高，改回ffmpeg
                elif '.m3u8' in stream_url_str:
                    this_engine = 'ffmpeg'
                else:
                    this_engine = 'streamgears'
            # # 虎牙必须使用ffmpeg (https://github.com/SmallPeaches/DanmakuRender/issues/386)
            # elif self.plat == 'huya':
            #     this_engine = 'ffmpeg'
            # 其他原生支持的平台hls流使用ffmpeg，flv流使用streamgears
            elif self.plat in ['huya', 'douyu', 'douyin', 'cc']:
                if '.m3u8' in stream_url_str:
                    this_engine = 'ffmpeg'
                else:
                    this_engine = 'streamgears'
            # streamlink支持的平台使用streamlink
            else:
                this_engine = 'streamlink'

        if this_engine == 'ffmpeg':
            from .ffmpeg import FFmpegDownloader
            downloader_class = FFmpegDownloader
        elif this_engine == 'streamgears':
            from .streamgears import StreamgearsDownloader
            downloader_class = StreamgearsDownloader
        elif this_engine == 'streamlink':
            from .streamlink import StreamlinkDownloader
            downloader_class = StreamlinkDownloader
        elif this_engine == 'pyrequests':
            from .pyrequests import PyRequestsDownloader
            downloader_class = PyRequestsDownloader
        else: 
            raise NotImplementedError(f'No Downloader Named {this_engine}.')

        # 上面已按 default_resolution 兜底，这里只做提示（不再是"失败"语气）
        self.width, self.height = width, height
        if getattr(self, '_resolution_probing', False):
            self.logger.info(
                f'{self.taskname}: 先用默认分辨率 {width}x{height} 建立弹幕区域，'
                f'待首个分段落盘后自动修正为真实分辨率。')

        self.downloader = None
        self.dmw = None

        def danmaku_thread():
            description = f'{self.taskname}的录播弹幕文件, {self.url}, Powered by DanmakuRender: https://github.com/SmallPeaches/DanmakuRender.'
            danmu_output = join(self.output_dir, f'[正在录制]{self.taskname}-{time.strftime("%Y%m%d-%H%M%S",time.localtime())}-Part%03d.ass')
            self.dmw = DanmakuDownloader(self.url,
                                     danmu_output,
                                     self.segment,
                                     description=description,
                                     width=self.width,
                                     height=self.height,
                                     advanced_dm_args=self.advanced_dm_args,
                                     **self.kwargs)
            # 2026-11-16 修（审查报告 L-17）：线程从提交到真正跑起来之间可能
            # 已经被 stop_once() 停过（stop 时 dmw 还是 None，stop 不到它）。
            # 这时再 start() 会留下一个没人收的弹幕下载器。
            if self.stoped:
                self.logger.debug(f'{self.taskname}: 已停止，跳过弹幕线程启动。')
                return
            self.dmw.start(self_segment=not self.video)
        
        def video_thread():
            self.downloader = downloader_class(
                stream_url=stream_url,
                header=stream_request_header,
                output_dir=self.output_dir,
                output_format=self.output_format,
                segment=self.segment,
                url=self.url,
                taskname=self.taskname,
                advanced_video_args=self.advanced_video_args,
                segment_callback=self.segment_callback,
                stable_callback=self.stable_callback,
                inprogress_callback=self.inprogress_callback,
                debug=self.debug,
                **self.kwargs
            )
            # 录制开始后，后台从本地分段补探真实分辨率（不碰网络、不碰风控）
            self._start_resolution_probe()
            # 2026-11-16 修（审查报告 L-17）：这里原来无条件 self.downloader.start()。
            # stop_once() 在 downloader 还是 None 的时候停不到它，随后本线程照常
            # 构造并 start()，而各 downloader 的 start 会把**自己的** stoped 置
            # False → 留下一个持续录制、永远没人 stop 的孤儿 ffmpeg。
            if self.stoped:
                self.logger.debug(f'{self.taskname}: 已停止，跳过视频线程启动。')
                return
            self.downloader.start()

        self.executor = ThreadPoolExecutor(max_workers=int(self.danmaku) + int(self.video))
        futures = []
        if self.danmaku:
            futures.append(self.executor.submit(danmaku_thread))
        if self.video:
            futures.append(self.executor.submit(video_thread))
        
        while not self.stoped:
            try:
                for future in as_completed(futures, timeout=60):
                    try:
                        return future.result()
                    except TimeoutError as e:           # 捕获内部的超时，避免死循环
                        raise RuntimeError(f'{self.taskname} 录制异常退出: {e}') from e
            except TimeoutError:
                if self.liveapi.Onair() == False:
                    self.logger.debug('LIVE END.')
                    return

    def _brief_stream_error(self, exc, maxlen: int = 160) -> str:
        """把流中断异常压成一行可读摘要（去掉签名 URL、换行、ANSI 色码）。

        ⚠️ 为什么要单独做：
            异常消息里常带整条带签名的流地址（抖音的几百字符，
            含 sign/expire/volcSecret）。直接打进控制台会刷屏，
            截图/分享日志时还会泄露取流签名。
            排查只需要知道"哪台 CDN 主机 + 什么原因"，所以丢弃 ?query。
        """
        try:
            s = str(exc)
            s = re.sub(r'\x1b\[[0-9;]*m', '', s)          # 去 ANSI 色码
            s = re.sub(r'(https?://[^\s?\'"<>)\]]+)\?[^\s\'"<>)\]]*',
                       r'\1?<签名已省略>', s)              # 丢查询串
            lines = [l.strip() for l in s.split('\n') if l.strip()]
            if not lines:
                return type(exc).__name__
            keys = ('ERROR', 'error', 'Failed', 'failed', 'panic', 'refused',
                    'timeout', 'timed out', 'reset', 'closed', 'Done', 'exit')
            pick = [l for l in lines if any(k in l for k in keys)]
            chosen = pick[-1] if pick else lines[-1]
            chosen = re.sub(r'^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d+)?\s*', '', chosen)
            chosen = re.sub(r'^(INFO|WARN|ERROR|DEBUG|TRACE)\s+', '', chosen)
            if len(chosen) > maxlen:
                chosen = chosen[:maxlen] + '…'
            return chosen
        except Exception:
            return str(exc)[:maxlen]

    def _describe_retry(self, restart_cnt: int, step, max_iv, last_secs: float,
                        is_bad_stream: bool = False) -> str:
        """生成"接下来怎么重试"的一句话（供日志用）。"""
        try:
            if is_bad_stream:
                _step = max(20.0, float(step or 0))
                _max = max(20.0, float(max_iv or 0))
                wait = min(_step * (restart_cnt + 1), _max)
                return f'{wait:.0f} 秒后重连（第 {restart_cnt + 1} 次）'
            if last_secs >= 60:
                return '立即重连'
            wait = min(0 + step * restart_cnt, max_iv)
            return f'{wait:.0f} 秒后重连（第 {restart_cnt + 1} 次）'
        except Exception:
            return '稍后重连'

    def _onair(self):
        """``Onair()`` 的三态包装：True 在播 / False 确认下播 / None 查询失败。

        ⚠️ 2026-11-29：``LiveAPI.Onair()`` 在接口超时/风控时返回 **None**，
        而调用点写的是 ``if not self.liveapi.Onair()`` —— None 与 False 被当成
        同一件事：直接清零 restart_cnt（跳过退避）、持续累计 stop_waited，
        到点就宣布「直播已结束」并换 sess_id 切场次。抖音返回空 data 时
        （``resp['data'][0]`` 抛 IndexError）一分钟能踩好几次。
        这里重试一次，仍失败返回 None，由调用方按「状态未知」处理。
        """
        for attempt in range(2):
            try:
                value = self.liveapi.Onair()
            except Exception as e:                               # noqa: BLE001
                self.logger.debug(f'{self.taskname}: Onair 查询抛异常：{e}')
                value = None
            if value is not None:
                return bool(value)
            if attempt == 0:
                time.sleep(2)
        return None

    def start_helper(self):
        self.loop = True
        stop_waited = 0  # 已经等待的时间（下播但是还没停止）
        stop_wait_time = self.stop_wait_time*60    # 设定的等待时间
        live_end = False
        restart_cnt = 0     # 出错重启次数
        restart_interval = self.advanced_video_args.get('restart_interval', (0, 10, 60))  # 重启间隔时间
        # ⚠️ 2026-11-29：原来只认"单个数字"，元组/列表一律被硬编码成 (0, 10, 60)。
        #    文档里写的是 (最小, 步长, 最大)，用户照文档配了也不生效。
        if isinstance(restart_interval, (int, float)):
            restart_interval_min = restart_interval_step = restart_interval_max = restart_interval
        elif isinstance(restart_interval, (list, tuple)) and len(restart_interval) == 3:
            try:
                restart_interval_min, restart_interval_step, restart_interval_max = (
                    float(x) for x in restart_interval)
            except (TypeError, ValueError):
                restart_interval_min, restart_interval_step, restart_interval_max = 0, 10, 60
        else:
            restart_interval_min, restart_interval_step, restart_interval_max = 0, 10, 60
        start_check_interval = self.advanced_video_args.get('start_check_interval', 60)  # 开播检测时间
        stop_check_interval = self.advanced_video_args.get('stop_check_interval', 30)   # 下播检测间隔
        
        self.sess_id = uuid(8)
        self.segment_id = 1
        _oa = self._onair()
        if _oa is False:
            self._pipeSend('liveend', '直播已结束', )
            live_end = True
            time.sleep(start_check_interval)
        elif _oa is None:
            # 状态未知时**不宣布下播**（否则启动瞬间的接口抖动会被记成一场空场次）
            self.logger.warning(f'{self.taskname}: 开播状态查询失败，稍后重试。')
            time.sleep(start_check_interval)

        _attempt_started = 0.0      # 本轮尝试的开始时间（用于智能退避）
        _disk_warned = False        # 磁盘告急的提示是否已经打过（避免刷屏）
        _radio_skipping = False     # 是否正因「只有 radio 语音线路」而跳过录制
        while self.loop:
            _oa = self._onair()
            if _oa is None:
                # 查询失败 ≠ 下播：不重置退避、不累计 stop_waited、不切场次，
                # 只是等下一轮再问。真正的下播下一轮就会确认（False）。
                import random
                _base_wait = start_check_interval if live_end else stop_check_interval
                _wait = max(1.0, _base_wait * random.uniform(0.85, 1.15)) if _base_wait > 1 else _base_wait
                time.sleep(_wait)
                continue
            if not _oa:
                import random
                restart_cnt = 0
                if live_end:
                    _wait = max(1.0, start_check_interval * random.uniform(0.85, 1.15)) if start_check_interval > 1 else start_check_interval
                    time.sleep(_wait)
                    stop_waited += start_check_interval
                else:
                    _wait = max(1.0, stop_check_interval * random.uniform(0.85, 1.15)) if stop_check_interval > 1 else stop_check_interval
                    time.sleep(_wait)
                    stop_waited += stop_check_interval
                
                if stop_waited > stop_wait_time and not live_end:
                    live_end = True
                    self._pipeSend('liveend', '直播已结束', data=self.sess_id)
                    self._on_live_end()             # 标记场次结束，供对账回收
                    self.sess_id = uuid(8)          # 每场直播结束后重新分配session id
                    self.segment_id = 1
                continue

            # ── 磁盘水位保护 ──────────────────────────────────────────
            # maintenance 在「清理完仍然低于紧急线」时才会置位，所以这里不是
            # 常规路径。只拦**新一轮**录制，正在录的这个分支根本走不到。
            # 停录会丢内容，但不拦的话 ffmpeg 写失败同样丢内容，还会把状态库搞脏。
            try:
                from DMR.maintenance import is_disk_emergency
                if is_disk_emergency():
                    if not _disk_warned:
                        self._pipeSend('livestart_blocked',
                                       '磁盘空间不足，暂不开始录制（等清理/人工处理）')
                        _disk_warned = True
                    time.sleep(start_check_interval)
                    continue
                _disk_warned = False
            except Exception as _e:
                # maintenance 模块不可用不该拦住录制，但要留下痕迹
                self.logger.debug(f'磁盘检查跳过: {_e}')

            try:
                stop_waited = 0
                live_end = False
                # ── 抖音 radio（语音直播/电台）线路：直接跳过不录（2026-12-20）──
                # 房间切到语音直播后接口只给 radio 线路（256x256 纯白占位视频 +
                # 音频、源站时钟 ~0.78x 实时）。旧逻辑会被 0.8x 慢速熔断掐成
                # 「录 20 秒 → 断 → 重连」死循环，还会产出白底弹幕版。
                # 在发 livestart 之前就判掉：不建场次、不发 liveerror，
                # 每 start_check_interval 秒复查一次，等视频线路回来再录。
                if self.plat == 'douyin':
                    try:
                        self._prefetched_stream_url = self.liveapi.GetStreamURL(**self.stream_option)
                    except RadioOnlyStreamError as _e:
                        if not _radio_skipping:
                            self.logger.info(
                                f'{self.taskname}: {_e} —— 跳过本次，不录制；'
                                f'每 {start_check_interval} 秒复查一次是否有视频线路。')
                            _radio_skipping = True
                        else:
                            self.logger.debug(f'{self.taskname}: 仍只有 radio 语音线路，继续跳过。')
                        time.sleep(start_check_interval)
                        continue
                    if _radio_skipping:
                        self.logger.info(f'{self.taskname}: 视频线路已恢复，开始录制。')
                        _radio_skipping = False
                self._pipeSend('livestart', '直播开始', dtype='str', data=self.sess_id)
                _attempt_started = time.time()
                self.start_once()
                _attempt_secs = time.time() - _attempt_started
                # 「不是 False」= 确认在播或状态未知。状态未知时也按"异常退出"
                # 走上报/重连：刚录过说明流是活的，静默吞掉反而丢一场。
                if self._onair() is not False:
                    raise RuntimeError(f'{self.taskname} 录制异常退出.')
            except KeyboardInterrupt:
                self.stop()
                exit(0)
            except RadioOnlyStreamError as e:
                # 兜底：radio 线路若是在 start_once 里才被识别（例如没走预取），
                # 同样按「跳过」处理，不报错、不进重连退避。
                if not _radio_skipping:
                    self.logger.info(
                        f'{self.taskname}: {e} —— 跳过本次，不录制；'
                        f'每 {start_check_interval} 秒复查一次是否有视频线路。')
                    _radio_skipping = True
                else:
                    self.logger.debug(f'{self.taskname}: 仍只有 radio 语音线路，继续跳过。')
                time.sleep(start_check_interval)
                continue
            except Exception as e:
                _attempt_secs = (time.time() - _attempt_started
                                 if _attempt_started else 0)
                if self._onair() is not False:
                    # ── 主动切段不算故障（2026-11-28）────────────────────
                    # 清晰度换档时守护会结束本段重录。原来它和真故障走同一条
                    # 上报路径，PROGRESS 里显示成"录制过程出错"，日志里还打
                    # "流中断（本次录到 N 秒）"—— 实际上一次都没断。
                    if isinstance(e, SegmentSwitch):
                        self.logger.info(f'{e}')
                        self.stop_once()
                        restart_cnt = 0      # 不是失败，清空退避计数
                        continue
                    # ── 日志降噪（2026-10-16）──────────────────────────
                    # 原来直接 logger.exception(e) 会把整条带签名的流地址
                    # 打进控制台（几百字符），一次断流刷满屏幕。这里：
                    #   · 控制台/事件：脱敏 + 截断的一行摘要
                    #   · 日志文件：保留完整异常（排查仍可看全文）
                    _is_bad_stream = isinstance(e, BadStreamError)
                    _brief = self._brief_stream_error(e)
                    self.logger.warning(
                        f'{self.taskname}: 流中断（本次录到 {_attempt_secs:.0f} 秒），'
                        f'{self._describe_retry(restart_cnt, restart_interval_step, restart_interval_max, _attempt_secs, is_bad_stream=_is_bad_stream)}'
                        f' —— {_brief}')
                    self.logger.debug('完整异常：', exc_info=True)
                    self.stop_once()
                    self._pipeSend('liveerror', f'录制过程出错:{_brief}',
                                   dtype='Exception', data=e)
                    # ── 智能退避（2026-10-16；2026-12-30 补坏流退避）──────
                    # · 坏流（BadStreamError）往往需要 75~90s 才检出，不能按
                    #   ">=60s=健康流"做 0 秒重连，否则会连撞同一台坏 CDN 节点；
                    #   改为 20s → 40s → 60s 递增退避。
                    # · 普通健康流被抖断（>=60s）仍立即重连，快速失败则逐级退避。
                    if _is_bad_stream:
                        _step = max(20.0, float(restart_interval_step or 0))
                        _max = max(20.0, float(restart_interval_max or 0))
                        _wait = min(_step * (restart_cnt + 1), _max)
                        restart_cnt += 1
                    elif _attempt_secs >= 60:
                        _wait = 0
                        restart_cnt = 0      # 健康流：重置计数
                    else:
                        _wait = min(restart_interval_min +
                                    restart_interval_step * restart_cnt,
                                    restart_interval_max)
                        restart_cnt += 1
                    if _wait > 0:
                        time.sleep(_wait)
                    continue
                else:
                    self.logger.debug(e)
            
            self.logger.debug(f'{self.taskname} stop once.')
            self.stop_once()

    def start(self):
        thread = threading.Thread(target=self.start_helper,daemon=True)
        thread.start()
        return thread
    
    def stop(self):
        self.loop = False
        self.stop_once()
        # 主动停止也算场次结束，避免该场次在状态库里永久停留在"进行中"
        if hasattr(self, 'sess_id'):
            self._on_live_end()
        self._pipeSend('livestop', '录制终止', dtype='str', data=self.sess_id if hasattr(self, 'sess_id') else None)

    def stop_once(self):
        self.stoped = True
        # L-17 顺带：downloader / dmw 在 start_once 里被先置 None 再建实例，
        # 原来用 hasattr 判断（属性存在但值是 None）会 AttributeError。
        _dl = getattr(self, 'downloader', None)
        if self.video and _dl is not None:
            try:
                _dl.stop()
            except Exception as e:
                self.logger.exception(e)
        _dmw = getattr(self, 'dmw', None)
        if self.danmaku and _dmw is not None:
            try:
                _dmw.stop()
            except Exception as e:
                self.logger.exception(e)
        try:
            if hasattr(self, 'executor'):
                self.executor.shutdown(wait=False)
        except Exception as e:
            self.logger.exception(e)
