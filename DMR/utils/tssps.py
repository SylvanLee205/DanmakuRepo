# -*- coding: utf-8 -*-
"""从 MPEG-TS 里读 H.264 分辨率（SPS），支持增量喂数据。

为什么需要它（2026-11-28）
--------------------------
抖音直播会在中途换清晰度档，同一个分段里出现 1088x1920 → 720x1280 →
544x768 这种切换（实测 24 个分段里 3 个有，约 12%）。渲染时编码器按**首帧
尺寸**初始化，后面尺寸不同的帧进来：

* libx264 直接崩 —— ``Input picture width (1088) is greater than stride (768)``
* hevc_qsv 不报错，自己猜着缩放；猜错就把小图写进大平面的左上角，
  其余保留旧帧，成品就是"画中画/接缝"

所以录制期要能尽早发现"这一段里出现了第二种分辨率"。不能用 ffprobe：
文件还在写、没有全局索引，ffprobe 只会报首帧的参数集。只能自己扫 TS。

范围
----
只处理 H.264（stream_type 0x1B）。HEVC/AV1 解析失败时静默返回空列表，
调用方据此降级（不守护，但也不会误判）。
"""
from __future__ import annotations

import logging

TS_PACKET_SIZE = 188
_SYNC = 0x47
_NAL_SPS = 7
# 单个 PES 的累积上限：抖音的 SEI 可能很长，但 SPS 一定在关键帧 PES 的头部。
# 超过这个长度还没找到 SPS，就说明这个 PES 不是关键帧起始，直接丢弃。
_PES_BUF_LIMIT = 1 << 16
# 只在 PES 起始的前这么多字节里找 SPS。实测真实 SPS 落在 400~500 字节处
# （AUD + 一条很长的 SEI + SPS）；放宽到 4KB 是为了容纳更长的 SEI，
# 同时把"SEI 深处碰巧撞上 00 00 01 27"的误报挡在外面。
_SPS_SEARCH_LIMIT = 4096
# 合理的画面尺寸下界：抖音最小档是 544x768，再小的一定是误解析。
_MIN_SIDE = 160
_MAX_SIDE = 8192

logger = logging.getLogger(__name__)


class _BitReader:
    """按位读，够解析 SPS 就行。越界抛 ValueError，由上层吞掉。"""

    __slots__ = ('data', 'pos')

    def __init__(self, data: bytes, bitpos: int = 0):
        self.data = data
        self.pos = bitpos

    def u(self, n: int) -> int:
        value = 0
        for _ in range(n):
            idx = self.pos >> 3
            if idx >= len(self.data):
                raise ValueError('bitstream overrun')
            bit = (self.data[idx] >> (7 - (self.pos & 7))) & 1
            value = (value << 1) | bit
            self.pos += 1
        return value

    def skip(self, n: int) -> None:
        self.pos += n

    def ue(self) -> int:
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError('ue(v) too long')
        return (1 << zeros) - 1 + (self.u(zeros) if zeros else 0)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k % 2 else -(k // 2)


def parse_sps_width_height(nal: bytes):
    """nal 从 NAL header 字节开始（0x27 / 0x67 都行）。返回 (w, h) 或 None。"""
    try:
        r = _BitReader(nal, 8)
        profile_idc = r.u(8)
        r.u(8)          # constraint_set flags
        r.u(8)          # level_idc
        r.ue()          # seq_parameter_set_id

        chroma_format_idc = 1
        if profile_idc in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
            chroma_format_idc = r.ue()
            if chroma_format_idc == 3:
                r.u(1)          # separate_colour_plane_flag
            r.ue()              # bit_depth_luma_minus8
            r.ue()              # bit_depth_chroma_minus8
            r.u(1)              # qpprime_y_zero_transform_bypass_flag
            if r.u(1):          # seq_scaling_matrix_present_flag
                for i in range(8 if chroma_format_idc != 3 else 12):
                    if r.u(1):
                        size = 16 if i < 6 else 64
                        last_scale = 8
                        next_scale = 8
                        for _ in range(size):
                            if next_scale:
                                next_scale = (last_scale + r.se() + 256) % 256
                            last_scale = next_scale or last_scale

        r.ue()              # log2_max_frame_num_minus4
        poc_type = r.ue()
        if poc_type == 0:
            r.ue()
        elif poc_type == 1:
            r.u(1)
            r.se()
            r.se()
            for _ in range(r.ue()):
                r.se()
        r.ue()              # max_num_ref_frames
        r.u(1)              # gaps_in_frame_num_value_allowed_flag
        width_mbs = r.ue() + 1
        height_map_units = r.ue() + 1
        frame_mbs_only = r.u(1)
        if not frame_mbs_only:
            r.u(1)          # mb_adaptive_frame_field_flag
        r.u(1)              # direct_8x8_inference_flag

        crop_left = crop_right = crop_top = crop_bottom = 0
        if r.u(1):          # frame_cropping_flag
            crop_left = r.ue()
            crop_right = r.ue()
            crop_top = r.ue()
            crop_bottom = r.ue()

        if chroma_format_idc == 1:
            chroma_x, chroma_y = 2, 2
        elif chroma_format_idc == 2:
            chroma_x, chroma_y = 2, 1
        else:
            chroma_x, chroma_y = 1, 1

        sub_height = 2 - frame_mbs_only
        width = width_mbs * 16 - (crop_left + crop_right) * chroma_x
        height = (height_map_units * 16 * sub_height
                  - (crop_top + crop_bottom) * chroma_y * sub_height)
        if not (_MIN_SIDE <= width <= _MAX_SIDE and _MIN_SIDE <= height <= _MAX_SIDE):
            return None
        if width % 2 or height % 2:
            return None
        return width, height
    except Exception:
        return None


def _strip_epb(nal: bytes) -> bytes:
    """去掉 H.264 的防竞争字节（emulation prevention bytes）。

    码流里出现 ``00 00 00/01/02/03`` 时编码器会插入一个 ``0x03``
    （``00 00 03 xx``），保证码流里不会意外出现起始码。解析 SPS 必须按
    **RBSP** 读，把这些 03 去掉；带着它读会让后面所有字段错位。
    实测抖音的 SPS 里确实有（裁剪信息之后），只是宽高在前、碰巧没受影响。
    """
    return nal.replace(b'\x00\x00\x03', b'\x00\x00')


def _find_sps_nal(buf) -> bytes:
    """在累积缓冲里找第一个 NAL type 7。找不到返回 b''。

    起始码可能是 3 字节（00 00 01）或 4 字节（00 00 00 01）；
    抖音的 SPS 头是 0x27（nal_ref_idc=1），不是常见的 0x67，两种都认。
    只在前 ``_SPS_SEARCH_LIMIT`` 字节里找：真实 SPS 一定在关键帧 PES 的头部，
    更深处出现的 "00 00 01 27" 基本都是 SEI 数据里的巧合。
    """
    pos = 0
    limit = min(len(buf), _SPS_SEARCH_LIMIT)
    while True:
        i = buf.find(b'\x00\x00\x01', pos, limit)
        if i < 0:
            return b''
        h = i + 3
        if h < len(buf) and buf[h] == 0x00 and h + 1 < len(buf):
            h += 1                      # 4 字节起始码
        if h < len(buf) and (buf[h] & 0x1F) == _NAL_SPS:
            end = buf.find(b'\x00\x00\x01', h + 1)
            if end < 0:
                return b''              # SPS 还没收全，等下一轮
            return _strip_epb(bytes(buf[h:end]))
        pos = i + 3


class SpsReader:
    """增量扫描一个（正在增长的）TS 文件。

    ``feed()`` 只吃新增的字节，内部自己处理"包跨块""PES 跨包"。
    """

    def __init__(self):
        self._carry = b''
        self._pending = {}
        self._sizes = []

    def reset(self) -> None:
        self._carry = b''
        self._pending.clear()
        self._sizes.clear()

    @property
    def sizes(self):
        """按出现顺序去重后的分辨率列表。"""
        return list(self._sizes)

    def _resync(self, buf: bytes) -> bytes:
        """确保缓冲从**包边界**开始；失步时丢弃若干字节重新对齐。

        ⚠️ 2026-11-29：原来只写 ``if buf[base] != _SYNC: continue`` —— 一旦
        某个字节被插/丢（网络重传、文件被截断后继续写），188 字节的格网就
        永久错位，后面**所有**包都会被跳过，于是这一整段永远"检测不到分辨率"。
        正常文件永远对齐，所以这一步平时零成本；只有首字节不是 0x47 才进入
        搜索：有下一个包时要求它也以 0x47 开头（避免在载荷里撞上一个 0x47），
        只有一包时先按它对齐。
        """
        if len(buf) < TS_PACKET_SIZE or buf[0] == _SYNC:
            return buf
        limit = min(len(buf) - 1, TS_PACKET_SIZE * 4)
        for off in range(1, limit + 1):
            if buf[off] != _SYNC:
                continue
            # 有下一个包时要求它也以 0x47 开头（防止在载荷里撞上一个 0x47）；
            # 缓冲只有一个包时无从校验，先按它对齐。
            nxt = off + TS_PACKET_SIZE
            if nxt < len(buf) and buf[nxt] != _SYNC:
                continue
            logger.debug('TS 失步：丢弃 %d 字节后重新对齐。', off)
            # 跨包累积的 PES 缓冲已经不可信了，一起丢掉
            self._pending.clear()
            return buf[off:]
        return buf

    def feed(self, data: bytes):
        """喂一段新增的 TS 数据，返回本次**新发现**的分辨率列表。"""
        found = []
        if not data:
            return found
        buf = self._carry + data
        buf = self._resync(buf)
        n = len(buf) // TS_PACKET_SIZE
        self._carry = buf[n * TS_PACKET_SIZE:]
        for i in range(n):
            base = i * TS_PACKET_SIZE
            if buf[base] != _SYNC:
                continue
            pkt = buf[base:base + TS_PACKET_SIZE]
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            adaptation = (pkt[3] >> 4) & 0x03
            if adaptation in (0, 2):        # 0=保留, 2=纯适配字段无载荷
                continue
            offset = 4 + (1 + pkt[4] if adaptation & 0x02 else 0)
            if offset >= TS_PACKET_SIZE:
                continue
            payload = pkt[offset:]

            if pkt[1] & 0x40:               # 载荷单元起始（PES 头）
                if (len(payload) >= 4
                        and payload[:3] == b'\x00\x00\x01'
                        and 0xE0 <= payload[3] <= 0xEF):
                    self._pending[pid] = bytearray(payload)
                else:
                    self._pending.pop(pid, None)
                    continue
            elif pid in self._pending:
                self._pending[pid] += payload
            else:
                continue

            acc = self._pending[pid]
            if len(acc) < 16:
                continue
            nal = _find_sps_nal(acc)
            if nal:
                del self._pending[pid]
                size = parse_sps_width_height(nal)
                if size and size not in self._sizes:
                    self._sizes.append(size)
                    found.append(size)
            elif len(acc) > _PES_BUF_LIMIT:
                del self._pending[pid]
        return found


def scan_file(path: str, limit_bytes: int = 0):
    """一次性扫完整个文件，返回去重后的分辨率列表。

    :param limit_bytes: >0 时只扫前 N 字节（用于快速预判）。
    """
    reader = SpsReader()
    remaining = limit_bytes
    try:
        with open(path, 'rb') as f:
            while True:
                want = 1 << 20
                if remaining:
                    want = min(want, remaining)
                    if want <= 0:
                        break
                chunk = f.read(want)
                if not chunk:
                    break
                if remaining:
                    remaining -= len(chunk)
                reader.feed(chunk)
    except OSError as e:
        logger.debug(f'SPS 扫描失败 {path}: {e}')
    return reader.sizes
