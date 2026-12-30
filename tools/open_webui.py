# -*- coding: utf-8 -*-
"""动态探测并打开 DanmakuRepo WebUI（支持独立 App 桌面窗口与自动拉起）。

不硬编码任何 IP、域名或端口：
  1. 端口从 ``configs/global.yml`` 的 ``webservice_kernel_args.port`` 读取（默认 5000）；
  2. 若本机运行了 Tailscale 且 ``tailscale serve`` 已开启，自动拼接 HTTPS 域名（手机/Mac 首选）；
  3. ``--app`` 模式下，若服务未运行会自动拉起 ``Start_Render.bat`` 并以 Edge/Chrome 无地址栏窗口打开。

用法：
    python tools/open_webui.py              # 自动探测并在浏览器打开本机地址
    python tools/open_webui.py --app        # 独立桌面 App 窗口（未启动则自动拉起 DMR）
    python tools/open_webui.py --https      # 优先打开 Tailscale HTTPS 域名
    python tools/open_webui.py --print-only # 只打印地址，不打开浏览器
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import time
import webbrowser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    sys.stdout.reconfigure(errors='replace')
    sys.stderr.reconfigure(errors='replace')
except Exception:
    pass


def _read_port(root: str = ROOT) -> int:
    cfg_path = os.path.join(root, 'configs', 'global.yml')
    if not os.path.exists(cfg_path):
        return 5000
    try:
        import yaml
        with open(cfg_path, encoding='utf-8') as f:
            cfg = yaml.safe_load(f) or {}
        ws = cfg.get('webservice_kernel_args') or {}
        port = int(ws.get('port') or 5000)
        return port if 1 <= port <= 65535 else 5000
    except Exception:
        return 5000


def _discover_tailscale(port: int) -> tuple[str, str]:
    """返回 ``(https_url, ts_http_url)``，探测不到均返回空串。"""
    try:
        import importlib.util
        mod_path = os.path.join(ROOT, 'tools', 'webui_https.py')
        spec = importlib.util.spec_from_file_location('_dmr_webui_https', mod_path)
        if not spec or not spec.loader:
            return '', ''
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        exe = mod._tailscale()
        if not exe:
            return '', ''
        st = mod._status(exe) or {}
        self_info = st.get('Self') or {}
        dns = str(self_info.get('DNSName') or '').rstrip('.')
        ips = [str(x) for x in (self_info.get('TailscaleIPs') or []) if '.' in str(x)]
        ts_http = f'http://{ips[0]}:{port}/' if ips else ''
        https_url = ''
        if dns:
            try:
                _enabled, has_serve, _funnel = mod._serve_state(exe)
                if has_serve:
                    https_url = f'https://{dns}/'
            except Exception:
                pass
        return https_url, ts_http
    except Exception:
        return '', ''


def discover_webui_urls(root: str = ROOT, *, probe_tailscale: bool = True) -> dict:
    """探测当前可用的 WebUI 地址集合。"""
    port = _read_port(root)
    local_url = f'http://127.0.0.1:{port}/'
    https_url, ts_http_url = _discover_tailscale(port) if probe_tailscale else ('', '')
    return {
        'port': port,
        'local': local_url,
        'https': https_url,
        'ts_http': ts_http_url,
        'best_local': local_url,
        'best_remote': https_url or ts_http_url or local_url,
    }


def _port_listening(port: int, timeout: float = 0.8) -> bool:
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=timeout):
            return True
    except OSError:
        return False


def find_app_browser() -> str | None:
    """查找本机支持 ``--app=`` 独立窗口模式的 Chromium 系浏览器（Windows / Linux / macOS）。"""
    if sys.platform == 'win32':
        candidates = [
            shutil.which('msedge'),
            r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
            r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
            shutil.which('chrome'),
            r'C:\Program Files\Google\Chrome\Application\chrome.exe',
            r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
        ]
    elif sys.platform == 'darwin':
        candidates = [
            '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
            '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
            '/Applications/Chromium.app/Contents/MacOS/Chromium',
            shutil.which('google-chrome'),
            shutil.which('chromium'),
        ]
    else:
        candidates = [
            shutil.which('google-chrome'),
            shutil.which('chromium'),
            shutil.which('chromium-browser'),
            shutil.which('microsoft-edge'),
            '/usr/bin/google-chrome',
            '/usr/bin/chromium',
            '/usr/bin/chromium-browser',
            '/usr/bin/microsoft-edge',
        ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def build_app_launch_cmd(url: str, browser_exe: str | None = None) -> list[str] | None:
    """构造独立桌面窗口启动命令；找不到 Chromium 浏览器时返回 None。"""
    exe = browser_exe if browser_exe is not None else find_app_browser()
    if not exe:
        return None
    return [exe, f'--app={url}', '--window-size=1280,820']


def _ensure_dmr_running(port: int, wait_seconds: int = 25) -> bool:
    if _port_listening(port):
        return True
    if sys.platform == 'win32':
        bat = os.path.join(ROOT, 'Start_Render.bat')
        if not os.path.isfile(bat):
            return False
        print(f'[提示] 端口 {port} 未监听，正在自动启动 DMR...')
        sys_root = os.environ.get('SystemRoot') or r'C:\Windows'
        explorer = os.path.join(sys_root, 'explorer.exe')
        try:
            subprocess.Popen(
                [explorer if os.path.isfile(explorer) else 'explorer.exe', bat],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            print(f'[错误] 自动启动失败：{e}')
            return False
    else:
        start_sh = os.path.join(ROOT, 'start.sh')
        if not os.path.isfile(start_sh):
            return False
        print(f'[提示] 端口 {port} 未监听，正在后台启动 DMR（start.sh）...')
        try:
            subprocess.Popen(
                ['sh', start_sh, '--quiet'],
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as e:
            print(f'[错误] 自动启动失败：{e}')
            return False
    deadline = time.monotonic() + max(5, wait_seconds)
    while time.monotonic() < deadline:
        if _port_listening(port):
            print('  ✅ DMR 已启动就绪。')
            return True
        time.sleep(0.8)
    return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='动态探测并打开 DanmakuRepo WebUI')
    ap.add_argument('--print-only', action='store_true', help='只打印地址，不打开浏览器')
    ap.add_argument('--https', action='store_true', help='优先打开 Tailscale HTTPS 地址')
    ap.add_argument('--app', action='store_true', help='以独立桌面 App 窗口打开（无地址栏）')
    ap.add_argument('--no-autostart', action='store_true', help='服务未运行时不自动拉起 DMR')
    args = ap.parse_args(argv)

    urls = discover_webui_urls(ROOT)
    print(f'本机地址:       {urls["local"]}')
    if urls['https']:
        print(f'远程 HTTPS:     {urls["https"]}  （手机/Mac 首选）')
    if urls['ts_http']:
        print(f'Tailscale HTTP: {urls["ts_http"]}')

    if args.print_only:
        return 0

    if not _port_listening(urls['port']):
        if args.app and not args.no_autostart:
            if not _ensure_dmr_running(urls['port']):
                print(f'\n[提示] 端口 {urls["port"]} 仍未就绪，请检查日志 logs/。')
                return 1
        else:
            print(f'\n[提示] 本机端口 {urls["port"]} 当前未监听，请先启动 DMR。')
            return 1

    target = urls['https'] if (args.https and urls['https']) else urls['best_local']
    if args.app:
        cmd = build_app_launch_cmd(target)
        if cmd:
            print(f'\n正在以独立窗口打开: {target}')
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return 0

    print(f'\n正在打开: {target}')
    webbrowser.open(target)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
