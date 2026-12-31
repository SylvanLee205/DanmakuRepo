# -*- coding: utf-8 -*-
"""运行环境查询与组件安全更新（FFmpeg / Python pip 依赖）。

设计原则：
1. 本模块无任何 import 副作用，可被 CLI 直接运行，也可由 WebUI 按文件路径加载。
2. 仅允许更新 FFmpeg（落盘到 ``tools/`` 并自动验版、备份旧版）与 ``requirements.txt`` 中的 pip 依赖。
3. 不在运行中的进程里原地替换 Python 解释器主版本（主版本升级应重建 ``.venv``）。
4. 非 Windows 平台（如 Kubuntu / macOS）下不强行覆盖系统二进制，仅输出包管理器更新命令。
"""
from __future__ import annotations

import argparse
import importlib.metadata
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import zipfile
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    sys.stdout.reconfigure(errors='replace')
    sys.stderr.reconfigure(errors='replace')
except Exception:
    pass

# Windows FFmpeg 下载源策略：优先 BtbN GPL 稳定分支（含 schannel / libsvtav1 / libvpl / libass / libopus），
# 其次 BtbN master GPL，最后兜底 gyan.dev full。
FFMPEG_WIN_URLS = (
    'https://github.com/BtbN/FFmpeg-Builds/releases/latest/download/ffmpeg-master-latest-win64-gpl.zip',
    'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-full.zip',
)


def _resolve_btbn_gpl_urls() -> list[str]:
    """查询 BtbN 最新 release，把最高版本的 ``n*-latest-win64-gpl*.zip`` 排在首位。"""
    urls: list[str] = []
    try:
        import requests
        r = requests.get(
            'https://api.github.com/repos/BtbN/FFmpeg-Builds/releases/latest',
            timeout=15,
            headers={'Accept': 'application/vnd.github+json'},
        )
        r.raise_for_status()
        assets = (r.json() or {}).get('assets') or []
        stable = []
        for a in assets:
            name = str(a.get('name') or '')
            dl = str(a.get('browser_download_url') or '')
            m = re.match(r'^ffmpeg-n(\d+)\.(\d+)-latest-win64-gpl(?:-\d+\.\d+)?\.zip$', name)
            if m and dl:
                stable.append(((int(m.group(1)), int(m.group(2))), dl))
        stable.sort(key=lambda x: x[0], reverse=True)
        for _ver, dl in stable[:1]:
            urls.append(dl)
    except Exception:
        pass
    for u in FFMPEG_WIN_URLS:
        if u not in urls:
            urls.append(u)
    return urls


def _probe_version_line(exe_path: str, args: list[str], timeout: int = 8) -> str:
    """运行 ``<exe> <args>`` 返回首行版本信息（无窗口、无 stdin）。"""
    if not exe_path:
        return ''
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    try:
        r = subprocess.run(
            [exe_path] + list(args),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            creationflags=flags,
        )
    except Exception:
        return ''
    text = (r.stdout or r.stderr or '').strip()
    if not text:
        return ''
    first = text.splitlines()[0].strip()
    return first[:160]


def _probe_full_output(exe_path: str, args: list[str], timeout: int = 12) -> tuple[int, str]:
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    try:
        r = subprocess.run(
            [exe_path] + list(args),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            creationflags=flags,
        )
        return r.returncode, ((r.stdout or '') + '\n' + (r.stderr or ''))
    except Exception as e:
        return -1, f'{type(e).__name__}: {e}'


def _is_under_dir(path: str, base_dir: str) -> bool:
    try:
        norm_p = os.path.normcase(os.path.abspath(path))
        norm_b = os.path.normcase(os.path.abspath(base_dir))
        return os.path.commonpath([norm_p, norm_b]) == norm_b
    except Exception:
        return False


def collect_runtime_env(root: str = ROOT, refresh: bool = False) -> dict:
    """采集当前 Python / FFmpeg / FFprobe / Rclone 版本与实际路径。"""
    from DMR.utils import toolsmgr

    if refresh:
        toolsmgr._FOUND.clear()

    tools_dir = os.path.join(root, 'tools')
    probes = {
        'ffmpeg': ['-version'],
        'ffprobe': ['-version'],
        'rclone': ['version'],
    }
    tools_info = {}
    for name, args in probes.items():
        path = toolsmgr.find_tool(name) or ''
        ver = _probe_version_line(path, args) if path else ''
        tools_info[name] = {
            'found': bool(path),
            'path': path,
            'version': ver,
            'in_project_tools': bool(path and _is_under_dir(path, tools_dir)),
        }

    return {
        'ok': True,
        'checked_at': time.time(),
        'platform': {
            'system': platform.system(),
            'release': platform.release(),
            'machine': platform.machine(),
            'is_windows': sys.platform == 'win32',
        },
        'python': {
            'version': platform.python_version(),
            'executable': sys.executable,
            'recommended_range': '3.9 ~ 3.13',
        },
        'tools': tools_info,
    }


def _find_busy_tool_pids(tools_dir: str) -> list[tuple[int, str]]:
    """检查是否有运行中的 ffmpeg/ffprobe 正在占用 ``tools/`` 下目标文件。"""
    try:
        import psutil
    except ImportError:
        return []
    targets = {
        os.path.normcase(os.path.abspath(os.path.join(tools_dir, 'ffmpeg.exe'))),
        os.path.normcase(os.path.abspath(os.path.join(tools_dir, 'ffprobe.exe'))),
    }
    busy = []
    for proc in psutil.process_iter(['pid', 'name', 'exe']):
        try:
            name = (proc.info.get('name') or '').lower()
            if name not in ('ffmpeg.exe', 'ffprobe.exe'):
                continue
            exe = proc.info.get('exe') or ''
            if exe and os.path.normcase(os.path.abspath(exe)) in targets:
                busy.append((int(proc.info['pid']), name))
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return busy


def _download_file(url: str, dst: str) -> None:
    import requests

    part = dst + '.part'
    with requests.get(url, stream=True, timeout=60, allow_redirects=True) as r:
        r.raise_for_status()
        total = int(r.headers.get('Content-Length') or 0)
        got = 0
        last_pct = -10
        with open(part, 'wb') as f:
            for chunk in r.iter_content(256 * 1024):
                if not chunk:
                    continue
                f.write(chunk)
                got += len(chunk)
                if total > 0:
                    pct = int(got * 100 / total)
                    if pct >= last_pct + 10 or pct == 100:
                        print(f'  下载进度: {pct:3d}% ({got / 1048576:.1f} / {total / 1048576:.1f} MB)', flush=True)
                        last_pct = pct
    os.replace(part, dst)


def _verify_staged_ffmpeg(ff_path: str, fp_path: str) -> tuple[bool, str]:
    rc1, out1 = _probe_full_output(ff_path, ['-version'])
    low1 = out1.lower()
    if rc1 != 0 or 'ffmpeg version' not in low1:
        return False, 'ffmpeg -version 校验失败'
    missing = [feat for feat in ('libass', 'libopus') if feat not in low1]
    if missing:
        return False, f'新 ffmpeg 构建缺少必要组件：{", ".join(missing)}'

    rc2, out2 = _probe_full_output(fp_path, ['-version'])
    if rc2 != 0 or 'ffprobe version' not in out2.lower():
        return False, 'ffprobe -version 校验失败'

    # 极速录流链路模拟校验（确保 -c copy -f mpegts 基本工作正常）
    rc3, out3 = _probe_full_output(
        ff_path,
        ['-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
         '-i', 'anullsrc=r=8000:d=0.05', '-c', 'copy', '-f', 'mpegts', os.devnull],
    )
    if rc3 != 0:
        return False, f'新 ffmpeg 基础录流模拟校验失败：{out3.strip()[:160]}'

    for opt_feat, tip in (('libsvtav1', '缺少 SVT-AV1 软编'), ('schannel', '非 Windows 原生 schannel TLS，改为 gnutls/其他')):
        if opt_feat not in low1:
            print(f'  [提示] 新构建不含 {opt_feat}（{tip}）', flush=True)

    new_ver = out1.strip().splitlines()[0].strip() if out1.strip() else '未知版本'
    return True, new_ver


def update_ffmpeg(
    root: str = ROOT,
    *,
    dry_run: bool = False,
    platform_name: str | None = None,
    download_fn=None,
) -> int:
    """安全更新 FFmpeg/FFprobe（Windows 优先落盘到 ``tools/``，其他平台给包管理器指引）。"""
    plat = platform_name if platform_name is not None else sys.platform
    env_before = collect_runtime_env(root, refresh=True)
    old_ff = env_before['tools']['ffmpeg']
    print(f'当前 FFmpeg: {old_ff["version"] or "未找到"}', flush=True)
    if old_ff['path']:
        print(f'当前路径:   {old_ff["path"]}', flush=True)

    if plat != 'win32':
        print('\n非 Windows 平台不直接覆盖二进制，请使用系统包管理器更新：', flush=True)
        if plat == 'darwin':
            print('  brew update && brew upgrade ffmpeg', flush=True)
        else:
            print('  sudo apt update && sudo apt install --only-upgrade ffmpeg', flush=True)
        return 0

    tools_dir = os.path.join(root, 'tools')
    os.makedirs(tools_dir, exist_ok=True)
    busy = _find_busy_tool_pids(tools_dir)
    if busy:
        desc = ', '.join(f'{n}(PID {pid})' for pid, n in busy)
        print(f'\n[中止] 检测到 tools/ 下的 FFmpeg 正在被占用：{desc}', flush=True)
        print('请等待当前录制/渲染空闲后再重试更新。', flush=True)
        return 1

    if dry_run:
        print('\n[预览模式] 将按顺序尝试以下下载源并安装到 tools/（不修改现有文件）：', flush=True)
        for u in FFMPEG_WIN_URLS:
            print(f'  - {u}', flush=True)
        return 0

    ts = datetime.now().strftime('%Y%m%d-%H%M%S')
    stage_dir = os.path.join(root, '.temp', f'ffmpeg_update_{ts}')
    os.makedirs(stage_dir, exist_ok=True)
    zip_path = os.path.join(stage_dir, 'ffmpeg.zip')
    dl = download_fn or _download_file

    try:
        downloaded = False
        candidate_urls = _resolve_btbn_gpl_urls() if download_fn is None else list(FFMPEG_WIN_URLS)
        for url in candidate_urls:
            print(f'\n正在下载: {url}', flush=True)
            try:
                dl(url, zip_path)
                downloaded = True
                break
            except Exception as e:
                print(f'  下载失败（{type(e).__name__}: {e}），尝试下一个源…', flush=True)
        if not downloaded:
            print('\n[失败] 所有 FFmpeg 下载源均失败，未修改现有文件。', flush=True)
            return 1

        print('\n正在解压并校验新构建…', flush=True)
        extracted = {}
        try:
            with zipfile.ZipFile(zip_path) as zf:
                for member in zf.namelist():
                    base = os.path.basename(member).lower()
                    if base in ('ffmpeg.exe', 'ffprobe.exe'):
                        dst = os.path.join(stage_dir, base)
                        with zf.open(member) as src, open(dst, 'wb') as out:
                            shutil.copyfileobj(src, out)
                        extracted[base] = dst
        except Exception as e:
            print(f'[失败] 解压失败：{e}', flush=True)
            return 1

        if 'ffmpeg.exe' not in extracted or 'ffprobe.exe' not in extracted:
            print('[失败] 压缩包里缺少 ffmpeg.exe 或 ffprobe.exe，未修改现有文件。', flush=True)
            return 1

        ok, detail = _verify_staged_ffmpeg(extracted['ffmpeg.exe'], extracted['ffprobe.exe'])
        if not ok:
            print(f'[失败] 新版本校验未通过：{detail}（未修改现有文件）', flush=True)
            return 1

        # 自动备份 tools/ 下已有的旧版本
        existing = [n for n in ('ffmpeg.exe', 'ffprobe.exe') if os.path.isfile(os.path.join(tools_dir, n))]
        backup_dir = ''
        if existing:
            backup_dir = os.path.join(root, 'backups', 'tools_backup', f'ffmpeg-{ts}')
            os.makedirs(backup_dir, exist_ok=True)
            for n in existing:
                shutil.copy2(os.path.join(tools_dir, n), os.path.join(backup_dir, n))
            print(f'已备份旧版到: {backup_dir}', flush=True)

        try:
            for n in ('ffmpeg.exe', 'ffprobe.exe'):
                os.replace(extracted[n], os.path.join(tools_dir, n))
        except PermissionError as e:
            print(f'[失败] 目标文件被占用，无法替换：{e}（请等录制/渲染空闲后重试）', flush=True)
            return 1

        print('\n✅ FFmpeg 更新完成！', flush=True)
        print(f'  旧版本: {old_ff["version"] or "无"}', flush=True)
        print(f'  新版本: {detail}', flush=True)
        print(f'  安装至: {os.path.join(tools_dir, "ffmpeg.exe")}', flush=True)
        print('  回滚提示: 如需退回系统 PATH 版本，删除 tools/ffmpeg.exe 与 tools/ffprobe.exe 后重启即可。', flush=True)
        print('  请点击「重启 DMR 生效」加载新版本。', flush=True)
        return 0
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def _installed_versions() -> dict[str, str]:
    out = {}
    for dist in importlib.metadata.distributions():
        name = (dist.metadata.get('Name') or '').strip().lower()
        if name:
            out[name] = dist.version
    return out


def update_pip_deps(root: str = ROOT, *, dry_run: bool = False) -> int:
    """升级 ``requirements.txt`` 中的 Python 依赖包（不替换 Python 解释器本体）。"""
    req_path = os.path.join(root, 'requirements.txt')
    if not os.path.isfile(req_path):
        print(f'[失败] 找不到 {req_path}', flush=True)
        return 1

    cmd = [
        sys.executable, '-m', 'pip', 'install',
        '--upgrade', '--disable-pip-version-check',
        '-r', req_path,
    ]
    print(f'Python 解释器: {platform.python_version()} ({sys.executable})', flush=True)
    if dry_run:
        print(f'[预览模式] 将执行: {" ".join(cmd)}', flush=True)
        return 0

    before = _installed_versions()
    print('正在升级 requirements.txt 中的依赖包…\n', flush=True)
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            creationflags=flags,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            print(line, end='', flush=True)
        rc = proc.wait()
    except Exception as e:
        print(f'\n[失败] 执行 pip 异常：{type(e).__name__}: {e}', flush=True)
        return 1

    if rc != 0:
        print(f'\n[失败] pip 退出码 {rc}，请检查上方报错。', flush=True)
        return rc

    after = _installed_versions()
    changed = [
        (k, before.get(k, '未安装'), v)
        for k, v in sorted(after.items())
        if before.get(k) != v
    ]
    if changed:
        print(f'\n✅ 共更新/新增 {len(changed)} 个依赖包：', flush=True)
        for k, old_v, new_v in changed:
            print(f'  - {k}: {old_v} -> {new_v}', flush=True)
    else:
        print('\n✅ 所有依赖包均已是最新兼容版本，无需升级。', flush=True)
    print('请点击「重启 DMR 生效」让新依赖生效。', flush=True)
    return 0


def _print_status(root: str) -> int:
    info = collect_runtime_env(root, refresh=True)
    print(f'系统平台: {info["platform"]["system"]} {info["platform"]["release"]} ({info["platform"]["machine"]})')
    print(f'Python:   {info["python"]["version"]} ({info["python"]["executable"]})  [兼容范围: {info["python"]["recommended_range"]}]')
    for key in ('ffmpeg', 'ffprobe', 'rclone'):
        item = info['tools'][key]
        src = 'tools/' if item['in_project_tools'] else '系统 PATH / 自动探测'
        if item['found']:
            print(f'{key:8s}: {item["version"] or "可用"}  [{src}]  {item["path"]}')
        else:
            print(f'{key:8s}: 未找到')
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='DanmakuRepo 运行环境检测与组件更新')
    ap.add_argument('--status', action='store_true', help='查看当前 Python / FFmpeg / Rclone 版本与路径')
    ap.add_argument('--update-ffmpeg', action='store_true', help='安全更新 FFmpeg/FFprobe（Windows 写入 tools/）')
    ap.add_argument('--update-deps', action='store_true', help='升级 requirements.txt 中的 Python 依赖包')
    ap.add_argument('--dry-run', action='store_true', help='只预览，不执行下载或安装')
    args = ap.parse_args(argv)

    if args.update_ffmpeg:
        return update_ffmpeg(ROOT, dry_run=args.dry_run)
    if args.update_deps:
        return update_pip_deps(ROOT, dry_run=args.dry_run)
    return _print_status(ROOT)


if __name__ == '__main__':
    raise SystemExit(main())
