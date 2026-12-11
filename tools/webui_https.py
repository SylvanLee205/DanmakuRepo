"""检查 / 配置 WebUI 的 HTTPS 访问（Tailscale 证书路线）。

为什么需要这个：

    iOS Safari 只在 **HTTPS** 站点提供钥匙串密码自动填充。
    明文 http:// 访问时，即使表单语义（name / autocomplete / label）
    全都写对了，系统也会屏蔽填充入口 —— 这是 iOS 的系统行为，
    任何前端写法都绕不过去。

    Tailscale 能给 tailnet 内的机器签发 Let's Encrypt 证书，
    域名形如 win-xxx.tailXXXX.ts.net，浏览器原生信任。
    拿到证书后 `tailscale serve` 就能把本机 5000 端口反代成 HTTPS，
    而且证书由 tailscaled 自动续期，不用管 90 天过期。

用法：

    python tools/webui_https.py            # 只体检，不改任何东西
    python tools/webui_https.py --serve    # 体检通过就执行 tailscale serve

前提（必须在 Tailscale 管理控制台里手工点开，CLI 改不了）：

    https://login.tailscale.com/admin/dns
      1) MagicDNS 已启用
      2) HTTPS Certificates → Enable HTTPS
         （会提示机器名会进公开的 Certificate Transparency 日志）

不用这个也能用 WebUI：登录页有「保持登录 30 天」，配合持久化的
会话密钥，手机上基本只需输一次口令。HTTPS 只是让它更进一步 ——
可以完全交给钥匙串。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys

ADMIN_DNS = 'https://login.tailscale.com/admin/dns'

# tailscale.exe 在 Windows 上的常见安装位置
_WIN_CANDIDATES = (
    r'C:\Program Files\Tailscale\tailscale.exe',
    r'C:\Program Files (x86)\Tailscale\tailscale.exe',
)


def _tailscale() -> str | None:
    exe = shutil.which('tailscale')
    if exe:
        return exe
    for p in _WIN_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


def _status(exe: str) -> dict | None:
    try:
        out = subprocess.run([exe, 'status', '--json'],
                             capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        print(f'  ✗ 调用 tailscale 失败：{e}')
        return None
    if out.returncode != 0:
        print('  ✗ tailscale 未运行或未登录。')
        return None
    try:
        return json.loads(out.stdout.decode('utf-8', 'replace'))
    except ValueError:
        print('  ✗ 无法解析 tailscale status --json 的输出。')
        return None


def _port_of(config_path: str) -> int:
    """从 global.yml 里读 WebUI 端口，读不到就用 5000。"""
    try:
        import yaml
        with open(config_path, encoding='utf-8') as f:
            cfg = yaml.safe_load(f) or {}
        ws = cfg.get('webservice_kernel_args') or {}
        return int(ws.get('port') or 5000)
    except Exception:                                    # noqa: BLE001
        return 5000


def main() -> int:
    ap = argparse.ArgumentParser(description='检查 WebUI 能否用 HTTPS 访问')
    ap.add_argument('--serve', action='store_true',
                    help='条件满足时执行 tailscale serve 反代本机 WebUI')
    ap.add_argument('--port', type=int, default=0,
                    help='WebUI 端口，默认从 configs/global.yml 读')
    args = ap.parse_args()

    up = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    port = args.port or _port_of(os.path.join(up, 'configs', 'global.yml'))

    print()
    print('  WebUI HTTPS 体检')
    print('  ' + '-' * 52)

    exe = _tailscale()
    if not exe:
        print('  ✗ 没找到 tailscale 命令。')
        print('    HTTPS 路线只对 Tailscale 内网访问有意义，跳过即可。')
        print()
        print('  替代方案：登录页勾「保持登录 30 天」，')
        print('  配合已持久化的会话密钥，手机上基本只需输一次口令。')
        return 1

    st = _status(exe)
    if not st:
        return 1

    self_node = st.get('Self') or {}
    dns_name = str(self_node.get('DNSName') or '').rstrip('.')
    if not dns_name:
        print('  ✗ 本机没有 MagicDNS 名称，无法签证书。')
        print(f'    去 {ADMIN_DNS} 启用 MagicDNS。')
        return 1
    print(f'  机器域名 : {dns_name}')

    cert_domains = st.get('CertDomains') or []
    if not cert_domains:
        print('  ✗ tailnet 没有启用 HTTPS 证书功能。')
        print()
        print('    这一步只能在管理控制台点开，命令行改不了：')
        print(f'      1) 打开 {ADMIN_DNS}')
        print('      2) 确认 MagicDNS 已启用')
        print('      3) HTTPS Certificates → Enable HTTPS')
        print('      4) 回来重跑本脚本')
        print()
        print('    不启用也完全能用：登录页勾「保持登录 30 天」即可。')
        return 2
    print(f'  证书域   : {", ".join(cert_domains)}')

    url = f'https://{dns_name}'
    print(f'  预期地址 : {url}')

    if not args.serve:
        print()
        print('  证书功能已启用。执行下面这条即可把 WebUI 暴露成 HTTPS：')
        print(f'    tailscale serve --bg {port}')
        print('  （加 --serve 重跑本脚本，我来执行）')
        return 0

    # --serve：反代本机端口。--bg 让它脱离当前终端常驻，机器重启后
    # 由 tailscaled 自己恢复，不需要额外做开机任务。
    try:
        r = subprocess.run([exe, 'serve', '--bg', str(port)],
                           capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print(f'  ✗ 执行 tailscale serve 失败：{e}')
        return 1
    out = (r.stdout + r.stderr).decode('utf-8', 'replace').strip()
    if out:
        print()
        print('  ' + out.replace('\n', '\n  '))
    if r.returncode != 0:
        return 1

    print()
    print(f'  ✅ 已配置。用手机访问：{url}')
    print('     iPhone 上打开该地址登录一次，系统会问「是否存储密码」，')
    print('     之后就能用钥匙串自动填充了。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
