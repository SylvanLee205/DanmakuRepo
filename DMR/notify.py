"""推送通知模块（优先 Bark，回退 Server酱³；requests 实现 + 兜底 curl）。

⚠️ Bark 与 Server酱³ 的换行差异：
    - Bark 按纯文本渲染 ``body``，使用普通 ``\\n``；且要求 ``body`` 非空（否则 HTTP 400）。
    - Server酱³ 按 **Markdown** 解析 ``desp``：
        - 纯 "\\n"           -> 手机列表页看着像换行，点进"原文"就没了
        - "<br>"             -> 原样显示成文本，无效
        - "两空格 + \\n"     -> ✅ 正确换行（Markdown 硬换行语法）
    所以本模块保留 ``_NL = '  \\n'`` 给 Server酱³ 使用，Bark 则走 ``_join_plain()``。

⚠️ 为什么从 curl 改成 requests（2026-11-02 晚实盘）：
    原来用 ``subprocess`` 调 ``System32\\curl.exe``（Schannel TLS）发 POST。
    当晚发现 curl 对 ``push.ft07.com`` 的 TLS 握手直接失败（rc=35，HTTP 000），
    而同一台机器上 requests（OpenSSL + certifi）对 ``sctapi.ftqq.com`` 秒通
    —— **curl 的 Schannel 握不上，OpenSSL 握得上**，跟网络代理的 TLS 指纹
    处理有关。curl 还受 PATH 影响（session 0 找不到），requests 是进程内
    库、无外部依赖，稳定性高一个量级。curl 只留作 requests 不可用时的兜底。

⚠️ 双端点（2026-11-02 晚实盘）：
    Server酱³ 有两个等价入口：
        https://<uid>.push.ft07.com/send/<key>.send
        https://sctapi.ftqq.com/<key>.send
    当晚 ft07 被本机代理的 TUN 出口掐了 TLS（SSL EOF），sctapi 却正常。
    两个都试，谁通用谁 —— 单端点在"网络环境半坏"时通知全灭，用户
    最先注意到的就是"怎么又没通知了"。

⚠️ 失败原因（2026-11-02 修）：
    ``send()`` 只返回 True/False，但失败原因记在模块级 ``last_error`` 里，
    调用方可以打出来（14:40 有一次失败，日志只写"未返回 code:0"，
    完全看不出是超时、额度用完还是 5xx）。

⚠️ **凭据不再硬编码（2026-11-03 修；2026-12-30 增加 Bark）**：
    Bark 地址读取优先级：
        1) 环境变量 ``DMR_BARK_URL``（可选 ``DMR_BARK_GROUP``）
        2) ``configs/global.yml`` 的 ``notify.bark_url`` / ``notify.bark_group``
        3) ``.login_info/bark_url.txt``（第一行 ``https://api.day.app/<你的Key>``，第二行可放 group）
    Server酱³ key 读取优先级（未配置 Bark 或 Bark 失败时回退）：
        1) 环境变量 ``DMR_SCT_KEY``（可选 ``DMR_SCT_UID``）
        2) ``configs/global.yml`` 的 ``notify.sct_key`` / ``notify.sct_uid``
        3) ``.login_info/notify_key.txt``（第一行 key，第二行可放 uid）
    错误日志里只记录主机名，绝不输出完整 Bark URL / 设备 Key。

用法：
    from DMR.notify import send, last_error
    if not send('标题', ['第一行', '第二行']):
        logger.warning('通知失败：%s', last_error)
"""
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse


_DEFAULT_BARK_GROUP = 'DMR录播'
_logger = logging.getLogger('DMR')


def _load_notify_section():
    """读取 configs/global.yml 的 notify 段。文件不存在返回 {}。"""
    try:
        from .paths import CONFIGS
        import yaml
        gpath = os.path.join(CONFIGS, 'global.yml')
        if os.path.isfile(gpath):
            with open(gpath, encoding='utf-8') as f:
                g = yaml.safe_load(f) or {}
            n = g.get('notify')
            return n if isinstance(n, dict) else {}
    except Exception as e:
        _logger.warning('读取 configs/global.yml 的 notify 段失败: %s', e)
    return {}


def _load_bark_config():
    """取 (bark_url, bark_group)。未配置 URL 时返回 (None, 默认分组)。"""
    bark_url = os.environ.get('DMR_BARK_URL', '').strip()
    bark_group = os.environ.get('DMR_BARK_GROUP', '').strip()

    if not bark_url or not bark_group:
        n = _load_notify_section()
        if not bark_url:
            bark_url = str(n.get('bark_url') or '').strip()
        if not bark_group:
            bark_group = str(n.get('bark_group') or '').strip()

    if not bark_url:
        try:
            from .paths import ROOT
            p = os.path.join(ROOT, '.login_info', 'bark_url.txt')
            if os.path.isfile(p):
                with open(p, encoding='utf-8') as f:
                    lines = [x.strip() for x in f.read().splitlines() if x.strip()]
                if lines:
                    bark_url = lines[0]
                    if len(lines) > 1 and not bark_group:
                        bark_group = lines[1]
        except Exception as e:
            _logger.warning('读取 .login_info/bark_url.txt 失败: %s', e)

    bark_url = bark_url.strip().rstrip('/')
    bark_group = bark_group.strip() or _DEFAULT_BARK_GROUP
    return (bark_url or None), bark_group


def _load_credentials():
    """取 Server酱³ (uid, key)。都取不到返回 (None, None)。

    uid 只是数字（Server酱³ 账号 id），key 才是秘密。
    """
    uid = os.environ.get('DMR_SCT_UID', '').strip()
    key = os.environ.get('DMR_SCT_KEY', '').strip()

    if not key:
        # 2) configs/global.yml
        n = _load_notify_section()
        key = str(n.get('sct_key') or '').strip()
        uid = uid or str(n.get('sct_uid') or '').strip()

    if not key:
        # 3) .login_info/notify_key.txt
        try:
            from .paths import ROOT
            p = os.path.join(ROOT, '.login_info', 'notify_key.txt')
            if os.path.isfile(p):
                with open(p, encoding='utf-8') as f:
                    lines = [x.strip() for x in f.read().splitlines() if x.strip()]
                if lines:
                    key = lines[0]
                    if len(lines) > 1 and not uid:
                        uid = lines[1]
        except Exception as e:
            _logger.warning('读取 .login_info/notify_key.txt 失败: %s', e)

    return (uid or None), (key or None)


#: Bark 推送地址与分组 —— 从配置/环境变量取，不在代码里
_BARK_URL, _BARK_GROUP = _load_bark_config()
BARK_URL = _BARK_URL or ''
BARK_GROUP = _BARK_GROUP or _DEFAULT_BARK_GROUP

#: (uid, key) —— 从配置/环境变量取，不在代码里
_SCT_UID, _SCT_KEY = _load_credentials()


def _build_api_urls(uid, key):
    """两个等价端点，按顺序试。

        https://<uid>.push.ft07.com/send/<key>.send
        https://sctapi.ftqq.com/<key>.send

    单端点在"网络环境半坏"时通知全灭，用户最先注意到的就是"怎么又没通知了"。
    """
    if not key:
        return []
    urls = []
    if uid:
        urls.append(f'https://{uid}.push.ft07.com/send/{key}.send')
    urls.append(f'https://sctapi.ftqq.com/{key}.send')
    return urls


#: 两个等价的 Server酱³ 端点，按顺序试。
API_URLS = _build_api_urls(_SCT_UID, _SCT_KEY)
#: 兼容旧名字（有代码按 API_URL 引用）
API_URL = API_URLS[0] if API_URLS else ''

# Markdown 硬换行：两个空格 + 换行符
# 为什么不能用 <br>：实测会原样显示成 "<br>" 文本
_NL = '  \n'

#: 最近一次发送失败的原因（成功时清空）。
#: 为什么用模块级变量而不是返回值：调用点很多，改签名要动一圈；
#: 而且失败原因只是给人看的，不影响控制流。
last_error = ''

#: 网络类失败重试次数（服务端明确拒绝时**不重试**，免得白白消耗额度）
_RETRIES = 2
_RETRY_DELAY = 2.0


def _host_of(url):
    """只提取主机名，避免错误日志里泄露 URL 路径中的设备 Key。"""
    try:
        parsed = urlparse(url)
        return parsed.netloc or parsed.hostname or 'unknown-host'
    except Exception:
        return 'unknown-host'


def _join(lines):
    """把多行拼成 Server酱³ 能正确换行的格式。"""
    return _NL.join(str(x) for x in lines)


def _join_plain(lines, fallback=''):
    """把多行拼成 Bark 使用的纯文本格式（普通换行且非空）。"""
    if isinstance(lines, str):
        body = lines.replace(_NL, '\n')
    else:
        body = '\n'.join(str(x) for x in lines)
    if not body.strip():
        return str(fallback or '')
    return body


def _is_bark_success(status_code, text):
    """判定 Bark HTTP 响应是否成功（HTTP 200 且 code == 200）。"""
    if status_code != 200:
        return False
    raw = (text or '').strip()
    if not raw:
        return False
    try:
        data = json.loads(raw)
        return isinstance(data, dict) and data.get('code') == 200
    except Exception:
        return '"code":200' in raw or '"code": 200' in raw


def _post_bark_requests(title, body, timeout):
    """Bark requests 直发，返回 (ok, detail)。错误中不包含设备 Key。"""
    import requests
    host = _host_of(BARK_URL)
    payload = {
        'title': str(title),
        'body': body,
        'group': BARK_GROUP or _DEFAULT_BARK_GROUP,
    }
    try:
        r = requests.post(BARK_URL, json=payload, timeout=timeout)
    except Exception as e:
        return False, f'Bark {host}: {type(e).__name__}: {e}'[:160]
    if _is_bark_success(r.status_code, r.text):
        return True, 'OK'
    return False, f'Bark {host}: HTTP {r.status_code} {(r.text or "")[:120]}'


def _post_bark_curl(title, body, timeout):
    """Bark curl 兜底通道，返回 (ok, detail)。错误中不包含设备 Key。"""
    host = _host_of(BARK_URL)
    payload = {
        'title': str(title),
        'body': body,
        'group': BARK_GROUP or _DEFAULT_BARK_GROUP,
    }
    with tempfile.TemporaryDirectory(prefix='dmr_notify_') as td:
        ppath = os.path.join(td, 'payload.json')
        with open(ppath, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False)

        r = subprocess.run(
            [_curl_exe(), '-s', '-m', str(timeout),
             '-X', 'POST',
             '-H', 'Content-Type: application/json; charset=utf-8',
             '--data-binary', f'@{ppath}',
             '-w', '\nHTTP:%{http_code}',
             BARK_URL],
            capture_output=True, text=True, encoding='utf-8',
            errors='replace', timeout=timeout + 10,
            stdin=subprocess.DEVNULL)

    out = (r.stdout or '').strip()
    err = (r.stderr or '').strip()
    body_text = out
    status_code = 0
    if '\nHTTP:' in out:
        body_text, code_part = out.rsplit('\nHTTP:', 1)
        try:
            status_code = int(code_part.strip())
        except ValueError:
            status_code = 0
    if _is_bark_success(status_code, body_text):
        return True, 'OK'
    if status_code:
        return False, f'Bark {host}: HTTP:{status_code} {body_text[:120]}'
    return False, f'Bark {host}: curl rc={r.returncode} 响应={out[:200] or "(空)"} 错误={err[:160] or "-"}'


def _post_requests(title, content, timeout):
    """Server酱³ requests 直发（首选通道），返回 (ok, detail)。"""
    import requests
    details = []
    for url in API_URLS:
        host = _host_of(url)
        try:
            r = requests.post(url, data={'title': title, 'desp': content},
                              timeout=timeout)
        except Exception as e:
            details.append(f'{host}: {type(e).__name__}: {e}'[:160])
            continue
        if r.status_code == 200 and '"code":0' in (r.text or ''):
            return True, 'OK'
        details.append(f'{host}: HTTP {r.status_code} '
                       f'{(r.text or "")[:120]}')
    return False, '；'.join(details)


def _curl_exe():
    """curl 的可执行路径（仅兜底用）。

    Windows: 用 System32\\curl.exe 的绝对路径
             （session 0 / 精简 PATH 下裸 'curl.exe' 会找不到）。
    POSIX  : curl 就在 PATH 里，且**不带 .exe 后缀**。
    """
    if sys.platform != 'win32':
        import shutil
        return shutil.which('curl') or 'curl'
    try:
        from .paths import system32
        return system32('curl.exe')
    except Exception:
        return 'curl.exe'


def _post_curl(title, content, timeout):
    """Server酱³ curl 兜底通道（requests 不可用时才走到），返回 (ok, detail)。"""
    # 每次发送用独立临时目录 —— 并发安全，且不污染项目根
    with tempfile.TemporaryDirectory(prefix='dmr_notify_') as td:
        tpath = os.path.join(td, 'title.txt')
        dpath = os.path.join(td, 'desp.txt')
        with open(tpath, 'w', encoding='utf-8', newline='') as f:
            f.write(title)
        with open(dpath, 'w', encoding='utf-8', newline='') as f:
            f.write(content)

        r = subprocess.run(
            [_curl_exe(), '-s', '-m', str(timeout),
             '-w', '\nHTTP:%{http_code}',
             '--data-urlencode', f'title@{tpath}',
             '--data-urlencode', f'desp@{dpath}',
             API_URLS[0]],
            capture_output=True, text=True, encoding='utf-8',
            errors='replace', timeout=timeout + 10,
            stdin=subprocess.DEVNULL)

    out = (r.stdout or '').strip()
    err = (r.stderr or '').strip()
    if '"code":0' in out:
        return True, 'OK'
    return False, f'curl rc={r.returncode} 响应={out[:300] or "(空)"} 错误={err[:200] or "-"}'


def _send_with_retry(poster, title, content, timeout):
    """带重试发送单个通道：HTTP 4xx/5xx 不重试，网络错误重试 _RETRIES 次。"""
    detail = ''
    for attempt in range(_RETRIES + 1):
        try:
            ok, detail = poster(title, content, timeout)
        except Exception as e:
            ok, detail = False, f'发送异常: {e!r}'

        if ok:
            return True, ''

        # 服务端明确拒绝（有 HTTP 响应且非网络错误）就不要重试了 ——
        # 重试只会重复消耗额度，结果还是失败。
        if 'HTTP 4' in detail or 'HTTP 5' in detail or 'HTTP:4' in detail \
                or 'HTTP:5' in detail:
            break
        if attempt < _RETRIES:
            time.sleep(_RETRY_DELAY)
    return False, detail


def send(title, lines, timeout=15):
    """发送通知（优先 Bark，未配置或失败时回退 Server酱³）。

    lines 可以是字符串列表，会自动按通道格式拼接（Bark 普通换行，Server酱³ Markdown 硬换行）。
    失败**不抛异常** —— 通知不能影响录制主流程。
    返回 True/False；失败原因在模块级 ``last_error`` 里（已脱敏，不含设备 Key）。
    """
    global last_error
    if not BARK_URL and not API_URLS:
        last_error = ('未配置通知凭据：设环境变量 DMR_BARK_URL（或写 configs/global.yml '
                      '的 notify.bark_url），或配置 Server酱³ DMR_SCT_KEY')
        return False

    from importlib.util import find_spec
    has_requests = bool(find_spec('requests'))
    errors = []

    if BARK_URL:
        try:
            bark_body = _join_plain(lines, fallback=title)
        except Exception as e:
            errors.append(f'Bark 准备内容失败: {e!r}')
        else:
            bark_poster = _post_bark_requests if has_requests else _post_bark_curl
            ok, detail = _send_with_retry(bark_poster, title, bark_body, timeout)
            if ok:
                last_error = ''
                return True
            errors.append(detail)

    if API_URLS:
        try:
            content = lines if isinstance(lines, str) else _join(lines)
        except Exception as e:
            errors.append(f'准备内容失败: {e!r}')
        else:
            poster = _post_requests if has_requests else _post_curl
            ok, detail = _send_with_retry(poster, title, content, timeout)
            if ok:
                last_error = ''
                return True
            errors.append(detail)

    last_error = '；'.join(e for e in errors if e)
    return False


def disk_free_gb(path=None):
    """磁盘剩余空间（GB）。返回 None 表示查不到。"""
    try:
        if path is None:
            from .paths import data_root
            path = data_root()
        import shutil
        return shutil.disk_usage(path).free / 1024 / 1024 / 1024
    except Exception:
        return None


if __name__ == '__main__':
    # 手动测试：python -m DMR.notify
    ok = send('DanmakuRepo 通知测试',
              ['第一行', '第二行（应该有换行）', '', '第四行'])
    print(f'发送{"成功" if ok else "失败"}')
    if not ok:
        print(f'原因: {last_error}')
