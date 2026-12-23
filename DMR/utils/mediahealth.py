# -*- coding: utf-8 -*-
"""用 ffmpeg 解一段视频，统计"画面坏了多少"。

同一个判据被两处复用：

* ``DMR/Downloader/resguard.py``：录制中体检，坏流当场切段重连
* ``DMR/Render/dmrender.py``：渲染前体检，坏源不产出成品

判据只用 ffmpeg 自己的解码错误输出，不依赖任何外部库：

* ``error while decoding MB`` —— 某个宏块解不出来（最硬的证据）
* ``concealing N DC`` —— 用邻近像素填补了 N 个宏块（次一级，但也说明坏了）

正常分段的实测值：120 秒内 **0 次**宏块错误、0% 掩盖（抽查 8 个 1.2~1.5GB 的
文件，最大的一个只有 11 行 AAC 相关报错）。vvu 11-27 17:08 那条坏流是 60 秒
内 292 次、掩盖 93.5%。两者差三个数量级，阈值定得很宽松也不会误伤。
"""
from __future__ import annotations

import re
import subprocess

_RE_MB_ERROR = re.compile(r'error while decoding MB')
_RE_CONCEAL = re.compile(r'concealing (\d+) DC')
# 1088x1920 竖屏的宏块总数 ≈ 68×120 = 8160
_MACROBLOCKS_PER_FRAME = 8160

DEFAULT_MB_ERRORS = 15
# 累计被掩盖的宏块数达到"整整 3 帧全坏"才算整段废掉。
# 为什么要用累计绝对量而不是比例：concealing 是**按帧**报的，偶尔一帧花屏
# （实测鱼子 11-27 23:47 有一帧 2550 个宏块被掩盖）也会让单帧比例到 31%，
# 但那只是 21 分钟里的一帧 —— 按比例判会误杀整段。真正废掉的流（vvu）
# 是几十万量级，两者差两个数量级。
DEFAULT_CONCEAL_MACROBLOCKS = _MACROBLOCKS_PER_FRAME * 3


def probe_decode_errors(ffmpeg: str, path: str, seconds: int = 45,
                        timeout: int = 180, seek: float = 0.0) -> dict:
    """解码文件（可从 ``seek`` 秒处开始）若干秒，返回错误统计。

    返回的 dict：``mb_errors`` / ``concealed`` / ``conceal_ratio`` / ``lines`` /
    ``timed_out`` / ``error``（异常信息，正常为空串）。
    """
    result = {'mb_errors': 0, 'concealed': 0, 'conceal_ratio': 0.0, 'lines': 0,
              'timed_out': False, 'error': ''}
    if not ffmpeg or not path:
        result['error'] = 'no ffmpeg/path'
        return result
    cmd = [ffmpeg, '-hide_banner', '-v', 'error']
    if seek and seek > 0:
        # 放在 -i 前面 = 快速定位（ts 没有索引，会退化成正向扫描，但能用）
        cmd += ['-ss', f'{seek:.3f}']
    cmd += ['-t', str(seconds), '-i', path, '-an', '-f', 'null', '-']
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              errors='ignore', timeout=timeout)
        err = proc.stderr or ''
    except subprocess.TimeoutExpired:
        result['timed_out'] = True
        result['error'] = 'timeout'
        return result
    except Exception as e:                      # noqa: BLE001 - 体检不能影响主流程
        result['error'] = str(e)
        return result

    result['mb_errors'] = len(_RE_MB_ERROR.findall(err))
    concealed = sum(int(x) for x in _RE_CONCEAL.findall(err))
    result['concealed'] = concealed
    result['conceal_ratio'] = concealed / _MACROBLOCKS_PER_FRAME if concealed else 0.0
    result['lines'] = len([x for x in err.splitlines() if x.strip()])
    return result


def is_bad(stats: dict, mb_errors: int = DEFAULT_MB_ERRORS,
           conceal_macroblocks: int = DEFAULT_CONCEAL_MACROBLOCKS) -> bool:
    if stats.get('timed_out'):
        return False                            # 超时更可能是机器忙，不据此判死
    return (stats.get('mb_errors', 0) >= mb_errors
            or stats.get('concealed', 0) >= conceal_macroblocks)


#: 整片顺序解码复核的宏块错误阈值（只在分段取样判坏之后才跑，见
#: ``dmrender._probe_source_health``）。
#:
#: 为什么要复核（2026-12-23 城堡为爱守着秘密 19:56 实测）：分段取样用 ``-ss`` 跳转，
#: 遇到时间戳有回跳的 TS（抖音推流抖动/重开播，解码时刷大量
#: "non monotonically increasing dts"），seek 可能落错位置，把好文件误报成
#: "末尾宏块错误 23 次"。同一文件从头到尾顺序解码：全片只有 1.4 秒里 21 次宏块错误、
#: 0 掩盖，其余 46 分钟零错误。所以取样判坏不直接判死：全片累计也明显坏
#: （错误 ≥ 60 次，或掩盖 ≥ 3 帧）才判失败。真正废掉的流（vvu）是几百次/分钟 + 重度掩盖，
#: 离 60 差得远。
FULL_MB_ERRORS = 60


def probe_full_decode_errors(ffmpeg: str, path: str, timeout: int = 300) -> dict:
    """从头到尾顺序解码整个文件并统计错误（不做 seek，不受时间戳回跳影响）。

    返回结构与 :func:`probe_decode_errors` 相同。耗时约等于解码全片
    （46 分钟 1088x1920 的抖音 TS 实测约 50 秒），只应在复核嫌疑文件时调用。
    """
    result = {'mb_errors': 0, 'concealed': 0, 'conceal_ratio': 0.0, 'lines': 0,
              'timed_out': False, 'error': ''}
    if not ffmpeg or not path:
        result['error'] = 'no ffmpeg/path'
        return result
    cmd = [ffmpeg, '-hide_banner', '-v', 'error', '-i', path, '-an', '-f', 'null', '-']
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              errors='ignore', timeout=timeout)
        err = proc.stderr or ''
    except subprocess.TimeoutExpired:
        result['timed_out'] = True
        result['error'] = 'timeout'
        return result
    except Exception as e:                      # noqa: BLE001 - 体检不能影响主流程
        result['error'] = str(e)
        return result

    result['mb_errors'] = len(_RE_MB_ERROR.findall(err))
    concealed = sum(int(x) for x in _RE_CONCEAL.findall(err))
    result['concealed'] = concealed
    result['conceal_ratio'] = concealed / _MACROBLOCKS_PER_FRAME if concealed else 0.0
    result['lines'] = len([x for x in err.splitlines() if x.strip()])
    return result


def is_bad_full(stats: dict, mb_errors: int = FULL_MB_ERRORS,
                conceal_macroblocks: int = DEFAULT_CONCEAL_MACROBLOCKS) -> bool:
    """整片顺序解码的判坏阈值（比 30 秒取样的 ``is_bad`` 宽，见 ``FULL_MB_ERRORS``）。"""
    if stats.get('timed_out'):
        return False
    return (stats.get('mb_errors', 0) >= mb_errors
            or stats.get('concealed', 0) >= conceal_macroblocks)


def describe(stats: dict) -> str:
    return (f"宏块错误 {stats.get('mb_errors', 0)} 次，"
            f"累计掩盖 {stats.get('concealed', 0)} 个宏块")
