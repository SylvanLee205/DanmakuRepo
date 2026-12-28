# -*- coding: utf-8 -*-
"""动态探测并打开 DanmakuRepo WebUI。

不硬编码任何 IP、域名或端口：
  1. 端口从 ``configs/global.yml`` 的 ``webservice_kernel_args.port`` 读取（默认 5000）；
  2. 若本机运行了 Tailscale 且 ``tailscale serve`` 已开启，自动拼接 HTTPS 域名（手机/Mac 首选）；
  3. 同步尝试解析 Tailscale IPv4 备用地址。

用法：
    python tools/open_webui.py              # 自动探测并在浏览器打开本机地址
    python tools/open_webui.py --https      # 优先打开 Tailscale HTTPS 域名
    python tools/open_webui.py --print-only # 只打印地址，不打开浏览器
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='动态探测并打开 DanmakuRepo WebUI')
    ap.add_argument('--print-only', action='store_true', help='只打印地址，不打开浏览器')
    ap.add_argument('--https', action='store_true', help='优先打开 Tailscale HTTPS 地址')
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
        print(f'\n[提示] 本机端口 {urls["port"]} 当前未监听，请先启动 DMR（DMR-启动）。')
        return 1

    target = urls['https'] if (args.https and urls['https']) else urls['best_local']
    print(f'\n正在打开: {target}')
    webbrowser.open(target)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
