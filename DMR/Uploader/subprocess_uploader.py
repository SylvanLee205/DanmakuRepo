import os
import re
import subprocess
import logging
import tempfile
import time

from DMR.utils import VideoInfo, replace_keywords

# 非 BMP 字符（emoji 等）——百度网盘开放平台 API 会拒绝含这类字符的路径，
# 返回 errno -7「文件或目录无权访问」。CD2 作为第三方客户端无法绕过，
# 官方客户端不受影响。所以必须在**上传层**兜底清洗远程文件名。
# 覆盖：Emoji 主体、杂项符号、装饰符号、国旗、变体选择符、零宽连接符、
#       键帽、其他符号、CJK 兼容补充。
_EMOJI_RE = re.compile(
    '['
    '\U0001F000-\U0001FAFF'   # Emoji 主体（含 💦 U+1F4A6）
    '\U00002600-\U000027BF'   # 杂项符号 + 装饰符号（含 ❤ ✅ 等）
    '\U0001F1E6-\U0001F1FF'   # 区域指示符（国旗）
    '\U0000FE00-\U0000FE0F'   # 变体选择符
    '\U0000200D'              # 零宽连接符 ZWJ
    '\U000020E3'              # 键帽 combining enclosing keycap
    '\U00002B00-\U00002BFF'   # 其他符号与箭头
    '\U00002190-\U000021FF'   # 箭头（部分表情会带）
    '\U0001F900-\U0001F9FF'   # 补充符号（已在主体范围内，冗余但明确）
    ']+'
)


def safe_remote_name(name: str) -> str:
    """把文件名里百度网盘不接受的字符去掉，得到一个可上传的名字。

    只清洗**远程**名字，本地文件名保持不变（继续留档）。
    """
    if not name:
        return 'unnamed'
    cleaned = _EMOJI_RE.sub('', name)
    # 顺带剔除 _EMOJI_RE 未覆盖的非 BMP 字符（数学粗体/斜体字母、CJK 扩展 B 等），
    # 保证 has_bad_remote_chars(safe_remote_name(x)) 恒为 False。
    cleaned = ''.join(c for c in cleaned if ord(c) <= 0xFFFF)
    # 去掉 emoji 后可能留下多余空格/括号前的空格，收拾一下
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    cleaned = re.sub(r'([（(])\s+', r'\1', cleaned)
    cleaned = re.sub(r'\s+([）)])', r'\1', cleaned)
    # 保留扩展名，避免全被清空
    stem, dot, ext = cleaned.rpartition('.')
    if not dot:
        stem, ext = cleaned, ''
    if not stem.strip():
        stem = 'unnamed'
    return f'{stem}.{ext}' if ext else stem


def has_bad_remote_chars(name: str) -> bool:
    """名字里有没有百度开放平台会拒绝的字符（非 BMP / emoji）。"""
    return bool(_EMOJI_RE.search(name)) or any(ord(c) > 0xFFFF for c in name)


class SubprocessUploader:
    """通过子进程调用外部程序上传（网盘归档用 rclone，也可以接任意自定义命令）。

    魔改点（相对原版）：
      1. 原版直接把子进程 stdout/stderr 交给父进程，出错时日志里看不到任何原因，
         只知道 "return code: 1"。现在把输出重定向到临时文件，失败时把尾部内容带进错误信息。
      2. 原版命令不存在时抛 FileNotFoundError，会被上层当成未知异常；现在会给出明确提示。
      3. 成功时报告耗时，方便判断上传是否真的在跑。
    """

    def __init__(self, **kwargs) -> None:
        import threading
        self._lock = threading.Lock()
        self.procs = {}
        self.logger = logging.getLogger(__name__)

    # rclone 里「整目录传输」的子命令 → 「指定目标名传输」的对应子命令
    #   copy → copyto   （上传后保留本地）
    #   move → moveto   （上传后删本地）
    # ⚠️ 必须两个都覆盖：漏掉 move 时带 emoji 的文件名不会被清洗 → 百度返回
    # errno -7，但 rclone 退出码仍是 0 → DMR 判成功；而 move 的语义是传完删源，
    # 结果**本地和云端同时没有**（比 copy 漏清洗更严重）。2026-10-05 审查发现。
    _TO_SINGLE_TARGET = {'copy': 'copyto', 'move': 'moveto'}

    @staticmethod
    def _sanitize_remote_path(dst: str):
        """把远程路径的**每一段**都清洗干净，返回 (新路径, [(旧段, 新段), ...])。

        ⚠️ 2026-11-18：原实现只清洗文件名，**没管目录名**。生产实测
        ``🐈小鱼`` 三段的弹幕版全部上传失败，rclone 报
        ``Update mkParentDir failed: 500 Internal Server Error`` ——
        百度网盘 API 连"创建含 emoji 的目录"都拒绝。文件名改干净了，
        父目录还是 ``🐈小鱼``，于是每次都死在 mkdir 上，重试 3 轮后放弃，
        成品永久滞留本地（既不补传也不被 24h 清理）。

        ``cd2:`` 这种 remote 前缀必须原样保留，只清洗冒号后面的路径段。
        """
        remote, sep, path = dst.partition(':')
        if not sep:
            remote, path = '', dst
        changed = []
        out = []
        for part in path.split('/'):
            if part and has_bad_remote_chars(part):
                safe = safe_remote_name(part)
                if safe != part:
                    changed.append((part, safe))
                out.append(safe)
            else:
                out.append(part)
        new_path = '/'.join(out)
        return (f'{remote}:{new_path}' if sep else new_path), changed

    def _sanitize_rclone_copy(self, cmds: list, file) -> list:
        """把 rclone 命令的远程目标路径清洗干净。

        三种情形：
          · ``copy|move <src> <dst目录>``，文件名含 emoji → 改写成
            ``copyto|moveto <src> <干净目录>/<干净文件名>``；
          · 只有目录段含 emoji → 保留子命令，只替换目标路径；
          · ``copyto|moveto <src> <完整路径>`` → 清洗整个目标路径。

        其它情况原样返回。
        """
        try:
            if len(cmds) < 4:
                return cmds
            if not os.path.basename(str(cmds[0])).lower().startswith('rclone'):
                return cmds
            sub = str(cmds[1])
            src, dst = str(cmds[2]), str(cmds[3])
            new_dst, dir_changes = self._sanitize_remote_path(dst)
            if dir_changes:
                pairs = '; '.join(f'{a} -> {b}' for a, b in dir_changes)
                self.logger.warning(
                    f'远程目录名含 emoji（百度网盘 API 拒绝创建这类目录，'
                    f'mkParentDir 会 500），已自动改名: {pairs}')

            if sub not in self._TO_SINGLE_TARGET:
                # copyto / moveto：目标就是完整路径，清洗完直接替换
                if sub in ('copyto', 'moveto') and dir_changes:
                    return [cmds[0], sub, src, new_dst] + list(cmds[4:])
                return cmds

            remote_name = os.path.basename(src.replace('\\', '/'))
            if not has_bad_remote_chars(remote_name):
                if dir_changes:
                    return [cmds[0], sub, src, new_dst] + list(cmds[4:])
                return cmds

            safe = safe_remote_name(remote_name)
            target = new_dst.rstrip('/') + '/' + safe
            single = self._TO_SINGLE_TARGET[sub]
            self.logger.warning(
                f'远程文件名含 emoji（百度网盘 API 会拒绝），已自动改名为: '
                f'{remote_name}  ->  {safe}  （子命令 {sub} → {single}）'
            )
            return [cmds[0], single, src, target] + list(cmds[4:])
        except Exception as e:
            self.logger.debug(f'文件名清洗跳过（不影响上传）: {e}')
            return cmds

    @staticmethod
    def _resolve_exe(prog):
        """把命令名解析成绝对路径（rclone 可能不在 PATH 里）。

        ⚠️ 2026-11-02：本机的 rclone 装在
            C:\\User Program Files\\rclone-v1.75.1\\rclone.exe
        这种非标准目录，进程 PATH 里没有。直接 Popen(['rclone']) 会
        FileNotFoundError，而用户看到的是"上传失败"。
        现在统一走 ToolsList 的定位（环境变量 / tools\\ / PATH / 注册表）。
        """
        base = os.path.basename(str(prog)).lower()
        if base.startswith('rclone'):
            from DMR.utils.toolsmgr import ToolsList
            return ToolsList.get('rclone') or prog
        return prog

    def call_subprocess(self, file, command, timeout=None, **kwargs):
        src_path = getattr(file, 'path', None)
        if not src_path or not os.path.exists(src_path):
            return False, f'本地文件不存在，跳过上传: {src_path}'

        cmds = [replace_keywords(str(x), file) for x in command]

        # 命令名 → 绝对路径
        cmds[0] = self._resolve_exe(cmds[0])

        # ── 兜底：把远程文件名里的 emoji 去掉 ──────────────────────────
        # 背景（2026-10-05 实测）：百度网盘开放平台 API 拒绝含 emoji 的路径，
        # 返回 errno -7；而 CD2 WebDAV 收到 PUT 会先回 2xx（落暂存后异步上传），
        # 所以 **rclone 退出码是 0**，DMR 会误判成功 → 静默丢失。
        # rclone 的 `copy` 不改名，必须换成 `copyto <源> <目标目录>/<干净文件名>`。
        cmds = self._sanitize_rclone_copy(cmds, file)

        effective_timeout = timeout
        if not effective_timeout or effective_timeout <= 0:
            try:
                size_mb = os.path.getsize(file.path) / 1048576.0
            except OSError:
                size_mb = 0.0
            # 保底 30 分钟，按 15 秒/MB 放宽，避免大文件被误杀的同时杜绝 CD2 挂死永久占队列
            effective_timeout = max(1800, int(size_mb * 15))

        self.logger.debug(f'Subprocess uploader (timeout={effective_timeout}s): {cmds}')

        with tempfile.TemporaryFile() as logfile:
            try:
                proc = subprocess.Popen(cmds, stdout=logfile, stderr=subprocess.STDOUT)
            except FileNotFoundError as e:
                # 最常见：命令不在 PATH 里（例如没装 rclone / 名字写错）
                return False, f'无法启动 {cmds[0]}: {e}'

            with self._lock:
                self.procs[proc.pid] = proc
            status, message = False, ''
            start = time.time()
            try:
                proc.wait(timeout=effective_timeout)
                elapsed = time.time() - start
                status = proc.returncode == 0
                if status:
                    message = f'{cmds[0]} 上传成功，耗时 {elapsed:.1f}s: {file.path}'
                else:
                    message = (f'{cmds[0]} 返回码 {proc.returncode}（耗时 {elapsed:.1f}s）: '
                               f'{self._tail(logfile)}')
            except subprocess.TimeoutExpired:
                status = False
                proc.kill()
                message = f'{cmds[0]} 超时（{effective_timeout}s）被终止: {self._tail(logfile)}'
            finally:
                # ⚠️ 2026-12-07 修（审查 P2）：原来只 pop 登记、不管子进程死活。
                #    wait() 若抛的是 TimeoutExpired 之外的异常（KeyboardInterrupt /
                #    线程被中断 / 上层主动放弃），子进程会继续跑成孤儿：继续占着
                #    带宽上传，而 DMR 那边已经判它失败并可能重试 → 重复上传。
                #    这里统一收尾：还活着就 kill，并 wait 一下让句柄立刻释放。
                if proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=5)
                    except Exception as e:                        # noqa: BLE001
                        self.logger.debug(f'回收上传子进程 {proc.pid} 失败: {e}')
                with self._lock:
                    self.procs.pop(proc.pid, None)
            return status, message

    @staticmethod
    def _tail(logfile, max_bytes: int = 2000) -> str:
        """读取子进程输出的尾部，用于报错时给出可读原因。"""
        try:
            logfile.seek(0, 2)
            size = logfile.tell()
            logfile.seek(max(0, size - max_bytes))
            text = logfile.read().decode('utf-8', errors='replace').strip()
            return text or '(子进程没有任何输出)'
        except Exception as e:
            return f'(读取子进程输出失败: {e})'

    def upload(self, files: list[VideoInfo], **kwargs):
        if not isinstance(files, list):
            files = [files]

        status, message = True, ''
        for file in files:
            try:
                sts, msg = self.call_subprocess(file, **kwargs)
                status = status and sts
                if sts:
                    message += f'File {file.path} upload success.\n'
                else:
                    message += f'File {file.path} upload failed: {msg}\n'
            except Exception as e:
                status = False
                message += f'File {file.path} upload raise an error: {e}\n'

        return status, message.strip()

    def stop(self):
        with self._lock:
            items = list(self.procs.items())
        for pid, proc in items:
            try:
                proc.kill()
            except Exception as e:
                self.logger.error(f'Error stopping process {pid}: {e}')
