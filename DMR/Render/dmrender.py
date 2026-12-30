import copy
import logging
import os
import platform
import tempfile
import time

from .baserender import BaseRender
from .ffmpeg import RawFFmpegRender
from os.path import exists, splitext
from DMR.utils import *
from DMR.utils.mediahealth import UnrecoverableSourceError
from DMR.utils.mediahealth import describe as describe_health
from DMR.utils.mediahealth import is_bad as health_is_bad
from DMR.utils.mediahealth import is_bad_full as health_is_bad_full
from DMR.utils.mediahealth import probe_decode_errors
from DMR.utils.mediahealth import probe_full_decode_errors

# 渲染前体检：解码开头这么多秒 + 中段这么多秒。只取两段是为了控制成本 ——
# 整段扫一遍要十几分钟，而"明显坏掉"的源在开头几秒就能看出来。
HEALTH_HEAD_SECONDS = 40
HEALTH_MID_SECONDS = 30
HEALTH_TIMEOUT_SECONDS = 180
# 分段取样判坏后的「整片顺序解码复核」超时。46 分钟 1088x1920 实测 ~50 秒，给足余量。
HEALTH_FULL_TIMEOUT_SECONDS = 300

#: 自动 GOP 允许的最长关键帧间隔（秒）。
#:
#: 超过这个值，成品拖动进度条会极难受（每个关键帧之间要重新解码）。
#: 默认配置 ``gop_multiplier=4`` 在 24fps 下约 4 秒，离这个上限很远；
#: 触发它基本只有两种情况：用户把 gop_multiplier 设得离谱，或帧率算错了。
#: 无论是哪种，收敛到一个可用值都比放任 300 秒强。
GOP_MAX_SECONDS = 30.0

class DmRender(BaseRender):
    def __init__(self,
                 hwaccel_args: list,
                 vencoder: str,
                 vencoder_args: list,
                 aencoder: str,
                 aencoder_args: list,
                 output_resize: str,
                 advanced_render_args: dict=None,
                 dmconvert: dict=None,
                 gop_multiplier=None,
                 gop_default_fps: float = 30,
                 ffmpeg: str = None,
                 fallback_vencoder: str = 'libx265',
                 fallback_vencoder_args: list = None,
                 hw_retry: int = 2,
                 hw_retry_delay: float = 60,
                 debug=False,
                 **kwargs
                 ):
        self.hwaccel_args = hwaccel_args if hwaccel_args is not None else []
        self.vencoder = vencoder
        self.vencoder_args = vencoder_args
        self.aencoder = aencoder
        self.aencoder_args = aencoder_args
        self.output_resize = output_resize
        self.advanced_render_args = advanced_render_args if isinstance(advanced_render_args, dict) else {}
        # ⚠️ 2026-11-29：``source_health_check`` 在 default.yml / global.yml 里写在
        #    ``render_args.dmrender`` 的**顶层**，会作为关键字参数落进 **kwargs，
        #    而本类读的是 ``advanced_render_args``（那是 dmrender 下面的另一个子字典）。
        #    结果：开关永远取默认值 True，用户改成 False 也关不掉。
        #    这里只记住顶层值作为兜底，取值时仍以 ``advanced_render_args`` 为准
        #    （保持"运行时改成字典就能生效"的既有行为）。
        self._source_health_check_fallback = bool(kwargs.get('source_health_check', True))
        # XML 弹幕转换参数（见 DMR/Config/default.yml 的 render_args.dmrender.dmconvert）
        self.dmconvert = dmconvert if isinstance(dmconvert, dict) else {}
        # GOP（关键帧间隔）：N 时 GOP = round(源帧率 * N)，即每 N 秒一个关键帧。
        # None/0/False/'off' 时不干预，交给编码器默认；'auto' 等价于 8。
        self.gop_multiplier = self._parse_gop_multiplier(gop_multiplier)
        self.gop_default_fps = float(gop_default_fps or 30)
        # ── 硬件编码失败时的软件编码降级（2026-10-18 新增）──────────────
        # 起因：用户在后台跑双路批量渲染（都占 QSV），DMR 的 hevc_qsv 渲染
        # 在 33:47 报 Invalid FrameType:0 / -1094995529 直接失败，留下残缺产物。
        # 实测：同样的文件在 GPU 空闲时 4 种编码方案全部成功 —— 这是**资源争抢**，
        # 不是素材损坏。
        # 做法：硬件编码器（*_qsv / *_nvenc / *_vaapi / *_amf）渲染失败时，
        # 自动用软件编码器重试一次。正常情况下仍走硬件（快 2 倍+）。
        # 设为 None 或空串可关闭降级。
        self.fallback_vencoder = (fallback_vencoder or '').strip() or None
        if fallback_vencoder_args is None:
            # 实测对比（60 秒片段，同一素材）：
            #   QSV medium gq30      7.0 MB / 958 kbps / 12.7s   ← 当前配置
            #   libx265 veryfast crf28  7.7 MB / 1053 kbps / 22.3s (1.8x)
            #   libx265 medium  crf30   6.4 MB /  879 kbps / 36.4s (2.9x)
            # 取 veryfast+crf28：体积只比硬件大 10%，速度只慢 1.8 倍。
            fallback_vencoder_args = ['-preset', 'veryfast', '-crf', '28', '-tag:v', 'hvc1']
        self.fallback_vencoder_args = list(fallback_vencoder_args)
        # 硬件编码重试（用户要求：尽量硬解硬编，实在不行再软编码）
        self.hw_retry = max(0, int(hw_retry or 0))
        self.hw_retry_delay = max(0.0, float(hw_retry_delay or 0))
        self.ffmpeg = ffmpeg if ffmpeg else ToolsList.get('ffmpeg')
        self.debug = debug

        self.logger = logging.getLogger(__name__)
        self._check_encoder_args()
        self.raw_ffmpeg = RawFFmpegRender(debug=self.debug)

    #: 这些后缀的编码器属于硬件加速，可能因为会话被占用而失败
    _HW_ENCODER_MARKS = ('_qsv', '_nvenc', '_vaapi', '_amf', '_videotoolbox')

    def _is_hw_encoder(self, name: str) -> bool:
        return bool(name) and any(m in str(name).lower() for m in self._HW_ENCODER_MARKS)

    @staticmethod
    def _is_framerate_error(info) -> bool:
        """判断失败原因是不是「源帧率不可用，编码器拒绝启动」。

        硬件编码器（尤其 QSV）拿不到有效帧率时会直接拒绝初始化编码器，
        ffmpeg 的报错是：
            [hevc_qsv] Current frame rate is unsupported
            [hevc_qsv] some encoding parameters are not supported by the QSV runtime
        这类错误**重试无效**（换几次都一样），必须显式给 -r 才能继续用硬件。
        与 GPU 资源争抢要区分开，否则会白白重试 + 降级软件编码。
        """
        text = str(info or '').lower()
        if not text:
            return False
        if 'frame rate is unsupported' in text:
            return True
        # 部分版本只报后一句，配合编码器名再确认一次
        return ('not supported by the qsv runtime' in text
                and 'frame rate' in text)

    @staticmethod
    def _hw_failure_hint(info) -> str:
        """把失败原因翻译成一句人话，避免一律归咎于"GPU 被占用"。"""
        text = str(info or '').lower()
        if DmRender._is_framerate_error(info):
            return ('编码器收到的帧率不是有效值（0/1，或 SPS 里声明的假帧率），'
                    'QSV 直接拒绝初始化；这类错误重试无用，补 -r 才能继续用硬件。')
        if 'not supported by the qsv runtime' in text:
            return '编码参数不被 QSV 接受（帧率/分辨率/像素格式异常）。'
        if 'error while opening encoder' in text:
            return '编码器初始化失败（参数不合法，或显卡驱动状态异常）。'
        return ('GPU 编码会话被其他程序占用'
                '（别的渲染任务、录屏、转码脚本等）。')

    @staticmethod
    def _danmaku_last_timestamp(ass_path) -> float:
        """读 .ass 里最后一条 Dialogue 的时间戳（秒），失败返回 0。

        ⚠️ 为什么用它做时长参考（2026-10-18）：
            抖音的 FLV 流经常有时间戳跳变，导致录制文件的**容器时长被虚报**。
            实测：断尾人类 22:52 的分段实际只有 38 分钟，
            但 ffprobe 的 format.duration 报 13065 秒（217 分钟，虚报 5.7 倍）。
            如果用源容器时长做校验基准，正常的 38 分钟产物会被判成 17.7% 残缺。
            弹幕是按真实时间写的，最后一条 Dialogue 的时间戳 ≈ 分段真实时长，
            对本流水线来说是最可靠的参考。
        """
        if not ass_path:
            return 0.0
        try:
            last = 0.0
            pat = re.compile(r'^Dialogue:[^,]*,'
                             r'(\d+):(\d+):(\d+)\.(\d+)')
            with open(str(ass_path), 'r', encoding='utf-8', errors='replace') as f:
                for line in f:
                    m = pat.match(line)
                    if not m:
                        continue
                    h, mi, sec, cs = (int(m.group(1)), int(m.group(2)),
                                      int(m.group(3)), int(m.group(4)))
                    ts = h * 3600 + mi * 60 + sec + cs / 100.0
                    if ts > last:
                        last = ts
            return last
        except Exception:
            return 0.0

    _QUALITY_ARGS = ('-global_quality', '-qp', '-qscale', '-crf', '-cq', '-qmin', '-qmax')

    def _check_encoder_args(self):
        """校验编码参数是否缺少 :v 流说明符（防 0 字节渲染事故）。

        这些参数不带流说明符时会被 ffmpeg 同时套到音频编码器上；
        libopus/libvorbis 只支持码率模式，遇到质量模式会直接失败，
        导致渲染输出 0 字节文件（2026-10-05 事故）。
        """
        unspecific = []
        for arg in list(self.vencoder_args or []) + list(self.aencoder_args or []):
            name = str(arg).split(':')[0]
            if name in self._QUALITY_ARGS and not str(arg).endswith(':v'):
                unspecific.append(str(arg))
        if unspecific:
            self.logger.warning(
                f'编码参数 {unspecific} 没有指定 :v 流说明符，ffmpeg 会把它同时应用到音频编码器 '
                f'({self.aencoder}) 上。如果音频编码器是 libopus/libvorbis，渲染会直接失败并输出 0 字节文件。'
                f'建议改写成 {[a + ":v" for a in unspecific]}。'
            )

    @staticmethod
    def _parse_gop_multiplier(value):
        if value is None or value is False:
            return None
        if isinstance(value, str):
            value = value.strip().lower()
            if value in ('', 'none', 'off', 'false', 'no', 'null', '~'):
                return None
            if value == 'auto':
                return 8.0
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def _build_gop_args(self, video: str) -> list:
        """按源视频帧率生成 ``-g`` 参数。失败返回空列表（不影响渲染）。

        GOP = ``round(帧率 × gop_multiplier)``，即「每 N 秒一个关键帧」。

        ⚠️ 2026-12-09 修：原来无条件信任 ``FFprobe.get_fps()`` 的返回值。
            抖音 TS 分段的 SPS 会把帧率声明成 2000fps（详见
            ``FFprobe.get_fps`` 的文档），于是算出 ``-g 8000``；24fps 素材
            下等于 **333 秒一个关键帧**，成品每 6 分钟才能定位一次（实测
            12-07 鱼子 21:07 那一段，全片只有 12 个关键帧）。
            ``get_fps`` 已改为只返回可信值（2000 会自动改用 avg_frame_rate），
            这里再加一道 ``GOP_MAX_SECONDS`` 收敛：无论帧率怎么算错，
            关键帧间隔都不会超过 30 秒。
        """
        if not self.gop_multiplier:
            return []
        if any(str(x).rstrip(':v') == '-g' for x in self.vencoder_args):
            self.logger.debug('vencoder_args 中已指定 -g，跳过自动 GOP 设置。')
            return []
        # 这里**不用** strict：帧率完全不可信时，用 gop_default_fps 兜底计算
        # 比"完全不设 -g"更符合用户配置 gop_multiplier 的意图；而 get_fps
        # 现在已能识别 2000fps 这类垃圾值并自动改用 avg_frame_rate，
        # 只有两个候选值**都**不可信时才会走到 fallback。
        fps = FFprobe.get_fps(video, fallback=self.gop_default_fps)
        if fps <= 0:
            fps = self.gop_default_fps
            self.logger.warning(f'获取视频帧率失败，GOP 按默认帧率 {fps:g} 计算。')
        gop = max(1, int(round(fps * self.gop_multiplier)))
        # 双重保险：即使 fps 看起来合理，乘出来的间隔也不该夸张到无法拖动
        max_gop = max(1, int(round(fps * GOP_MAX_SECONDS)))
        if gop > max_gop:
            self.logger.warning(
                f'GOP 计算值 {gop} 帧（≈{gop / fps:.0f} 秒）超过上限 '
                f'{GOP_MAX_SECONDS:g} 秒，已收敛到 {max_gop} 帧。'
                f'请检查 gop_multiplier={self.gop_multiplier:g} 是否配得过大。')
            gop = max_gop
        # GOP 是技术细节，控制台不必看：debug 级别（控制台不显示，日志保留）
        self.logger.debug(f'GOP: 源帧率 {fps:g} x {self.gop_multiplier:g} = {gop} 帧关键帧间隔。')
        return ['-g', str(gop)]

    def _video_resolution(self, video: str) -> tuple:
        """探测视频分辨率，供 XML→ASS 转换使用（ASS 的坐标基准）。"""
        w, h = FFprobe.get_resolution(video)
        if not (w and h):
            self.logger.warning(f'获取视频 {video} 分辨率失败, XML 弹幕转换将使用默认分辨率 1920x1080.')
            w, h = 1920, 1080
        return w, h

    def _prepare_danmaku(self, video: str, danmaku: str) -> tuple:
        """把弹幕准备成 ffmpeg ``subtitles`` 滤镜能吃的格式。

        本程序自己录制的弹幕已经是 ``.ass``，直接返回；外部来源的 ``.xml``
        （B站录播最常见的格式）先转换成 ``.ass``。

        :returns: ``(可渲染的弹幕路径, 需要清理的临时文件路径或 None)``
        """
        if not is_danmaku_xml(danmaku):
            return danmaku, None

        resolution_x, resolution_y = self._video_resolution(video)
        # 配置项与上游库参数名一致（font_name/font_size/displayarea/...），
        # 只把分辨率换成探测到的真实值；未在配置里写的键用 xml2ass 的默认值。
        args = dict(self.dmconvert)
        args['resolution_x'] = args.get('resolution_x') or resolution_x
        args['resolution_y'] = args.get('resolution_y') or resolution_y

        # 写进临时文件而不是 XML 旁边：渲染可能对源目录只读，且避免污染用户文件。
        # 放在输出目录同级优先，便于与产物同盘；失败则退回系统临时目录。
        fd, ass_file = tempfile.mkstemp(
            prefix=f'.{os.path.basename(splitext(danmaku)[0])}.',
            suffix=f'.{DEFAULT_ASS_SUFFIX}',
            dir=self._temp_dir_for(video),
        )
        os.close(fd)          # 只要名字，交给 dmconvert 写入

        self.logger.info(f'检测到 XML 弹幕，正在转换为 ASS: {danmaku}')
        try:
            xml_to_ass(danmaku, ass_file, args=args)
        except Exception:
            self._remove_quietly(ass_file)
            raise
        return ass_file, ass_file

    def _temp_dir_for(self, video: str) -> str:
        """选一个可写的临时目录：优先与视频同目录（同盘、便于排查），否则系统临时目录。"""
        for candidate in (os.path.dirname(os.path.abspath(video)), None):
            try:
                if candidate is None:
                    return tempfile.gettempdir()
                if os.access(candidate, os.W_OK):
                    return candidate
            except OSError:
                continue
        return tempfile.gettempdir()

    # 体检结果缓存：同一次运行里同一个源可能被渲染两次（弹幕版 / 转码），
    # 按 (size, mtime) 命中，避免重复解码。字典本身有上限，防止长期运行膨胀。
    _health_cache = {}

    def _source_health_gate(self, video: str) -> None:
        """渲染前对源做解码体检，明显坏掉的直接判失败。

        为什么要在这里做（2026-11-28）：坏流（整段宏块无效）和花屏源如果放过去，
        要花 20 分钟渲染 + 一次上传，用户下载时才发现打不开/花屏。体检只要十几秒。
        阈值见 ``DMR/utils/mediahealth.py``（正常分段实测 0 次宏块错误，
        vvu 那条坏流 60 秒内 292 次，中间没有灰区）。
        """
        if not self.advanced_render_args.get(
                'source_health_check', self._source_health_check_fallback):
            return
        try:
            st = os.stat(video)
            stamp = (st.st_size, int(st.st_mtime))
        except OSError:
            return
        cached = self._health_cache.get(video)
        if cached and cached[0] == stamp:
            ok, detail = cached[1], cached[2]
        else:
            ok, detail = self._probe_source_health(video)
            if len(self._health_cache) > 200:
                self._health_cache.clear()
            self._health_cache[video] = (stamp, ok, detail)
        if not ok:
            raise UnrecoverableSourceError(f'源视频解码异常，跳过渲染：{detail}（{video}）')

    def _probe_source_health(self, video: str):
        head = probe_decode_errors(self.ffmpeg, video, seconds=HEALTH_HEAD_SECONDS,
                                   timeout=HEALTH_TIMEOUT_SECONDS)
        if head.get('error'):
            self.logger.debug(f'源体检未完成（{video}）：{head["error"]}')
            return True, ''
        if health_is_bad(head):
            return False, f'开头 {HEALTH_HEAD_SECONDS} 秒{describe_health(head)}'

        # 只用来估算中段/末尾 seek 偏移，用缓存的容器时长（~0.07s），
        # 不再在这里跑 15s 的全文件扫包 get_media_duration。
        duration = 0.0
        try:
            duration = FFprobe.get_duration(video) or 0.0
        except Exception:
            duration = 0.0

        # 中段 / 末尾取样（-ss 跳转）。⚠️ 2026-12-23：取样判坏**不能直接判死** ——
        # 时间戳有回跳的 TS（抖音推流抖动/重开播）会让 -ss 落错位置，把好文件误报成
        # "末尾宏块错误 23 次"（城堡为爱守着秘密 19:56：顺序解码全片只有 1.4 秒
        # 21 次错误、0 掩盖）。先记下取样结论，用整片顺序解码复核后再定。
        sample_bad = ''
        if duration > 600:
            mid = probe_decode_errors(self.ffmpeg, video, seconds=HEALTH_MID_SECONDS,
                                      timeout=HEALTH_TIMEOUT_SECONDS,
                                      seek=duration * 0.5)
            if not mid.get('error') and health_is_bad(mid):
                sample_bad = f'中段{describe_health(mid)}'
        # 末尾单独抽一次：断流/重连失败的残片几乎总在分段尾部，
        # 实测鱼子 11-27 23:47 就是这样 —— 开头和中段都干净，尾部有
        # "concealing 2550 DC" 的整帧损坏。
        if not sample_bad and duration > HEALTH_HEAD_SECONDS + HEALTH_MID_SECONDS + 60:
            tail_seek = max(0.0, duration - HEALTH_MID_SECONDS - 10)
            tail = probe_decode_errors(self.ffmpeg, video, seconds=HEALTH_MID_SECONDS,
                                       timeout=HEALTH_TIMEOUT_SECONDS,
                                       seek=tail_seek)
            if not tail.get('error') and health_is_bad(tail):
                sample_bad = f'末尾{describe_health(tail)}'
        if not sample_bad:
            return True, ''

        full = probe_full_decode_errors(self.ffmpeg, video,
                                        timeout=HEALTH_FULL_TIMEOUT_SECONDS)
        if health_is_bad_full(full):
            return False, (f'全片顺序解码{describe_health(full)}'
                           f'（{duration:.0f} 秒；取样：{sample_bad}）')
        if full.get('timed_out'):
            self.logger.warning(
                f'源体检取样报「{sample_bad}」，整片顺序解码复核超时，不据此判死，放行：{video}')
            return True, ''
        if full.get('error'):
            # 复核跑不起来（非超时）：保守处理，仍按取样结论判失败（原行为）
            self.logger.warning(f'源体检整片复核失败（{full["error"]}），仍按取样结论处理：{video}')
            return False, sample_bad
        self.logger.info(
            f'源体检取样报「{sample_bad}」，整片顺序解码复核干净'
            f'（{describe_health(full)}，{duration:.0f} 秒）—— 判为 seek 假阳性，放行渲染：{video}')
        return True, ''

    def _remove_quietly(self, path: str) -> None:
        if not path:
            return
        try:
            os.remove(path)
        except OSError as e:
            self.logger.debug(f'清理临时弹幕文件 {path} 失败: {e}')

    def render_helper(self, video: str, danmaku: str, output: str, to_stdout: bool = False, logfile=None,
                      vencoder: str = None, vencoder_args: list = None,
                      hwaccel_args: list = None):
        """渲染单个视频。

        ``vencoder`` / ``vencoder_args`` / ``hwaccel_args`` 为空时用实例配置；
        软件编码降级时会显式传入替代编码器并清空 ``hwaccel_args``。
        """
        vencoder = vencoder or self.vencoder
        vencoder_args = list(vencoder_args) if vencoder_args is not None else self.vencoder_args

        ffmpeg_args = [self.ffmpeg, '-y']
        ffmpeg_args += self.hwaccel_args if hwaccel_args is None else list(hwaccel_args)

        if self.output_resize:
            if 'x' in str(self.output_resize):
                scale_args = ['-s', self.output_resize]
            else:
                w, h = FFprobe.get_resolution(video)
                if not (h and w):
                    self.logger.warning(f'获取视频 {video} 分辨率失败, 将使用默认分辨率 1920x1080.')
                    w, h = 1920, 1080
                scale = float(self.output_resize)
                w, h = int(w*scale), int(h*scale)
                scale_args = ['-s', f'{w}x{h}']
        else:
            # ── 显式统一到首帧尺寸（2026-11-28）───────────────────────────
            # 原来是 ``-noautoscale``，即"不干预，让编码器按源尺寸来"。这只在
            # **整段尺寸恒定**时成立。抖音流会在中途换清晰度档（实测 24 个分段
            # 里 3 个有，1088x1920 ↔ 720x1280 ↔ 544x768），于是：
            #   · libx264 直接崩：Input picture width (1088) is greater than
            #     stride (768)，整段渲染失败
            #   · hevc_qsv 不报错，自己猜；猜错就把小图写进大平面的左上角、
            #     其余保留旧帧 —— 成品就是"画中画/接缝"
            # 加一个显式 -s 后，所有帧进编码器前先被 swscale 统一，尺寸不再跳。
            # 代价是每帧一次缩放；源尺寸没变时 swscale 基本是直通，实测 60 秒
            # 片段渲染耗时无明显变化。探测失败时退回旧行为，避免把竖屏强制
            # 缩成 1920x1080。
            w, h = FFprobe.get_resolution(video)
            if w and h:
                scale_args = ['-s', f'{w}x{h}']
            else:
                self.logger.warning(
                    f'获取视频 {video} 分辨率失败, 本次不做尺寸统一（沿用 -noautoscale）。')
                scale_args = ['-noautoscale']

        if platform.system().lower() == 'windows':
            danmaku = danmaku.replace("\\", "/").replace(":/", "\\:/")
        
        # 自定义video filter
        if self.advanced_render_args.get('filter_complex'):
            filter_name = '-filter_complex'
            filter_str = self.advanced_render_args.get('filter_complex')
            filter_str = replace_keywords(filter_str, {'danmaku': danmaku})
        else:
            filter_name = '-vf'
            filter_str = 'subtitles=filename=\'%s\'' % danmaku
        
        ffmpeg_args += [
            '-fflags', '+discardcorrupt+genpts',
            # ⚠️ 2026-10-19 修：这两个值原来是 2147483647（INT_MAX），把 TS 渲染
            #    推给了 QSV 一个 2000fps 的假帧率。实测链路：
            #      -analyzeduration=INT_MAX 让 ffmpeg 一直探测到文件末尾；
            #      TS 没有逐包时长，扫完就丢掉"按时间戳量出来的 22fps"，
            #      改用 SPS 里声明的 time_scale/num_units_in_tick = 2000/1；
            #      而该流 SPS 同时写着 fixed_frame_rate_flag=0（变帧率），
            #      2000fps 纯属编码器没填好 → QSV 报 Current frame rate is
            #      unsupported 并拒绝初始化编码器（-22）。
            #    同样内容装进 flv/mkv 就没事（逐包有时间戳），所以跟容器也有关。
            #    限制成有限值即可，20 秒内就能探测完，实测 tbr 恢复 22。
            '-analyzeduration', '60000000', '-probesize', '100000000',
            '-i', video,
            filter_name, filter_str,

            '-c:v', vencoder,
            # GOP（关键帧间隔）自动设置：gop_multiplier = N 时 -g = round(源帧率 × N)。
            # ⚠️ 2026-10-15 复查发现：合并上游时这个调用点漏了，
            #    导致 gop_multiplier=8 的配置**完全没生效**（方法定义了但没人调）。
            #    放在 -c:v 之后、用户 vencoder_args 之前 —— 这样若用户在
            #    vencoder_args 里自己写了 -g，会覆盖我们的值（符合预期）。
            *self._build_gop_args(video),
            *vencoder_args,
            '-c:a', self.aencoder,
            *self.aencoder_args,
            *scale_args,
            output,
        ]

        return self.raw_ffmpeg.call_ffmpeg(ffmpeg_args)

    def render_one(self, video: VideoInfo, output: str, **kwargs):
        if not exists(video.path):
            raise RuntimeError(f'不存在视频文件 {video.path}，跳过渲染.')
        # 渲染前体检：已经坏掉的源不要再烧 20 分钟渲染 + 一次上传。
        self._source_health_gate(video.path)
        # 把源时长交给渲染器，供"卡死超时"计算（否则超时会退化成一个固定值，
        # 长分段/软编码降级会被误杀）。必须在每次 render_helper 之前设置：
        # 硬件重试与降级复用同一个 raw_ffmpeg，值会一直有效。
        self.raw_ffmpeg.set_source(video, video.path)
        danmaku = kwargs.get('danmaku') or video.dm_file_id
        if not danmaku or not exists(danmaku):
            raise RuntimeError(f'不存在弹幕文件 {danmaku}，跳过渲染.')

        valid_output = safe_filename(output)
        if valid_output != output:
            self.logger.warning(f'输出文件名 {output} 不合法或已存在，已更改为 {valid_output}.')
            output = valid_output   

        # XML 弹幕先转成 ASS（本程序自录的 .ass 会原样返回，临时文件为 None）
        danmaku, temp_danmaku = self._prepare_danmaku(video.path, danmaku)
        # ⚠️ 2026-11-16：必须在这里读，不能等到下方的时长校验。
        #    XML 弹幕转出来的临时 .ass 会在渲染结束的 finally 里被删掉，
        #    等到校验时再读就是"文件不存在 → 返回 0 → 静默回退到墙钟时长"，
        #    于是所有 XML 来源的渲染都必然走错参考口径。先读一次存下来。
        dm_last_ts = self._danmaku_last_timestamp(danmaku)
        start_time = datetime.now()
        # 所有渲染调用（首次 / 帧率修正 / 硬件重试）共用这份参数副本，
        # 修正过的参数才不会在重试时丢掉。
        render_kwargs = dict(kwargs)
        base_vencoder_args = render_kwargs.pop('vencoder_args', None)
        if base_vencoder_args is None:
            base_vencoder_args = list(self.vencoder_args)
        else:
            base_vencoder_args = list(base_vencoder_args)
        # 放回 kwargs：首次调用 / 硬件重试都用同一份编码参数。
        # （原来 pop 掉之后没放回，首次和重试都退回 self.vencoder_args，
        #   调用方传进来的 vencoder_args 会被悄悄丢掉。）
        render_kwargs['vencoder_args'] = base_vencoder_args
        try:
            status, info = self.render_helper(video.path, danmaku, output, **render_kwargs)

            # ── 编码器拿不到可用帧率 → 补 -r 再上硬件（2026-10-19 新增）─────
            # 现象：hevc_qsv 抛
            #   "Current frame rate is unsupported"
            #   "some encoding parameters are not supported by the QSV runtime"
            # 并拒绝启动编码器（return code -22）。
            # 真正原因是编码器拿到的帧率是 0/1 或 2000/1，不是"VFR 不支持"
            # （QSV 本身能编 VFR，实测变帧率输入正常出片）。
            # 上面已把 -analyzeduration 从 INT_MAX 收窄，正常不会再触发；
            # 这里保留兜底：万一别的上游喂来 0/1，就显式给一个 -r 重走硬件。
            # 补 -r 会强制 CFR（会按 22fps 补帧），所以只在真失败时才做。
            #
            # ⚠️ 2026-12-09 修：原来这里写的是 ``FFprobe.get_fps(video.path)``，
            #    而 get_fps 旧实现**无条件优先 r_frame_rate** —— 正是那个坏掉的
            #    2000fps。于是"用坏值去修坏值"，``-r 2000`` 必然再被 QSV 拒绝，
            #    白等两轮 hw_retry_delay（默认 60s）后降级软编。
            #    历史 21 次触发全部是这个走向，一次都没能救回硬件。
            #    现在改成 ``strict=True``：只接受可信区间内的帧率，
            #    拿不到就**不补 -r**（老实走降级），绝不喂垃圾值给编码器。
            skip_hw_retry = False
            if (not status and self._is_hw_encoder(self.vencoder)
                    and self._is_framerate_error(info)):
                fps = FFprobe.get_fps(video.path, fallback=0.0, strict=True)
                if fps > 0:
                    self.logger.warning(
                        f'编码器收到的帧率不可用（0/1 或异常值），'
                        f'{self.vencoder} 拒绝编码。改用固定 {fps:g}fps 重试。')
                    self._remove_quietly(output)
                    render_kwargs['vencoder_args'] = (
                        list(base_vencoder_args) + ['-r', f'{fps:g}'])
                    status, info = self.render_helper(
                        video.path, danmaku, output, **render_kwargs)
                    if status:
                        self.logger.info(
                            f'补 -r {fps:g} 后硬件编码成功（{self.vencoder}）。')
                    elif self._is_framerate_error(info):
                        skip_hw_retry = True
                        self.logger.warning(
                            f'补 -r {fps:g} 后仍报帧率错误，跳过后续硬件重试，直接降级软编。')
                else:
                    # 拿不到可信帧率：补 -r 也没意义，直接说明清楚再走降级，
                    # 省掉两轮注定失败的硬件重试（每轮 60 秒）
                    skip_hw_retry = True
                    self.logger.warning(
                        f'编码器收到的帧率不可用，且探测不到可信帧率'
                        f'（r_frame_rate / avg_frame_rate 均异常），'
                        f'无法补 -r 修正，跳过硬件重试。'
                        f'原因判断：{self._hw_failure_hint(info)}')

            # ── 硬件编码重试 + 最后才降级软件（2026-10-18 新增）────────────
            # 起因：用户在后台跑双路批量渲染（都占 QSV），DMR 的 hevc_qsv
            # 渲染报 Invalid FrameType:0 / -1094995529 并留下残缺产物。
            # 实测：GPU 空闲时 4 种编码方案（含纯 qsv）全部成功；而且同一晚
            # 23:08 在两个批量进程都在跑的情况下，DMR 的 QSV 渲染又成功了
            # —— 说明这不是"会话数硬上限"，而是**间歇性**的资源争抢。
            #
            # 所以策略是「硬件优先」：
            #   1. 硬件编码失败 → 等 hw_retry_delay 秒后**再用硬件重试**，
            #      最多 hw_retry 次（默认 2 次）—— 间歇性争抢往往重试就过
            #   2. 全部硬件尝试都失败 → 才降级到软件编码（libx265），只降一次
            # 用户明确要求：尽量硬解硬编，实在不行再软编码。
            if (not status and not skip_hw_retry
                    and self._is_hw_encoder(self.vencoder)
                    and self.hw_retry > 0):
                for attempt in range(1, self.hw_retry + 1):
                    self.logger.warning(
                        f'硬件编码器 {self.vencoder} 渲染失败（第 {attempt}/'
                        f'{self.hw_retry} 次重试），{self.hw_retry_delay} 秒后'
                        f'再用硬件重试。\n'
                        f'  原因判断：{self._hw_failure_hint(info)}\n'
                        f'  错误尾部: {str(info)[-300:]}')
                    self._remove_quietly(output)
                    time.sleep(self.hw_retry_delay)
                    status, info = self.render_helper(
                        video.path, danmaku, output, **render_kwargs)
                    if status:
                        self.logger.info(
                            f'硬件编码第 {attempt} 次重试成功（{self.vencoder}）。')
                        break

            # 硬件彻底不行 → 软件编码兜底（只降级一次）
            if (not status and self.fallback_vencoder
                    and self._is_hw_encoder(self.vencoder)
                    and self.fallback_vencoder != self.vencoder):
                self.logger.warning(
                    f'硬件编码器 {self.vencoder} 重试 {self.hw_retry} 次仍失败，'
                    f'降级到软件编码器 {self.fallback_vencoder}。\n'
                    f'  软件编码会明显更慢，建议排查是什么长期占用 GPU。\n'
                    f'  错误尾部: {str(info)[-300:]}')
                # 清掉失败留下的残缺产物，避免 ffmpeg 因为文件已存在而拒绝
                self._remove_quietly(output)
                fallback_kwargs = dict(render_kwargs)
                # ⚠️ 2026-12-09：必须清掉前序硬件尝试留下的 vencoder_args。
                #    那份 args 里可能带着 `-r 22`（帧率修正）—— 软编不需要它，
                #    强加反而会把 VFR 源强行补成 CFR，多出冗余帧。
                #    `-g` 不在这里处理：render_helper 每次调用都会重新走
                #    `_build_gop_args`，而该方法读的是 self.vencoder_args
                #    并按可信帧率重算，所以绝对不会继承上一次的坏值。
                fallback_kwargs.pop('vencoder_args', None)
                status, info = self.render_helper(
                    video.path, danmaku, output,
                    vencoder=self.fallback_vencoder,
                    vencoder_args=self.fallback_vencoder_args,
                    hwaccel_args=[],
                    **fallback_kwargs)
                if status:
                    self.logger.info(
                        f'软件编码降级成功（{self.fallback_vencoder}）。'
                        f'建议排查是什么占用了 GPU，否则每次渲染都要多花一倍时间。')
        finally:
            # 必须等 ffmpeg 渲染结束才能删：subtitles 滤镜是在渲染期间读这个文件的
            self._remove_quietly(temp_danmaku)

        # ⚠️ 保险闸：即使 ffmpeg 报成功，也要校验产物非空。
        # 上游已在 Render/ffmpeg.py 从根因修过（改为读 wait() 退出码，不再靠
        # 日志里有没有 "video:" 猜成功），所以正常情况下这里不会触发。
        # 但 2026-10-05 的事故教训是：0 字节产物一旦被当成品，下游会上传空文件、
        # 并让清理逻辑删掉源视频（不可恢复）。多一道校验成本极低，故保留。
        if status:
            try:
                out_size = os.path.getsize(output) if exists(output) else 0
            except OSError:
                out_size = 0
            if out_size == 0:
                try:
                    if exists(output):
                        os.remove(output)
                except Exception as e:
                    self.logger.warning(f'删除 0 字节产物失败 {output}: {e}')
                return False, (f'渲染产物为 0 字节，已删除（源视频保留）。'
                               f'通常是 ffmpeg 参数错误，ffmpeg 输出尾部:\n'
                               f'{str(info)[-800:]}')

        if status:
            output_info:VideoInfo = copy.deepcopy(video)
            output_info.dtype = 'dm_video'
            output_info.path = output
            output_info.file_id = uuid()
            output_info.size = os.path.getsize(output)
            output_info.ctime = start_time
            output_info.dm_file_id = None
            output_info.src_video_id = video.file_id

            # ── 时长一致性校验（2026-10-18 新增）──────────────────────────
            # 起因：断尾人类 2026-10-18 19:56 的分段，源视频 3791.6 秒、
            # 但渲染产物只有 2027.3 秒（53%）—— 因为源流在中途时间戳损坏，
            # hevc_qsv 遇到坏帧直接放弃（Invalid FrameType:0 / -1094995529）。
            # ffmpeg 退出码非 0 时上游会上报失败，但**产物已经留在磁盘上**，
            # 体积有 270MB，逃过了"0 字节保险闸"，看起来像个正常产物。
            # 严重性：下游会上传这个残缺视频，且清理规则会删掉源视频 ——
            # 那一段录播就永久变成残缺品了。
            #
            # ⚠️ 2026-11-16 复盘改口径：原实现拿「弹幕最后时间戳 / VideoInfo.duration /
            #    容器时长」当参考，这三个都是**墙钟时间轴**（含起流等待、卡顿、
            #    断流重连的空转）；而产物是**媒体时间轴**（-fflags +genpts 已把
            #    时间戳空洞压掉）。结果完整成品被按 86% / 74% / 83% 判死并删除：
            #      实测 vvu 11-07 14:19 —— 跨度 3601s，21 处缺口共 514s，
            #      可解码 3060s，产物 3096s（101%）；
            #      君君 11-10 19:42 —— 容器 168.3s，产物 168s；
            #      SFault 11-11 22:05 —— 容器 127.9s，产物 128s。
            #    现改为以「视频包时长求和」（可解码媒体时长）为准，见
            #    FFprobe.get_media_duration 的注释。
            #
            # 判定式：缺口 > max(3 秒, 参考时长的 10%) 才算残缺。
            #   90% 阈值保留（正常渲染误差 <1%），额外给短片段 3 秒尾部容差。
            #   10-18 的 53% 真残缺依然拦得住（缺口 1764 秒 ≫ 379 秒）。
            # 任何异常都只记日志、不影响原有判定（fail-open）。
            try:
                out_dur = float(FFprobe.get_duration(output) or 0)

                # ⚠️⚠️ 2026-10-19 修漏洞：产物**读不出时长**必须当失败。
                #    原来写的是 `if src_dur > 0 and out_dur > 0`，
                #    于是 out_dur 为 0 时整个校验**静默跳过**。
                #    而这恰恰是坏文件的特征：mp4 被中途杀掉时 `moov` 索引
                #    根本没写进去 → 播放器报 "moov atom not found"，
                #    ffprobe 也读不出时长 → 被当成正常产物上传。
                #    实测事故：哭哭不嘻嘻 03:39 的弹幕版（59.3 MB）本地和网盘都播不了。
                if out_dur <= 0:
                    try:
                        _sz = os.path.getsize(output)
                    except OSError:
                        _sz = 0
                    self.logger.error(
                        f'渲染产物无法读取时长（{output}，{_sz/1024**2:.1f} MB），'
                        f'判定为失败并删除坏产物。通常是 ffmpeg 被中途杀掉导致 moov 索引未写入。')
                    self._remove_quietly(output)
                    return False, (
                        f'渲染产物不可读（moov 缺失 / 文件未收尾，'
                        f'{_sz/1024**2:.1f} MB）。ffmpeg 输出尾部:\n{str(info)[-800:]}')

                # 先收集「廉价参考」：录制墙钟 / 容器跨度 / 弹幕最后时间戳。
                # 产物只要不短于其中最大的那个的 98%，就不可能是被截断的，
                # 直接放行，省掉扫包的开销。
                # ⚠️ 2026-11-16 复审更正：注释里原先写"4GB/1 小时 ts 约 1.2 秒"，
                #    实测 **2.04GB ts 全量扫包 15.4 秒**（get_duration 仅 0.07s）。
                #    所以下面这道廉价预判是必需的，不能省。
                wall_dur = float(getattr(video, 'duration', 0) or 0)
                fmt_dur = float(FFprobe.get_duration(video.path) or 0)
                cands = []
                if wall_dur > 0:
                    cands.append((wall_dur, '录制墙钟时长'))
                if fmt_dur > 0:
                    cands.append((fmt_dur, '源容器时长'))
                if dm_last_ts > 0:
                    cands.append((dm_last_ts, '弹幕最后时间戳'))

                src_dur = 0.0
                ref_src = ''
                if cands and out_dur < max(c[0] for c in cands) * 0.98:
                    media_dur = float(FFprobe.get_media_duration(video.path) or -1)
                    # 合理性闸：包时长求和要求落在容器跨度的 30%~120%。
                    # 落在区间外通常说明 duration_time 大面积缺失，这个数不能当基准。
                    if media_dur > 0 and (fmt_dur <= 0
                                          or 0.3 * fmt_dur <= media_dur <= 1.2 * fmt_dur):
                        src_dur, ref_src = media_dur, '源可解码媒体时长'
                    else:
                        # ⚠️⚠️ 2026-11-16 第二轮复审 N-3 修：原来这里回退到
                        #   「弹幕最后时间戳 / 最小候选」—— 两者都是**墙钟时间轴**
                        #   （含起流等待、卡顿、重连空转），于是 A-1 那三起误删
                        #   （产物 101%/100%/100% 却被判 86%/74%/83%）在
                        #   "扫包失败"或"容器时长虚低（FLV 虚报 5.7 倍）"时
                        #   原样复现：完整成品被 os.remove。
                        #   现在改为 **fail-open**：拿不到可信的可解码时长，
                        #   就没有证据说它残缺 → 保留产物、只记 warning。
                        #   真截断仍由可信路径（media_dur 与容器跨度自洽）拦住；
                        #   截断但探测失败的，宁可留下让人看，也不误删。
                        src_dur, ref_src = 0.0, ''
                        self.logger.warning(
                            f'无法精确测量源视频可解码时长（扫包结果 {media_dur:.0f}s，'
                            f'容器跨度 {fmt_dur:.0f}s），本次**跳过**时长校验、保留产物：'
                            f'{output}')

                if src_dur > 0 and out_dur > 0:
                    shortfall = src_dur - out_dur
                    tolerance = max(3.0, src_dur * 0.10)
                    if shortfall > tolerance:
                        try:
                            os.remove(output)
                        except Exception as e:
                            self.logger.warning(f'删除残缺产物失败 {output}: {e}')
                        return False, (
                            f'渲染产物时长异常：{ref_src} {src_dur:.0f} 秒 → 产物仅 '
                            f'{out_dur:.0f} 秒（缺失 {shortfall:.0f} 秒，'
                            f'容差 {tolerance:.0f} 秒），已删除（源视频保留）。\n'
                            f'通常是**源视频本身损坏**（录制期间流时间戳错乱），'
                            f'导致编码器中途放弃。ffmpeg 输出尾部:\n'
                            f'{str(info)[-800:]}')
            except Exception as e:
                self.logger.debug(f'时长校验跳过（不影响渲染结果）: {e}')

            return status, output_info
        else:
            return status, info

    def stop(self):
        self.logger.debug('ffmpeg render stop.')
        self.raw_ffmpeg.stop()
