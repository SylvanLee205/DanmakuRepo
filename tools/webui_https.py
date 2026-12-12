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
    https://login.tailscale.com/admin/settings/features
      3) Tailscale Serve → 打开
         （2026-12 实测：只开证书不开 Serve 的话，`tailscale serve --bg 5000`
          只会回一句 `Serve is not enabled on your tailnet` 并退出码 0 ——
          不报错、也不生效，最容易误以为已经配好了。）

不用这个也能用 WebUI：会话默认 3650 天有效且密钥持久化在
`.temp/webui_secret.key`，手机上基本只需输一次口令。
HTTPS 只是让它更进一步 —— 可以完全交给钥匙串。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys

ADMIN_DNS = 'https://login.tailscale.com/admin/dns'
ADMIN_FEATURES = 'https://login.tailscale.com/admin/settings/features'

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


def _serve_state(exe: str):
    """返回 ``(是否启用, 是否已配好反代, 是否有公网 Funnel)``。

    为什么要单独探这一项（2026-12-12 实测踩到两次）：
      * tailnet 只开了证书、没开 Serve 时，``tailscale serve --bg 5000``
        会打印 `Serve is not enabled on your tailnet` 但**退出码是 0** ——
        只看退出码会误判成成功；
      * 反代可能早就配好了，重复执行会覆盖（无害但会让人以为"刚做"）。

    第三个返回值是安全相关的：``tailscale funnel`` 会把服务**公开到互联网**
    （任何人都能访问），而 ``tailscale serve`` 只在 tailnet 内。两者用同一条
    443 端口、同一份配置，输出里靠 ``(tailnet only)`` / ``(Funnel on)``
    区分 —— 必须把这个区别指出来，不能让用户以为自己只是开了内网。

    第一位返回 None 表示探不出来（老版本没有这个子命令），按「未知」处理。
    """
    try:
        r = subprocess.run([exe, 'serve', 'status'],
                           capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return (None, False, False)
    out = (r.stdout + r.stderr).decode('utf-8', 'replace')
    if 'not enabled on your tailnet' in out:
        return (False, False, False)
    configured = 'proxy' in out or '|--' in out
    funnel = 'Funnel on' in out or 'funnel on' in out.lower()
    return (True, configured, funnel)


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
        print('  替代方案：会话默认 3650 天有效 + 密钥已持久化，')
        print('  手机上基本只需输一次口令。')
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
        print('    不启用也完全能用：会话默认 3650 天有效（密钥已持久化，')
        print('    重启不掉登录），手机上基本只需输一次口令。')
        return 2
    print(f'  证书域   : {", ".join(cert_domains)}')
    print(f'  预期地址 : https://{dns_name}')

    serve_on, configured, funnel_on = _serve_state(exe)
    if serve_on is False:
        print()
        print('  ✗ tailnet 已开证书，但 **Tailscale Serve 没开**。')
        print('    此时 `tailscale serve --bg` 只会打印一句「not enabled」')
        print('    然后退出码 0 —— 不报错也不生效，最容易误判。')
        print(f'    去 {ADMIN_FEATURES} 打开 Tailscale Serve，再重跑本脚本。')
        return 3
    if serve_on is None:
        print('  ? 无法确认 Serve 是否已启用（可能是老版本 tailscale），')
        print('    下面直接尝试 serve，失败会如实报出来。')

    if funnel_on:
        # Funnel = 公开到互联网。这台机器上跑的是录播归档 + 配置管理，
        # 绝不能出现在公网，先把这条警告摆到最前面。
        print()
        print('  ⚠️⚠️  检测到 **Funnel 已开**：这条地址对**整个互联网**开放，')
        print('        不只是你的 tailnet。录播机和配置管理页不该这样暴露。')
        print('        关掉它： tailscale funnel --https=443 off')
        print('        （关完 serve 仍在，内网 HTTPS 不受影响。）')

    if configured:
        print()
        print('  反代已经配好，无需重复执行：')
        print(f'    https://{dns_name}  →  http://127.0.0.1:{port}')
        print('  想撤销：tailscale serve reset')
        return 0

    if not args.serve:
        print()
        print('  条件齐全。执行下面这条即可把 WebUI 暴露成 HTTPS：')
        print(f'    tailscale serve --bg {port}')
        print('  （加 --serve 重跑本脚本，我来执行）')
        return 0

    # --bg：反代本机端口并常驻。机器重启后由 tailscaled 自己恢复，
    # 不需要额外做开机任务；证书也由 tailscaled 自动向 Let's Encrypt 续期
    # （90 天有效期，用户不用管）。
    try:
        r = subprocess.run([exe, 'serve', '--bg', str(port)],
                           capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print(f'  ✗ 执行 tailscale serve 失败：{e}')
        return 1
    out = (r.stdout + r.stderr).decode('utf-8', 'replace').strip()

    # ⚠️ 不能只看 returncode：未启用 Serve 时它也是 0。必须读输出。
    if r.returncode != 0 or 'not enabled' in out or 'error' in out.lower():
        print()
        print('  ✗ serve 没有生效：')
        print('    ' + out.replace('\n', '\n    '))
        if 'not enabled' in out:
            print(f'    去 {ADMIN_FEATURES} 打开 Tailscale Serve。')
        return 1

    if out:
        print()
        print('  ' + out.replace('\n', '\n  '))

    # serve 之后还要确认没被 Funnel 顶到公网
    _, _, funnel_after = _serve_state(exe)
    if funnel_after:
        print()
        print('  ⚠️  这条地址同时被 Funnel 暴露到公网了。')
        print('     关掉： tailscale funnel --https=443 off')
        print('     （serve 仍在，内网 HTTPS 不受影响。）')

    print()
    print(f'  ✅ 已配置（仅 tailnet 内）。用手机访问：https://{dns_name}')
    print('     iPhone 上打开该地址登录一次，系统会问「是否存储密码」，')
    print('     之后就能用钥匙串自动填充了。')
    print()
    print('  想撤销：tailscale serve reset')
    return 0


if __name__ == '__main__':
    sys.exit(main())
