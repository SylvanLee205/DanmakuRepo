# -*- coding: utf-8 -*-
"""独立 WebUI：不依赖 DMR 主进程的「加主播 / 任务管理」控制台。

为什么需要它
------------
「加主播」在实现上只是往 ``configs/`` 写一个 yml，DMR 的 ``Config.check_update()``
会在下一个检查周期（约 10 秒）自动加载 —— **全程不需要 DMR 进程参与**。

所以录着播、不方便重启 DMR 的时候，或者 DMR 挂了/在维护的时候，
依然可以加主播。这个脚本就是把那条路径单独拎出来。

和 DMR 内置 webservice 的关系
----------------------------
* 两者是**同一份代码**（都走 ``DMR.WebService.webapi.WebApi``），页面完全一样。
* 区别只有一个：这里 ``engine=None``，所以「概况」页看不到录制进度
  （录制进度只有主进程知道）。加主播、任务管理、配置编辑全都正常。
* **端口不要和主进程撞**。DMR 的 webservice 默认用 ``global.yml`` 里
  配的 5000；这里的默认是 5001，两者可以同时跑。

用法：
    .venv\\Scripts\\python.exe tools\\webui_standalone.py
    .venv\\Scripts\\python.exe tools\\webui_standalone.py --port 5002
    .venv\\Scripts\\python.exe tools\\webui_standalone.py --host 127.0.0.1

口令与绑定地址默认取 ``configs/global.yml`` 的 ``webservice_kernel_args``，
所以不用在这里再写一遍密码。命令行可覆盖。
"""
import argparse
import os
import queue
import socket
import sys

UP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if UP not in sys.path:
    sys.path.insert(0, UP)

# 控制台可能是 GBK，中文 print 会 UnicodeEncodeError 直接崩
# （项目里 stop_dmr.py / add_room.py 都栽过，见它们的注释）
try:
    sys.stdout.reconfigure(errors='replace')
    sys.stderr.reconfigure(errors='replace')
except Exception:
    pass

DEFAULT_PORT = 5001


def _load_webservice_args() -> dict:
    """从 global.yml 读 webservice 配置；读不到就用安全默认值。"""
    out = {}
    try:
        import yaml
        path = os.path.join(UP, 'configs', 'global.yml')
        with open(path, 'r', encoding='utf-8') as f:
            cfg = yaml.safe_load(f) or {}
        out = cfg.get('webservice_kernel_args') or {}
    except Exception as e:
        print('[警告] 读取 global.yml 失败（%s），使用默认配置' % e)
    return out


def _port_in_use(host: str, port: int) -> bool:
    """检查端口是否已被占用。

    ``host='0.0.0.0'`` 时探测 127.0.0.1 更有意义 —— Windows 上绑了
    0.0.0.0 的进程同样会占用 127.0.0.1，这样能准确发现主进程已占位。
    """
    probe = '127.0.0.1' if host in ('0.0.0.0', '') else host
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        return s.connect_ex((probe, port)) == 0
    except Exception:
        return False
    finally:
        s.close()


def main() -> int:
    ws = _load_webservice_args()

    ap = argparse.ArgumentParser(
        description='独立 WebUI（加主播 / 任务管理），不依赖 DMR 主进程')
    ap.add_argument('--host', default=ws.get('host') or '0.0.0.0',
                    help='绑定地址（默认取 global.yml，否则 0.0.0.0）')
    ap.add_argument('--port', type=int, default=DEFAULT_PORT,
                    help='监听端口（默认 %d，避开主进程的 5000）' % DEFAULT_PORT)
    ap.add_argument('--username', default=ws.get('username') or 'admin')
    ap.add_argument('--password', default=ws.get('password') or '',
                    help='默认取 global.yml 里的口令')
    ap.add_argument('--no-login', action='store_true',
                    help='关闭登录校验（只建议配合 --host 127.0.0.1 使用）')
    args = ap.parse_args()

    # 相对路径 'configs' 依赖 cwd，必须在 main.py 所在目录跑
    os.chdir(UP)

    password = str(args.password or '')
    if not password or password.lower() in ('admin', 'password'):
        print()
        print('  ✗ 没有可用的口令（global.yml 里 webservice_kernel_args.password'
              ' 未设置或是默认值）。')
        print('    独立控制台会改写 configs/，必须有口令保护。')
        print('    先填好 global.yml，或用 --password 传一个。')
        return 2

    if _port_in_use(args.host, args.port):
        print()
        print('  ✗ 端口 %d 已被占用。' % args.port)
        print('    如果 DMR 主进程已经启用了 webservice，直接用它的 5000 端口即可，')
        print('    不需要这个独立版。否则换一个端口，例如 --port 5002。')
        return 3

    from DMR.WebService.webapi import WebApi

    api = WebApi(
        (queue.Queue(), queue.Queue()),
        engine=None,                     # 关键：没有主进程，只有文件操作
        host=args.host,
        port=args.port,
        force_login=not args.no_login,
        username=args.username,
        password=password,
    )
    app = api.create_app()

    print()
    print('  DMR 独立控制台（加主播 / 任务管理）')
    print('  ' + '-' * 52)
    print('  监听: http://%s:%d' % (args.host, args.port))
    if args.host in ('0.0.0.0', ''):
        for ip in _local_ips():
            print('         http://%s:%d' % (ip, args.port))
    print('  说明: 「概况」页看不到录制进度（那要主进程），')
    print('        加主播 / 任务管理 / 配置编辑都正常。')
    print('  退出: Ctrl+C')
    print()
    # 不用 debug/reloader：reloader 会 fork 出第二个进程，重复绑端口
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False)
    return 0


def _local_ips() -> list:
    """列出本机可访问的 IPv4（含 Tailscale 的 100.x）。"""
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith('127.'):
                ips.append(ip)
    except Exception:
        pass
    # Tailscale 网卡的地址不一定出现在 hostname 解析里，单独补一次
    try:
        import subprocess
        ts = os.path.join(os.environ.get('ProgramFiles', r'C:\Program Files'),
                          'Tailscale', 'tailscale.exe')
        if os.path.exists(ts):
            out = subprocess.run([ts, 'ip', '-4'], capture_output=True,
                                 timeout=8, stdin=subprocess.DEVNULL)
            ip = out.stdout.decode('utf-8', 'replace').strip()
            if ip and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips


if __name__ == '__main__':
    sys.exit(main())
