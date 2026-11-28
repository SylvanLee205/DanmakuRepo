"""DMR 空闲重启守护：等到没有任何录制时，自动执行优雅重启。

为什么需要它
------------
`DMR/` 下的代码改动没有热加载，只能重启进程才生效。但白天/深夜随时有人开播，
手动挑窗口要么要一直盯着，要么会截断正在录的分段。这个脚本盯住"录制真的停了"
这个条件，等到了就自己调 `tools/restart_dmr.py` 走完整流程（停守护 → 优雅停
DMR → 清标志 → 重新拉起 → 验证）。

判据（三条全满足才算空闲）
--------------------------
1. `直播回放/**/[正在录制]*.ts` 一个都不剩；
2. 录制用 ffmpeg（命令行含 `-segment_time`）全部退出；
3. 连续 N 轮（默认 2 轮 × 30 秒）都是这样 —— 防平台抖动瞬间空窗。

渲染/上传还在跑时不会立刻重启（正在渲的会被杀掉，虽然源还在、下次启动
reconciler 会补派）：默认最多再等 20 分钟，超时就带着它们一起重启。

自保护
------
* 单实例锁：`logs/restart_when_idle.pid`；
* 已重启过就退出：DMR 主进程的创建时间晚于本脚本启动时间，说明期间已经
  重启过（比如你手动点了一次），不再重复断一次；
* 总等待上限 `--max-wait`（默认 0 = 不限）。

用法
----
    .venv\\Scripts\\python.exe tools\\restart_when_idle.py              # 前台跑（调试）
    .venv\\Scripts\\python.exe tools\\restart_when_idle.py --detach      # 后台脱离，关掉终端也不影响
    .venv\\Scripts\\python.exe tools\\restart_when_idle.py --status      # 看守护进程是否在跑 + 日志尾
    .venv\\Scripts\\python.exe tools\\restart_when_idle.py --dry-run     # 只看当前判定，不重启

    --interval 30    轮询秒数
    --confirm 2      连续空闲几轮才动手
    --render-wait 1200   渲染/上传最多等多少秒（0 = 不等，直接重启）
    --max-wait 0         整体最多守多少秒（0 = 不限）

日志：`logs/restart_when_idle.log`（追加，UTF-8）。
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_PATH = os.path.join(PROJECT_ROOT, 'logs', 'restart_when_idle.log')
PID_PATH = os.path.join(PROJECT_ROOT, 'logs', 'restart_when_idle.pid')
RESTART_SCRIPT = os.path.join(PROJECT_ROOT, 'tools', 'restart_dmr.py')

# Windows: 让子进程完全脱离父进程，关终端/父进程退出都不影响。
# 只加 DETACHED_PROCESS 是不够的：调用方（WorkBuddy 的 bash 任务、计划任务、
# 某些终端）会把子进程放进 Job Object，父进程一退出 Job 就关闭、子进程被
# 连带杀掉（2026-11-28 实测：PID 起来 10 秒内就没了，日志断在某一行）。
# 必须再加 CREATE_BREAKAWAY_FROM_JOB 才能真正脱离；Job 不允许 breakaway 时
# 会抛 OSError，那时退回计划任务（schtasks）启动。
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
TASK_NAME = 'DMRIdleRestart'

try:
    sys.stdout.reconfigure(errors='replace')
    sys.stderr.reconfigure(errors='replace')
except Exception:
    pass


# ----------------------------------------------------------------- args
def _flag(name):
    return name in sys.argv


def _opt(name, default):
    for i, a in enumerate(sys.argv):
        if a == name and i + 1 < len(sys.argv):
            try:
                return int(sys.argv[i + 1])
            except ValueError:
                pass
    return default


INTERVAL = _opt('--interval', 30)
CONFIRM = max(1, _opt('--confirm', 2))
RENDER_WAIT = _opt('--render-wait', 1200)
MAX_WAIT = _opt('--max-wait', 0)
DRY_RUN = _flag('--dry-run')
DETACH = _flag('--detach')
STATUS = _flag('--status')

# [正在录制] 文件多久没变化就算死文件。
# 真在录的时候 ffmpeg 每几秒就刷一次，15 分钟不动只可能是残留：
# 实测 2026-11-28 有个 0 字节的 [正在录制]test-...flv 留在 直播回放/ 根目录，
# 守护把它当成"一直在录"，永远等不到空闲 —— 重启也就永远不触发。
STALE_RECORDING_SECONDS = 900


# ----------------------------------------------------------------- log
def log(msg, echo=True):
    line = f'[{time.strftime("%m-%d %H:%M:%S")}] {msg}'
    if echo:
        print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


# ------------------------------------------------------- stop_dmr 复用
def load_stop_dmr():
    path = os.path.join(PROJECT_ROOT, 'tools', 'stop_dmr.py')
    spec = importlib.util.spec_from_file_location('dmr_stop_dmr', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def pids_render():
    """渲染用 ffmpeg：没有 -segment_time 的就是（本项目唯一的另一种 ffmpeg 用途）。"""
    try:
        import psutil
    except ImportError:
        return []
    out = []
    for p in psutil.process_iter(['pid', 'name', 'cmdline']):
        try:
            if (p.info['name'] or '').lower() != 'ffmpeg.exe':
                continue
            cmd = p.info['cmdline'] or []
            if any('-segment_time' in (a or '') for a in cmd):
                continue
            out.append(p.info['pid'])
        except Exception:
            continue
    return out


def pids_rclone():
    try:
        import psutil
    except ImportError:
        return []
    out = []
    for p in psutil.process_iter(['pid', 'name']):
        try:
            if (p.info['name'] or '').lower() == 'rclone.exe':
                out.append(p.info['pid'])
        except Exception:
            continue
    return out


def dmr_started_after(t0):
    """DMR 主进程是否在 t0 之后才启动（= 期间已经重启过）。"""
    try:
        import psutil
    except ImportError:
        return False
    for p in psutil.process_iter(['pid', 'name', 'cmdline', 'create_time']):
        try:
            if (p.info['name'] or '').lower() != 'python.exe':
                continue
            cmd = p.info['cmdline'] or []
            if not any(os.path.basename(str(a)).lower() == 'main.py' for a in cmd):
                continue
            return float(p.info['create_time']) > t0
        except Exception:
            continue
    return False


# ------------------------------------------------------------- 单实例
def _read_pid():
    try:
        with open(PID_PATH, encoding='utf-8') as f:
            return int(f.read().strip())
    except Exception:
        return 0


def _is_our_process(pid):
    try:
        import psutil
        if not psutil.pid_exists(pid):
            return False
        cmd = psutil.Process(pid).cmdline()
        return any('restart_when_idle' in (a or '') for a in cmd)
    except Exception:
        return False


def running_pid():
    pid = _read_pid()
    return pid if pid and _is_our_process(pid) else 0


# ------------------------------------------------------------ 状态汇总
def _is_stale_recording(path, size):
    """0 字节、或 15 分钟没被动过 —— 不是正在录的文件。"""
    try:
        if size <= 0:
            return True
        return (time.time() - os.path.getmtime(path)) > STALE_RECORDING_SECONDS
    except OSError:
        return True


def split_recordings(st):
    """st.recording_files() 返回 [(path, size)]，拆成（活着的, 死文件）。"""
    alive, stale = [], []
    for item in st.recording_files():
        path, size = item if isinstance(item, tuple) else (item, 0)
        (stale if _is_stale_recording(path, size) else alive).append(path)
    return alive, stale


def snapshot(st):
    parts, stale = split_recordings(st)
    rec_ff = st.pids_ff()
    render = pids_render()
    rc = pids_rclone()
    return parts, rec_ff, render, rc, stale


def describe(parts, rec_ff, render, rc, stale=()):
    bits = []
    if parts:
        bits.append(f'录制分段 {len(parts)} 个')
    if rec_ff:
        bits.append(f'录制 ffmpeg {len(rec_ff)} 个')
    if render:
        bits.append(f'渲染 {len(render)} 个')
    if rc:
        bits.append(f'上传 {len(rc)} 个')
    if stale:
        bits.append(f'忽略 {len(stale)} 个残留分段')
    return '，'.join(bits) if bits else '空闲'


# --------------------------------------------------------------- 主流程
def do_restart(reason):
    log(f'==> 开始重启（{reason}）')
    try:
        proc = subprocess.run(
            [sys.executable, RESTART_SCRIPT, '--timeout', '60'],
            cwd=PROJECT_ROOT, capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=900)
    except subprocess.TimeoutExpired:
        log('!! restart_dmr.py 超时（900 秒）没返回，放弃。请手动检查。')
        return False
    except Exception as e:                                       # noqa: BLE001
        log(f'!! 调用 restart_dmr.py 失败: {type(e).__name__}: {e}')
        return False

    out = (proc.stdout or '').strip()
    err = (proc.stderr or '').strip()
    for line in out.splitlines():
        log('   | ' + line, echo=False)      # 详细输出只进日志，不在终端刷屏
    if err:
        for line in err.splitlines():
            log('   ! ' + line, echo=False)

    ok = proc.returncode == 0
    log(f'==> 重启结束，退出码 {proc.returncode}（{"成功" if ok else "失败，看日志"}）')
    if not ok and out:
        # 失败时把最后几行打出来，方便一眼看到卡在哪
        for line in out.splitlines()[-6:]:
            log('   ' + line)
    return ok


def _spawn_via_schtasks(args):
    """兜底：用一个一次性计划任务把自己拉起来（计划任务本身在 Job 之外）。"""
    pythonw = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe')
    exe = pythonw if os.path.exists(pythonw) else sys.executable
    tr = f'"{exe}" "{os.path.abspath(__file__)}" ' + ' '.join(args)
    # /ST 必须在"现在"之后，否则 /Create 直接拒；建完马上 /Run，实际不等
    when = time.strftime('%H:%M', time.localtime(time.time() + 120))
    r = subprocess.run(['schtasks', '/Create', '/TN', TASK_NAME, '/TR', tr,
                        '/SC', 'ONCE', '/ST', when, '/F'],
                       capture_output=True, text=True, errors='replace')
    if r.returncode != 0:
        log(f'计划任务创建失败: {((r.stderr or r.stdout) or "").strip()[:200]}')
        return None
    r2 = subprocess.run(['schtasks', '/Run', '/TN', TASK_NAME],
                        capture_output=True, text=True, errors='replace')
    if r2.returncode != 0:
        log(f'计划任务启动失败: {((r2.stderr or r2.stdout) or "").strip()[:200]}')
        return None
    log(f'已通过计划任务 {TASK_NAME} 启动守护（拿不到 PID，用 --status 查）')
    return 0


def _spawn_detached(args):
    """起一个真正脱离调用方 Job 的进程。返回 PID，0 表示已启动但查不到 PID，None 表示失败。"""
    argv = [sys.executable, os.path.abspath(__file__), *args]
    try:
        logf = open(LOG_PATH, 'ab')
    except Exception:
        logf = subprocess.DEVNULL
    try:
        proc = subprocess.Popen(
            argv, cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL,
            stdout=logf, stderr=subprocess.STDOUT, close_fds=True,
            creationflags=(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                           | CREATE_BREAKAWAY_FROM_JOB))
        return proc.pid
    except OSError as e:
        log(f'breakaway 不可用（{e}），改用计划任务启动')
        return _spawn_via_schtasks(args)


def main():
    if STATUS:
        pid = running_pid()
        if pid:
            print(f'守护在跑，PID={pid}')
        else:
            print('守护没在跑')
        print(f'日志：{LOG_PATH}')
        try:
            with open(LOG_PATH, encoding='utf-8') as f:
                lines = f.readlines()[-12:]
            print('--- 最近日志 ---')
            for ln in lines:
                print('  ' + ln.rstrip())
        except FileNotFoundError:
            print('（还没有日志）')
        return 0

    if _flag('-h') or _flag('--help') or _flag('/?'):
        print(__doc__ or '')
        return 0

    # --detach：把自己以脱离模式再起一份，然后立刻退出
    if DETACH:
        pid = running_pid()
        if pid:
            print(f'已有守护在跑（PID={pid}），不重复启动。查状态：--status')
            return 1
        args = [a for a in sys.argv[1:] if a != '--detach']
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)

        child = _spawn_detached(args)
        if child is None:
            return 1
        if child == 0:                      # 计划任务方式，PID 查不到
            print(f'已通过计划任务后台启动。日志：{LOG_PATH}')
            print('查状态：.venv\\Scripts\\python.exe tools\\restart_when_idle.py --status')
            return 0
        # 等两秒确认它真的活下来了（Job 回收是延迟发生的）
        time.sleep(2)
        if _is_our_process(child):
            print(f'已后台启动守护，PID={child}。日志：{LOG_PATH}')
            print('查状态：.venv\\Scripts\\python.exe tools\\restart_when_idle.py --status')
            return 0
        print('后台进程起来就没了 —— 脱离失败。看日志：', LOG_PATH)
        return 1

    pid = running_pid()
    if pid:
        print(f'已有守护在跑（PID={pid}），本实例退出。')
        return 1

    try:
        with open(PID_PATH, 'w', encoding='utf-8') as f:
            f.write(str(os.getpid()))
    except Exception:
        pass

    t_start = time.time()
    st = load_stop_dmr()
    log('=' * 60)
    log(f'空闲重启守护启动 PID={os.getpid()}（间隔 {INTERVAL}s，确认 {CONFIRM} 轮，'
        f'渲染最多等 {RENDER_WAIT}s，总上限 {"不限" if MAX_WAIT <= 0 else str(MAX_WAIT) + "s"}）')

    idle_hits = 0
    busy_since = None        # 渲染/上传开始等待的时刻
    last_beat = 0.0
    try:
        while True:
            parts, rec_ff, render, rc, stale = snapshot(st)
            recording = bool(parts) or bool(rec_ff)

            if recording:
                idle_hits = 0
                busy_since = None
                if time.time() - last_beat >= 600:
                    last_beat = time.time()
                    log(f'  录制中（{describe(parts, rec_ff, render, rc, stale)}），继续等')
            else:
                idle_hits += 1
                if render or rc:
                    # 录制已停，但渲染/上传还没完 —— 给它们时间，别中途打断
                    if busy_since is None:
                        busy_since = time.time()
                        log(f'  录制已停，但{describe(parts, rec_ff, render, rc, stale)}，'
                            f'先等它跑完（上限 {RENDER_WAIT}s）')
                    waited = time.time() - busy_since
                    if RENDER_WAIT <= 0 or waited >= RENDER_WAIT:
                        log(f'  渲染/上传等了 {int(waited)}s 仍未结束，带着它们重启')
                        if do_restart('录制已停 + 渲染超时'):
                            return 0
                        log('  重启失败，30 秒后重试一次')
                        time.sleep(30)
                        if do_restart('重试'):
                            return 0
                        log('  二次失败，守护退出，请手动处理')
                        return 1
                    idle_hits = 0        # 还在忙，不算空闲轮次
                elif idle_hits >= CONFIRM:
                    if dmr_started_after(t_start):
                        log('  检测到 DMR 在守护启动后已重启过，无需再重启，退出。')
                        return 0
                    log(f'  连续 {idle_hits} 轮无录制、无渲染、无上传 —— 动手')
                    if DRY_RUN:
                        log('  --dry-run：本该重启，这里只打印，不做任何事')
                        return 0
                    if do_restart('无录制'):
                        return 0
                    log('  重启失败，30 秒后重试一次')
                    time.sleep(30)
                    if do_restart('重试'):
                        return 0
                    log('  二次失败，守护退出，请手动处理')
                    return 1
                elif idle_hits == 1:
                    log(f'  本轮空闲（{idle_hits}/{CONFIRM}），再确认一次')

            if MAX_WAIT > 0 and time.time() - t_start > MAX_WAIT:
                log(f'超过总上限 {MAX_WAIT}s 仍在录制，守护退出（未重启）。')
                return 1

            if DRY_RUN:
                log(f'  --dry-run：本轮判定 = {describe(parts, rec_ff, render, rc)}'
                    f'（空闲计数 {idle_hits}/{CONFIRM}），不再等')
                return 0

            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        log('收到中断，守护退出。')
        return 1
    finally:
        try:
            if _read_pid() == os.getpid():
                os.remove(PID_PATH)
        except Exception:
            pass


if __name__ == '__main__':
    sys.exit(main())
