import hashlib
import json
import logging
import threading
import queue
import secrets
import os
import re
import socket
import subprocess
import sys
import time
import yaml
import glob
from .backup_client import ALLOWED_ACTIONS, BackupdClient
from flask import (
    Flask, Response, request, render_template, redirect,
    url_for, flash, session, send_from_directory, stream_with_context,
)
from functools import wraps
from datetime import datetime, timedelta

from DMR.utils import *
# DMR.utils 是「星号重导出」的集中地，但它只导 utils/ 下的子模块，
# 不含 DMR/paths.py —— paths 里的 ROOT/CONFIGS/TEMP 从来没有进过 utils。
# 这里必须显式导入，否则 .temp/ 下持久化会话密钥会直接 NameError。
from DMR.paths import TEMP, ROOT
from .console_tail import (
    find_current_log,
    format_uptime,
    is_log_filename,
    scan_last_heartbeat,
    tail_log,
)
from .metrics import collect_system_metrics


# ──────────────────────────────────────────────────────────────
# 「加主播 / 任务管理」共用的路径与工具
#
# ★ 停用机制复用项目既有约定：把任务 yml 移进 ``configs/temp/``。
#   ``Config.check_update()`` 只对 ``configs/`` 做**非递归** glob
#   （``DMR-**.yml`` 在非 recursive 模式下等价于 ``DMR-*.yml``），
#   所以 temp/ 里的文件不会被加载 —— 这正是「停用」该有的效果，
#   而且文件还在，随时能移回来。实测 temp/ 里已有 108 个文件，
#   说明这套约定早就在手工用了，这里只是把它做成按钮。
# ──────────────────────────────────────────────────────────────
TASK_DIR = 'configs'
DISABLED_DIR = os.path.join('configs', 'temp')

RE_TASK_URL_RID = re.compile(r'live\.douyin\.com/(\d{6,})')

# 停用时为了不覆盖 temp/ 里已有的同名文件，会追加 -YYYYmmddHHMMSS。
# 恢复时要把这个后缀摘掉，否则任务名变了、历史进度全对不上。
RE_DISABLE_SUFFIX = re.compile(r'-\d{14}$')


def _ensure_disabled_dir() -> str:
    os.makedirs(DISABLED_DIR, exist_ok=True)
    return DISABLED_DIR


def _atomic_write_text(path: str, content: str) -> None:
    """原子写：先写 .tmp 再 replace。

    DMR 会热加载 configs/，写到一半崩溃会留下半份 YAML，
    导致该任务在运行态里直接消失。config_edit 早已这么做，这里提取复用。
    """
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(content)
    os.replace(tmp, path)


def _read_task_meta(path: str) -> dict:
    """从任务配置里取出 url / 房间号 / 下载类型；读不出来返回空壳。"""
    meta = {'url': '', 'rid': '', 'dltype': '', 'ok': False}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}
        dl = data.get('download_args') or {}
        url = str(dl.get('url') or '')
        m = RE_TASK_URL_RID.search(url)
        meta.update({
            'url': url,
            'rid': m.group(1) if m else '',
            'dltype': str(dl.get('dltype') or ''),
            'ok': True,
        })
    except Exception as e:
        meta['error'] = str(e)[:120]
    return meta


def _list_task_files(directory: str) -> list:
    """列出某目录下的 DMR-*.yml 文件名（不递归）。"""
    if not os.path.isdir(directory):
        return []
    out = []
    for f in sorted(glob.glob(os.path.join(directory, 'DMR-*.yml'))):
        base = os.path.basename(f)
        # 原子写留下的临时文件不该出现在列表里。虽然 _atomic_write_text 用的是
        # ``xxx.yml.tmp``（结尾不是 .yml，本来就不会被 glob 命中），这里再挡一次：
        # 万一将来有人改成 ``.tmp.yml`` 的写法，也不会让半个文件冒充任务。
        if base.endswith('.tmp'):
            continue
        out.append(base)
    return out


def _taskname_of(filename: str) -> str:
    """``DMR-xxx.yml`` → ``xxx``。

    统一成一个函数而不是到处写 ``fn[len('DMR-'):-len('.yml')]``：
    后者在文件名不符合该模式时会切出乱七八糟的结果（例如 ``DMR-.yml``
    会得到空串，``abc.yml`` 会得到 ``c``）。
    """
    stem = filename[:-4] if filename.lower().endswith('.yml') else filename
    if stem.startswith('DMR-'):
        stem = stem[len('DMR-'):]
    return stem


def sort_recording_tasks(tasks, last_live=None):
    """正在录的排最前，其余按「最后开播时间」倒序。

    为什么排序要放在后端（而不是只在前端 sort）：
    ``/api/tasks`` 是共用接口，将来别的客户端（脚本、别的页面）也吃这份数据。
    前端排序只能救「概况」页，接口本身的顺序仍然是乱的。

    排序规则（用户 2026-12-12 明确要求）：

        1. 正在录制的排最前 —— 一眼看到谁在播；
        2. 组内按**最后开播时间**倒序 —— 刚开播的在前，
           很久没播的沉到最后。未开播的也按这个规则，不再是纯字典序；
        3. 最后才用名字做三级键 —— **必须**有稳定的兜底键，
           否则每秒重排一次会看到卡片来回跳。

    ``last_live`` 是 ``{taskname: unix_ts}``，来自状态库的场次记录。
    取不到的任务（新加的、还没开播过的）按 0 处理，自然排在最后。
    """
    last_live = last_live or {}

    def _key(t):
        name = str(t.get('name', ''))
        try:
            ts = int(last_live.get(name, 0) or 0)
        except (TypeError, ValueError):
            ts = 0
        return (0 if t.get('status') == 1 else 1, -ts, name)

    return sorted(tasks, key=_key)


def humanize_ago(ts, now=None, what='开播'):
    """把时间戳说成「3 小时前开播」这种人话。

    只用于概况页的辅助信息，粗糙一点没关系 —— 重点是让人不用自己算。
    时间戳为 0 / 空 / 非法时返回空串，模板侧据此决定要不要渲染。

    ``what`` 用于区分数据来源：状态库给的是「开播」时刻，
    目录回退拿到的是「产出文件」时刻，严格说是「录过」，不要混着说。
    """
    try:
        ts = int(ts or 0)
    except (TypeError, ValueError):
        return ''
    if ts <= 0:
        return ''
    delta = max(0, int((now if now is not None else time.time()) - ts))
    if delta < 60:
        return '刚刚%s' % what
    if delta < 3600:
        return '%d 分钟前%s' % (delta // 60, what)
    if delta < 86400:
        return '%d 小时前%s' % (delta // 3600, what)
    if delta < 86400 * 30:
        return '%d 天前%s' % (delta // 86400, what)
    return '很久没开播'


#: 「最近开播」目录扫描缓存：``{path: (检查时刻, 结果时间戳)}``。
#: 概况页每 1~2 秒轮询一次 ``/api/tasks``，每次都去 scandir 几十个目录
#: 是白烧 IO —— 「最后开播」的粒度是分钟级，缓存半分钟完全够用。
_DIR_MTIME_TTL = 30
_dir_mtime_cache = {}
_dir_mtime_lock = threading.Lock()
_restart_lock = threading.Lock()


#: 录制产物文件名里内嵌的开播时刻：``主播-2026年12月12日07点32分.ts``。
#: 这是 output_name 模板 ``{CTIME...}`` 的产物，比 mtime 准 ——
#: 一场 6 小时的直播，mtime 是「结束时刻」，取它会把开播时间说晚 6 小时。
_RE_CTIME_CN = re.compile(r'(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2})点(\d{1,2})分')
#: 老格式 / ``[正在录制]主播-20261212-073200-Part001.ts``。
_RE_CTIME_NUM = re.compile(r'(?<!\d)(\d{8})-(\d{6})(?!\d)')


def parse_start_from_name(filename):
    """从录制文件名里抠出开播时间戳；抠不到返回 0。

    只认两种模板产物，认不出就交给调用方用 mtime 兜底 —— 宁可粗一点，
    也不要在这里堆一堆猜格式的正则，改出误判反而更糟。
    """
    name = os.path.basename(str(filename or ''))
    if not name:
        return 0
    m = _RE_CTIME_CN.search(name)
    if m:
        try:
            return int(time.mktime((int(m.group(1)), int(m.group(2)),
                                    int(m.group(3)), int(m.group(4)),
                                    int(m.group(5)), 0, 0, 0, -1)))
        except (ValueError, OverflowError):
            pass
    m = _RE_CTIME_NUM.search(name)
    if m:
        try:
            return int(time.mktime(time.strptime(m.group(1) + m.group(2),
                                                 '%Y%m%d%H%M%S')))
        except (ValueError, OverflowError):
            pass
    return 0


def _scan_newest_start(path):
    """目录里「最近一次开播」的时间戳；空目录/不存在/无权限都返回 0。

    取每个文件的 ``max(文件名里的开播时刻, mtime)`` 再取最大：

      * 文件名里的时刻是**开播**语义，正是排序需要的；
      * mtime 兜底认不出的文件名，同时也能捕捉到「正在写的那一段」
        （``[正在录制]xxx-Part001.ts`` 的 mtime 就是此刻）；
      * 两者取大，避免"文件名时间解析成功但文件其实被重写过"的低估。
    """
    best = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if not e.is_file():
                        continue
                    m = int(e.stat().st_mtime)
                except OSError:
                    continue
                ts = parse_start_from_name(e.name)
                if ts <= 0 or ts > m + 86400 * 2:
                    # 解析出来的时刻比 mtime 还晚两天，基本是误判（比如名字里
                    # 带了个不像时间的数字串），退回 mtime 更安全。
                    ts = m
                if ts > best:
                    best = ts
    except OSError:
        return 0
    return best


def newest_start_in_dir(path, ttl=None, now=None):
    """带缓存的 :func:`_scan_newest_start`。

    ``ttl=0`` 表示绕过缓存（测试用）。缓存超过 500 条时整体清掉 ——
    正常只有几十个主播目录，涨到 500 说明路径在变（任务改名/换盘），
    留着旧键没有意义。
    """
    if not path:
        return 0
    if ttl is None:
        ttl = _DIR_MTIME_TTL
    now = time.time() if now is None else now
    if ttl > 0:
        with _dir_mtime_lock:
            hit = _dir_mtime_cache.get(path)
            if hit and (now - hit[0]) < ttl:
                return hit[1]
    val = _scan_newest_start(path)
    with _dir_mtime_lock:
        if len(_dir_mtime_cache) > 500:
            _dir_mtime_cache.clear()
        _dir_mtime_cache[path] = (now, val)
    return val


def safe_config_name(name, *, must_yml=True):
    """把来自 URL/表单的文件名收敛成 ``configs/`` 下的单层文件名。

    为什么必须做（2026-11-16 审查报告 S-1）：``filename`` 直接来自路由参数，
    Flask 的 string 转换器**接受反斜杠**，``/config/delete/..%5C..%5Cxxx``
    会被解码成 ``..\\..\\xxx``，``os.path.join('configs', ..\\..\\xxx)``
    于是逃出 configs/ —— 局域网内任何知道默认口令的人可以删掉状态库、
    弹幕版成品等任意文件。

    返回规范化后的文件名；不合法返回 ``None``。
    """
    raw = str(name or '').replace('\\', '/').strip()
    if not raw:
        return None
    # 任何分隔符都说明不是"单层文件名"
    if '/' in raw:
        return None
    base = os.path.basename(raw)
    if base in ('', '.', '..'):
        return None
    if base != raw:
        return None
    if must_yml and not base.lower().endswith('.yml'):
        return None
    return base


class WebApi:
    def __init__(
            self,
            pipe:Tuple[queue.Queue, queue.Queue],
            engine=None,
            host='127.0.0.1',
            port=5000,
            force_login=True,
            username='admin',
            password='admin',
            **kwargs,
        ) -> None:
        self.send_queue, self.recv_queue = pipe
        self.engine = engine
        self.kwargs = kwargs

        # ── 绑定地址与默认口令的联合约束 ──────────────────────────
        # 默认口令 admin/admin + host 0.0.0.0 = 局域网内任何人可拿到
        # 配置编辑/删除权限。不能只改默认值（老配置里仍是 0.0.0.0），
        # 所以在启动时做一次强制收窄：口令仍是默认值时只允许本机访问。
        _default_pw = str(password or '').lower() in ('', 'admin', 'password')
        if _default_pw and str(host) not in ('127.0.0.1', 'localhost', '::1'):
            logging.getLogger(__name__).warning(
                'Web 服务仍在使用默认口令（%s），已强制只绑定 127.0.0.1。'
                '如需局域网访问，请先在配置里设置一个强口令。', username)
            host = '127.0.0.1'

        # ── 无登录模式同样要收窄 ───────────────────────────────────
        # ⚠️ 2026-11-17 修（复审 S-1）：``force_login=False`` 时 ``login_required``
        # 直接放行，配合 ``host=0.0.0.0`` 就是"局域网内任何人可以停止录制、删任务、
        # 改配置、翻看所有历史"。单机使用确实可能想要免登录，但"免登录 + 对外监听"
        # 必须是配置里的**显式选择**，不能靠默认值凑出来。
        _local = ('127.0.0.1', 'localhost', '::1')
        _allow_remote = bool(kwargs.get('allow_insecure_remote') or False)
        if not force_login and not _allow_remote and str(host) not in _local:
            logging.getLogger(__name__).warning(
                'Web 服务已关闭登录校验（force_login=false）却监听 %s，'
                '已强制只绑定 127.0.0.1。确实需要局域网免登录访问，请在配置里'
                '显式设置 web_service_args.allow_insecure_remote: true。', host)
            host = '127.0.0.1'

        # WebAPI Config
        self.host = host
        self.port = port
        self.force_login = force_login
        self.username = username
        self.password = password
        
        # ── 会话密钥持久化 ────────────────────────────────────────────
        # 原来是每次启动 secrets.token_hex(32) 随机生成，意味着**程序一重启
        # 所有会话就失效**，手机必须重新输一遍 16 位强口令。加上 Safari 在
        # 明文 HTTP 站点上不提供钥匙串自动填充（系统行为，改不了），
        # 结果就是「每次都得手打」。
        #
        # 现在从 .temp/webui_secret.key 读；没有就生成一次并原子写回。
        # 放 .temp/ 是刻意的：
        #   * 已在 .gitignore 里，不会进公开仓库
        #   * 不在 configs/ 里，不会被打包进配置快照 / 备份盘
        #   * 权限仅本机进程可读；泄漏的后果是"可伪造会话"，但也需要
        #     先能读到该文件，等价于已经能读 configs/global.yml 里的口令
        self.secret_key = self._load_or_create_secret_key()
        self.logger = logging.getLogger(__name__)
        self.stoped = True

        self.webapp = None
        self.webapp_thread = None
        # 进程启动时刻（用于「运行时长」）。WebUI 在 DMR 启动后 1~2 秒内起来，
        # 差值可以忽略；不用 psutil 是为了不让「看状态」依赖额外库。
        self.boot_time = time.time()
        self.backup_client = BackupdClient(
            explicit_url=self.kwargs.get('backupd_url'),
            logger=self.logger,
        )

    @staticmethod
    def _load_or_create_secret_key() -> str:
        """读（或首次生成）持久化的 Flask 会话密钥。

        任何异常都回退到「临时随机密钥」并记 warning ——
        宁可这次重启后掉登录，也不能因为磁盘只读/权限问题让 WebUI 起不来。
        """
        log = logging.getLogger(__name__)
        path = os.path.join(TEMP, 'webui_secret.key')
        try:
            if os.path.exists(path):
                with open(path, 'r', encoding='utf-8') as f:
                    key = f.read().strip()
                if len(key) >= 32:
                    return key
                log.warning('WebUI 会话密钥文件内容异常（长度 %d），将重新生成', len(key))
            key = secrets.token_hex(32)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(key)
            os.replace(tmp, path)
            return key
        except OSError as e:
            log.warning('WebUI 会话密钥无法持久化（%s），改用临时密钥：'
                        '本次重启后已登录的设备需要重新登录。', e)
            return secrets.token_hex(32)

    def login_required(self, f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if self.force_login and 'logged_in' not in session:
                nxt = request.full_path.rstrip('?')
                return redirect(url_for('login', next=nxt))
            return f(*args, **kwargs)
        return decorated_function

    def create_app(self):
        # Silence Flask/Werkzeug non-error logs
        log = logging.getLogger('werkzeug')
        log.setLevel(logging.ERROR)
        
        app = Flask(__name__, template_folder='templates')
        app.secret_key = self.secret_key
        app.logger = self.logger

        # ── 静态/模板热更新 ────────────────────────────────────────────
        # 这个 WebUI 改样式改模板的频率不低（就是手机上边看边调），
        # debug=False 下 Flask 默认缓存已编译模板，改完必须重启才生效，
        # 排查界面问题时会白白多绕一圈。模板文件很小，每请求读一次无所谓。
        app.config['TEMPLATES_AUTO_RELOAD'] = True
        app.jinja_env.auto_reload = True
        # 静态文件同理：不设 max-age，让浏览器每次带 ETag 回源。
        # 否则手机上改完 CSS 刷新还是旧样式，会误以为改错了。
        app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0

        # ── Cookie 安全属性 ────────────────────────────────────────────
        # SameSite=Lax：所有写操作（停用/删除/加主播）都是 POST，
        # Lax 下浏览器不会把 Cookie 带进跨站 POST，等于挡住了 CSRF。
        # 不要设成 None —— 那需要 Secure，而这里是 http 内网访问。
        # HTTPOnly：XSS 也偷不到会话。
        app.config.update(
            SESSION_COOKIE_HTTPONLY=True,
            SESSION_COOKIE_SAMESITE='Lax',
        )

        # ── 基础同源 CSRF 防护 ─────────────────────────────────────────
        # 当浏览器携带 Origin / Referer 时，要求其 host 与当前请求一致；
        # 不带这些头的本地/测试客户端（如 test_client）保持兼容。
        @app.before_request
        def _csrf_origin_check():
            if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
                origin = request.headers.get('Origin') or ''
                referer = request.headers.get('Referer') or ''
                src = origin or referer
                if src:
                    from urllib.parse import urlparse
                    parsed = urlparse(src)
                    if parsed.netloc and parsed.netloc != request.host:
                        self.logger.warning(
                            f'拦截跨站 {request.method} 请求：{request.path} '
                            f'origin/referer={src!r} host={request.host!r}')
                        return {'status': 'error', 'message': 'Cross-origin request rejected.'}, 403

        # ── 「登录一次就长期有效」 ─────────────────────────────────────
        # 这个 WebUI 只能经 Tailscale（100.64.0.0/10）访问，暴露面本来就极小；
        # 而每次重启/每次切 App 都要在手机上敲一遍 16 位强口令，代价远大于收益。
        # 所以默认给一个很长的会话有效期（10 年），等价于「登录一次就记住」。
        #
        # 想收紧的话在 global.yml 里加一行：
        #     webservice_kernel_args:
        #       remember_days: 30
        # 会话密钥已持久化在 .temp/webui_secret.key，重启不会让 Cookie 失效。
        try:
            remember_days = int(self.kwargs.get('remember_days') or 3650)
        except (TypeError, ValueError):
            remember_days = 3650
        remember_days = max(1, min(remember_days, 3650))
        app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=remember_days)
        self.remember_days = remember_days

        # 站点图标与 PWA manifest：必须**不要求登录**（未登录态的书签/favicon
        # 请求也要能拿到图标，否则又退回黑色首字母占位块）。
        # ⚠️ 2026-12-24：图标挪到 static/appicon/ 子目录 + 响应加 no-store ——
        # 浏览器（尤其 Safari）按 URL 路径缓存 favicon，改图标但 URL 不变时
        # 标签页会一直显示旧图标。换图标就换路径（appicon → appicon2 …）。
        def _appicon_dir():
            return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                'static', 'appicon')

        @app.route('/favicon.ico')
        def favicon_ico():
            resp = send_from_directory(_appicon_dir(), 'favicon.ico', mimetype='image/x-icon')
            resp.headers['Cache-Control'] = 'no-store, max-age=0'
            return resp

        @app.route('/manifest.webmanifest')
        def manifest_webmanifest():
            resp = send_from_directory(_appicon_dir(), 'manifest.webmanifest',
                                       mimetype='application/manifest+json')
            resp.headers['Cache-Control'] = 'no-store, max-age=0'
            return resp

        @app.route('/login', methods=['GET', 'POST'])
        def login():
            if request.method == 'POST':
                # 用 .get 而不是 []：字段缺失时 form[] 会抛 KeyError → 500。
                # 手机浏览器自动填充/代理改写都可能漏字段，不该白屏。
                username = request.form.get('username', '')
                password = request.form.get('password', '')
                # 恒定时间比较：避免通过响应时间差逐字节猜口令
                user_ok = secrets.compare_digest(
                    str(username).encode('utf-8'),
                    str(self.username).encode('utf-8'))
                pass_ok = secrets.compare_digest(
                    str(password).encode('utf-8'),
                    str(self.password).encode('utf-8'))
                if user_ok and pass_ok:
                    session['logged_in'] = True
                    # 无条件长期有效：见上面 PERMANENT_SESSION_LIFETIME 的说明。
                    # 想「关掉浏览器就退出」的话，用右上角的「退出」清 Cookie。
                    session.permanent = True
                    # 登录后跳回原来想去的页面（表单 hidden next 优先，其次 URL 查询参数）
                    nxt = request.form.get('next') or request.args.get('next') or ''
                    # 只接受站内相对路径，挡掉 //evil.com 这种开放重定向
                    if nxt.startswith('/') and not nxt.startswith('//'):
                        return redirect(nxt)
                    return redirect(url_for('index'))
                self.logger.warning(f'Web 登录失败：用户名 {username!r} 来自 '
                                    f'{request.remote_addr}')
                return render_template('login.html', error='用户名或密码错误')
            return render_template('login.html')

        @app.route('/logout')
        def logout():
            session.pop('logged_in', None)
            return redirect(url_for('login'))

        @app.route('/')
        @self.login_required
        def index():
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return self.get_tasks_data()
            return render_template('index.html', **self.get_tasks_data())

        # 2026-12-28 安全加固：禁用无校验的任意内部消息注入接口。
        # 原实现直接 PipeMessage(**req_data['data']) 塞进引擎队列，可触发任意命令执行
        # （uploader/subprocess）或文件删除（cleaner）。WebUI 前端从未使用此接口。
        @app.route('/api/put_message', methods=['POST'])
        @self.login_required
        def api_v1_func():
            return {'status': 'error', 'message': 'Endpoint disabled for security.'}, 403

        @app.route('/tasks')
        @self.login_required
        def tasks_page():
            return render_template('tasks.html', **self.get_tasks_data())

        @app.route('/api/tasks')
        @self.login_required
        def tasks_api():
            data = self.get_tasks_data()
            body = json.dumps(data, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
            etag = f'"{hashlib.md5(body.encode("utf-8")).hexdigest()}"'
            inm = request.headers.get('If-None-Match') or ''
            if etag in inm:
                return Response(status=304, headers={'ETag': etag})
            return Response(body, mimetype='application/json', headers={'ETag': etag})

        @app.route('/api/metrics')
        @self.login_required
        def metrics_api():
            return collect_system_metrics(self.engine)

        # ──────────────────────────────────────────────────────
        # 控制台 / 运行状态 / 重启（2026-12-23）
        #
        # 目标：DMR 跑在服务层（session 0，没有控制台窗口）时也能在 WebUI 里
        # 看到「终端在打什么」+「它是不是还活着」+「一键优雅重启」。
        # 数据源是磁盘上的日志文件（不是进程内 handler），重启后历史仍在。
        # ──────────────────────────────────────────────────────
        @app.route('/console')
        @self.login_required
        def console_page():
            return render_template('console.html')

        @app.route('/api/runtime/status')
        @self.login_required
        def runtime_status_api():
            return self.get_runtime_status()

        @app.route('/api/events/console')
        @self.login_required
        def console_sse_api():
            level = (request.args.get('level') or 'info').lower()
            if level not in ('info', 'debug'):
                level = 'info'
            name = request.args.get('file') or ''
            raw_offset = request.args.get('offset')
            try:
                offset = int(raw_offset) if raw_offset not in (None, '') else None
            except (TypeError, ValueError):
                offset = None
            try:
                limit = max(1, min(int(request.args.get('limit') or 300), 1000))
            except (TypeError, ValueError):
                limit = 300
            once = request.args.get('once') in ('1', 'true', 'yes')

            def _gen():
                cur_name = name
                cur_offset = offset
                first = True
                last_sent = time.monotonic()
                deadline = time.monotonic() + 300.0
                while True:
                    d = self.get_console_tail(
                        name=cur_name, offset=cur_offset, level=level, limit=limit)
                    cur_name = d.get('file') or ''
                    cur_offset = d.get('offset')
                    if first or d.get('reset') or d.get('lines'):
                        first = False
                        last_sent = time.monotonic()
                        yield f'event: tail\ndata: {json.dumps(d, ensure_ascii=False)}\n\n'
                    elif time.monotonic() - last_sent >= 15.0:
                        last_sent = time.monotonic()
                        yield ': keepalive\n\n'
                    if once or self.stoped or time.monotonic() >= deadline:
                        break
                    time.sleep(0.2 if d.get('more') else 0.5)

            return Response(
                stream_with_context(_gen()),
                mimetype='text/event-stream',
                headers={
                    'Cache-Control': 'no-cache',
                    'X-Accel-Buffering': 'no',
                },
            )

        @app.route('/api/console/tail')
        @self.login_required
        def console_tail_api():
            level = (request.args.get('level') or 'info').lower()
            if level not in ('info', 'debug'):
                level = 'info'
            raw_offset = request.args.get('offset')
            try:
                offset = int(raw_offset) if raw_offset not in (None, '') else None
            except (TypeError, ValueError):
                offset = None
            try:
                limit = max(1, min(int(request.args.get('limit') or 300), 1000))
            except (TypeError, ValueError):
                limit = 300
            return self.get_console_tail(
                name=request.args.get('file') or '',
                offset=offset, level=level, limit=limit)

        @app.route('/api/runtime/restart', methods=['POST'])
        @self.login_required
        def runtime_restart_api():
            return self.trigger_restart()

        @app.route('/api/runtime/stop', methods=['POST'])
        @self.login_required
        def runtime_stop_api():
            payload = request.get_json(silent=True) or request.form or {}
            if str(payload.get('confirm') or '') != 'yes':
                return {'ok': False, 'message': '停止服务需要二次确认。'}, 400
            return self.trigger_stop()

        @app.route('/api/ops/run', methods=['POST'])
        @self.login_required
        def ops_run_api():
            from .ops_runner import get_ops_runner
            payload = request.get_json(silent=True) or {}
            tool = str(payload.get('tool') or '').strip()
            res = get_ops_runner().start(tool)
            return res, (200 if res.get('ok') else 400)

        _env_cache = {'ts': 0.0, 'data': None}

        def _is_local_desktop_request() -> bool:
            if request.remote_addr not in ('127.0.0.1', '::1', 'localhost'):
                return False
            if request.headers.get('X-Forwarded-For') or request.headers.get('Tailscale-User-Login'):
                return False
            return True

        @app.route('/api/ops/open_dir', methods=['POST'])
        @self.login_required
        def ops_open_dir_api():
            from .ops_runner import open_project_dir
            payload = request.get_json(silent=True) or {}
            key = str(payload.get('key') or '').strip()
            res = open_project_dir(key, root=ROOT, is_local=_is_local_desktop_request())
            return res, (200 if res.get('ok') else 400)

        @app.route('/api/runtime/env')
        @self.login_required
        def runtime_env_api():
            force = str(request.args.get('refresh') or '') == '1'
            now = time.time()
            if not force and _env_cache['data'] is not None and (now - _env_cache['ts']) < 30.0:
                return _env_cache['data']
            try:
                import importlib.util
                mod_path = os.path.join(ROOT, 'tools', 'update_runtime.py')
                spec = importlib.util.spec_from_file_location('_dmr_update_runtime', mod_path)
                if not spec or not spec.loader:
                    return {'ok': False, 'message': '找不到 tools/update_runtime.py'}, 500
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                data = mod.collect_runtime_env(ROOT, refresh=force)
                _env_cache['ts'] = now
                _env_cache['data'] = data
                return data
            except Exception as e:
                return {'ok': False, 'message': f'检测运行环境失败：{e}'}, 500

        @app.route('/api/ops/job/<job_id>')
        @self.login_required
        def ops_job_api(job_id):
            from .ops_runner import get_ops_runner
            job = get_ops_runner().get(str(job_id))
            if job is None:
                return {'ok': False, 'message': '任务不存在或已过期'}, 404
            return {'ok': True, **job}

        @app.route('/settings', methods=['GET', 'POST'])
        @self.login_required
        def settings_page():
            from .settings_store import read_global_settings, save_global_settings
            global_path = os.path.join(TASK_DIR, 'global.yml')
            cookie_path = os.path.join(ROOT, '.login_info', 'douyin_dm_cookies.txt')
            if request.method == 'POST':
                try:
                    save_global_settings(global_path, request.form)
                    flash('全局设置已保存（已自动备份并保留原注释）。点击下方「重启 DMR 生效」使设置生效。', 'success')
                except ValueError as e:
                    flash(str(e), 'error')
                except Exception as e:
                    self.logger.warning(f'保存全局设置失败: {e}')
                    flash(f'保存失败：{e}', 'error')
                return redirect(url_for('settings_page'))
            s = read_global_settings(global_path, cookie_path)
            return render_template('settings.html', s=s)

        @app.route('/api/settings/test_notify', methods=['POST'])
        @self.login_required
        def settings_test_notify_api():
            try:
                from DMR import notify as _notify
                ok = _notify.send(
                    '🔔 DMR 测试推送',
                    [
                        '这是一条来自 DanmakuRepo WebUI 的测试通知。',
                        f'时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}',
                    ],
                )
                if ok:
                    return {'ok': True, 'message': '测试推送已发送，请检查手机 Bark / 通知。'}
                return {'ok': False, 'message': f'发送失败：{_notify.last_error or "未知原因"}'}
            except Exception as e:
                return {'ok': False, 'message': f'异常：{e}'}, 500

        @app.route('/api/settings/douyin_cookie', methods=['POST'])
        @self.login_required
        def settings_douyin_cookie_api():
            from .settings_store import save_douyin_cookie_file
            cookie_path = os.path.join(ROOT, '.login_info', 'douyin_dm_cookies.txt')
            payload = request.get_json(silent=True) or {}
            action = str(payload.get('action') or 'save')
            if action == 'clear':
                st = save_douyin_cookie_file(cookie_path, '', clear=True)
                return {'ok': True, 'message': '已清空 Cookie，新开播场次将自动使用匿名模式。', 'status': st}
            content = str(payload.get('content') or '')
            st = save_douyin_cookie_file(cookie_path, content, clear=False)
            if st.get('count', 0) == 0:
                return {'ok': False, 'message': '未解析出有效 Cookie 字段，已保存为空（匿名模式）。', 'status': st}
            return {'ok': True, 'message': f'已保存（解析出 {st["count"]} 个字段），新开播场次自动生效。', 'status': st}

        @app.route('/api/check_config', methods=['POST'])
        @self.login_required
        def check_config_api():
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict) or 'content' not in payload:
                return {'valid': False, 'message': '请求体必须为包含 content 的 JSON'}, 400
            try:
                content = payload.get('content')
                yaml.safe_load(content)
                return {'valid': True, 'message': '配置文件格式正确 (Valid YAML)'}
            except Exception as e:
                return {'valid': False, 'message': f'配置文件格式错误: {e}'}

        @app.route('/config')
        @self.login_required
        def config_list():
            configs = []
            # List all configs in configs/ folder (except global.yml maybe, or include it)
            # User said "Edit existing config files (excluding Global.yml)"
            config_dir = 'configs'
            if not os.path.exists(config_dir):
                os.makedirs(config_dir)
            
            files = glob.glob(os.path.join(config_dir, '*.yml'))
            for f in files:
                filename = os.path.basename(f)
                if filename.lower() == 'global.yml':
                    continue
                
                # Extract taskname if possible (DMR-taskname.yml)
                taskname = filename
                if filename.startswith('DMR-'):
                    taskname = filename[4:-4]
                elif filename.endswith('.yml'):
                    taskname = filename[:-4]
                
                configs.append({
                    'filename': filename,
                    'taskname': taskname
                })
            
            return render_template('config_list.html', configs=configs)

        # ──────────────────────────────────────────────────────
        # 加主播（粘贴抖音分享文本 → 写入 configs/DMR-<主播>.yml）
        # ──────────────────────────────────────────────────────
        @app.route('/add', methods=['GET', 'POST'])
        @self.login_required
        def add_room():
            """手机上一键加主播。

            设计要点：
            * 解析、短链展开、主播名抓取**全部复用 tools/add_room.py**，
              不重写一份（那份代码踩过 ctypes 句柄截断、编码崩溃等坑）。
            * GET 带 ``text`` 参数 = 预览模式（先看清主播名再决定加不加）；
              POST 才是真正落盘。这样避免"粘错一个链接就多一个任务"。
            * 已存在的房间号明确标出来，不重复写文件。
            """
            from tools.add_room import (extract_web_rids, fetch_name,
                                        sanitize, build_task_yaml)

            previews = []
            raw = ''
            if request.method == 'POST':
                raw = (request.form.get('text') or '').strip()
                do_write = request.form.get('action') == 'write'
            else:
                raw = (request.args.get('text') or '').strip()
                do_write = False

            if raw:
                try:
                    rids = extract_web_rids(raw)
                except Exception as e:
                    self.logger.warning(f'解析直播间链接失败: {e}')
                    rids = []
                    flash(f'解析失败：{e}', 'error')

                # 现有房间号 → (文件名, 目录)，用于查重（启用中 + 已停用都算）
                known = {}
                for d in (TASK_DIR, DISABLED_DIR):
                    for fn in _list_task_files(d):
                        meta = _read_task_meta(os.path.join(d, fn))
                        if meta.get('rid'):
                            known.setdefault(meta['rid'], (fn, d))

                for rid in rids:
                    item = {'rid': rid, 'name': '', 'exists': False,
                            'existing_file': '', 'disabled': False,
                            'error': '', 'written': ''}
                    if rid in known:
                        fn, d = known[rid]
                        item['exists'] = True
                        item['existing_file'] = fn
                        item['disabled'] = (d == DISABLED_DIR)
                        item['name'] = _taskname_of(fn)
                        if item['disabled']:
                            try:
                                latest = fetch_name(rid) or ''
                                item['latest_name'] = latest
                            except Exception:
                                item['latest_name'] = ''
                        previews.append(item)
                        continue

                    # 取主播名：失败不阻断，允许用户之后手改
                    try:
                        item['name'] = fetch_name(rid) or ''
                    except Exception as e:
                        item['error'] = f'取主播名失败：{str(e)[:60]}'

                    if do_write:
                        # ⚠️ 名字为空时**必须**退回房间号。原来写的是
                        #    ``name = item['name'] or rid``，但 item['name'] 可能
                        #    是一串被 sanitize 成空的字符（比如全角符号），
                        #    于是文件名变成 ``DMR-.yml`` —— 两个这样的任务互相覆盖。
                        name = sanitize(item['name']) or rid
                        item['name'] = name
                        fname = f'DMR-{name}.yml'
                        # 撞名（同主播不同房间，或同名文件已存在）→ 追加房间号后 4 位
                        if (os.path.exists(os.path.join(TASK_DIR, fname))
                                or os.path.exists(
                                    os.path.join(DISABLED_DIR, fname))):
                            fname = f'DMR-{name}-{rid[-4:]}.yml'
                        target = os.path.join(TASK_DIR, fname)
                        # 极端情况：加了后缀仍撞名。宁可报错也不覆盖别人的配置。
                        if (os.path.exists(target)
                                or os.path.exists(
                                    os.path.join(DISABLED_DIR, fname))):
                            item['error'] = f'文件名 {fname} 已存在，未覆盖'
                            previews.append(item)
                            continue
                        try:
                            _atomic_write_text(target,
                                               build_task_yaml(name, rid))
                            item['written'] = fname
                        except Exception as e:
                            item['error'] = f'写入失败：{str(e)[:80]}'
                    previews.append(item)

                if do_write:
                    done = [p for p in previews if p.get('written')]
                    failed = [p for p in previews if p.get('error')]
                    if done:
                        flash(
                            f'已添加 {len(done)} 个主播：'
                            + '、'.join(p['name'] or p['rid'] for p in done)
                            + '。DMR 会在下个检查周期（约 10 秒）自动加载，无需重启。',
                            'success')
                    if failed:
                        flash(
                            f'{len(failed)} 个未写入：'
                            + '；'.join(f"{p['rid']}（{p['error']}）" for p in failed),
                            'error')
                elif not previews:
                    flash('没认出直播间地址。支持：直播间链接、分享文本、'
                          '短链、纯房间号。', 'error')

            return render_template('add_room.html', previews=previews,
                                   raw=raw, wrote=do_write)

        # ──────────────────────────────────────────────────────
        # 任务列表管理：停用（移进 temp/）/ 启用（移回）/ 删除
        #
        # 三者都走 POST + safe_config_name 白名单，文件名不可能逃出 configs/。
        # 「停用」是移动而不是删除，误点也能救回来。
        # ──────────────────────────────────────────────────────
        @app.route('/tasks/manage')
        @self.login_required
        def tasks_manage():
            rows = []
            for fn in _list_task_files(TASK_DIR):
                meta = _read_task_meta(os.path.join(TASK_DIR, fn))
                rows.append({
                    'filename': fn,
                    'taskname': _taskname_of(fn),
                    'rid': meta.get('rid', ''),
                    'url': meta.get('url', ''),
                    'dltype': meta.get('dltype', ''),
                    'broken': not meta.get('ok', False),
                    'error': meta.get('error', ''),
                    'disabled': False,
                })
            for fn in _list_task_files(DISABLED_DIR):
                meta = _read_task_meta(os.path.join(DISABLED_DIR, fn))
                rows.append({
                    'filename': fn,
                    'taskname': _taskname_of(fn),
                    'rid': meta.get('rid', ''),
                    'url': meta.get('url', ''),
                    'dltype': meta.get('dltype', ''),
                    'broken': not meta.get('ok', False),
                    'error': meta.get('error', ''),
                    'disabled': True,
                })
            return render_template('tasks_manage.html', rows=rows,
                                   active=sum(1 for r in rows if not r['disabled']),
                                   disabled=sum(1 for r in rows if r['disabled']))

        @app.route('/tasks/disable/<filename>', methods=['POST'])
        @self.login_required
        def task_disable(filename):
            fn = safe_config_name(filename)
            if fn is None:
                flash('非法的配置文件名。', 'error')
                return redirect(url_for('tasks_manage'))
            src = os.path.join(TASK_DIR, fn)
            if not os.path.exists(src):
                flash(f'{fn} 不存在（可能已被移走）。', 'error')
                return redirect(url_for('tasks_manage'))
            dst_dir = _ensure_disabled_dir()
            dst = os.path.join(dst_dir, fn)
            # 目标已存在时加时间戳，绝不覆盖已有的那份。
            #
            # ⚠️ 但**必须保住 ``DMR-`` 前缀**（2026-12-11 修）：
            #    ``os.path.splitext`` 会把它切成 ``DMR-xxx`` + ``.yml``，
            #    再拼成 ``DMR-xxx-20261211190000.yml`` —— 这个名字仍然以
            #    ``DMR-`` 开头，``_list_task_files`` 还能列出来，没问题。
            #    真正的问题在「启用」那一侧：见 task_enable 里的说明。
            renamed = False
            if os.path.exists(dst):
                stem, ext = os.path.splitext(fn)
                dst = os.path.join(
                    dst_dir, f'{stem}-{time.strftime("%Y%m%d%H%M%S")}{ext}')
                renamed = True
            try:
                os.replace(src, dst)
                if renamed:
                    flash(
                        f'已停用 {fn}。注意：temp/ 里已有同名文件，'
                        f'这次存为 {os.path.basename(dst)} —— 恢复时任务名会变成 '
                        f'{_taskname_of(os.path.basename(dst))}，'
                        f'历史进度对不上。想保持原名请先在任务管理里删掉 temp/ '
                        f'里的旧副本。', 'error')
                else:
                    flash(f'已停用 {fn}（文件已移到 configs/temp/，随时可恢复）。',
                          'success')
            except Exception as e:
                flash(f'停用失败：{e}', 'error')
            return redirect(url_for('tasks_manage'))

        @app.route('/tasks/enable/<filename>', methods=['POST'])
        @self.login_required
        def task_enable(filename):
            next_url = str(request.form.get('next') or '').strip()
            safe_next = next_url if (next_url.startswith('/') and not next_url.startswith('//')) else ''

            def _back():
                return redirect(safe_next or url_for('tasks_manage'))

            fn = safe_config_name(filename)
            if fn is None:
                flash('非法的配置文件名。', 'error')
                return _back()
            src = os.path.join(DISABLED_DIR, fn)
            if not os.path.exists(src):
                flash(f'configs/temp/{fn} 不存在。', 'error')
                return _back()

            # 恢复时把「停用撞名」打上的 -YYYYmmddHHMMSS 后缀去掉，
            # 否则 DMR 会当成一个新任务（任务名 = 文件名去前缀），
            # 之前记的录制进度/待上传队列全对不上（logs/dmr_state.db 按任务名索引）。
            target_fn = fn
            ext = '.yml' if fn.lower().endswith('.yml') else ''
            stem = fn[:len(fn) - len(ext)] if ext else fn
            m = RE_DISABLE_SUFFIX.search(stem)
            if m:
                restored = stem[:m.start()] + ext
                if safe_config_name(restored):
                    target_fn = restored

            old_taskname = _taskname_of(target_fn)
            rename_to = str(request.form.get('rename_to') or '').strip()
            renamed_to_new = False
            new_taskname = old_taskname
            if rename_to:
                try:
                    from tools.add_room import sanitize as _sanitize_name
                    cleaned = _sanitize_name(rename_to)
                except Exception:
                    cleaned = replace_invalid_chars(rename_to).strip('. ')[:40]
                if cleaned:
                    cand = safe_config_name(f'DMR-{cleaned}.yml')
                    if cand:
                        target_fn = cand
                        new_taskname = _taskname_of(cand)
                        renamed_to_new = (new_taskname != old_taskname)

            dst = os.path.join(TASK_DIR, target_fn)
            if os.path.exists(dst):
                if target_fn != fn:
                    flash(
                        f'configs/{target_fn} 已存在（同一主播的另一个副本），'
                        f'无法按目标名恢复。请先决定保留哪一份。', 'error')
                else:
                    flash(f'configs/{fn} 已存在，请先处理同名文件。', 'error')
                return _back()
            try:
                if renamed_to_new:
                    with open(src, 'r', encoding='utf-8') as f:
                        body = f.read()
                    body_updated = body.replace(
                        f'./直播回放/原视频/{old_taskname}',
                        f'./直播回放/原视频/{new_taskname}',
                    )
                    _atomic_write_text(dst, body_updated)
                    os.remove(src)
                    flash(f'已恢复启用 {fn}，并改用新名 {target_fn}。DMR 会在下个检查周期自动加载。', 'success')
                else:
                    os.replace(src, dst)
                    if target_fn != fn:
                        flash(f'已启用 {fn}，并恢复成原名 {target_fn}。'
                              f'DMR 会在下个检查周期自动加载。', 'success')
                    else:
                        flash(f'已启用 {fn}。DMR 会在下个检查周期自动加载。', 'success')
            except Exception as e:
                flash(f'启用失败：{e}', 'error')
            return _back()

        @app.route('/tasks/remove/<filename>', methods=['POST'])
        @self.login_required
        def task_remove(filename):
            """永久删除。要求表单里带上 ``confirm=yes``，防误触。"""
            if request.form.get('confirm') != 'yes':
                flash('删除操作需要二次确认。', 'error')
                return redirect(url_for('tasks_manage'))
            fn = safe_config_name(filename)
            if fn is None:
                flash('非法的配置文件名。', 'error')
                return redirect(url_for('tasks_manage'))
            removed = []
            for d in (TASK_DIR, DISABLED_DIR):
                p = os.path.join(d, fn)
                if os.path.exists(p):
                    try:
                        os.remove(p)
                        removed.append(d)
                    except Exception as e:
                        flash(f'删除 {p} 失败：{e}', 'error')
                # 顺手清掉原子写可能留下的残骸（正常流程不会有，
                # 但崩溃/断电后可能剩一个 xxx.yml.tmp）
                tmp = p + '.tmp'
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
            if removed:
                flash(f'已彻底删除 {fn}（配置文件；已有录播文件不受影响）。',
                      'success')
            else:
                flash(f'{fn} 不存在。', 'error')
            return redirect(url_for('tasks_manage'))

        @app.route('/config/create', methods=['GET', 'POST'])
        @self.login_required
        def config_create():
            return config_edit(filename=None)

        @app.route('/config/edit/<filename>', methods=['GET', 'POST'])
        @self.login_required
        def config_edit(filename):
            config_dir = TASK_DIR
            content = ""
            check_result = None
            # 「停用」的任务在 configs/temp/，任务管理页的「编辑」链接同样指向这里。
            # 旧实现只在 configs/ 查，于是点停用任务的编辑必然 File not found ——
            # 用户得先启用再编辑，非常反直觉。现在两个目录都找，
            # 并且**保存回原目录**：编辑一个停用中的任务不会把它偷偷启用。
            in_disabled_dir = False

            # filename 为 None = 新建（config_create 直接调用本函数）
            if filename is not None:
                filename = safe_config_name(filename)
                if filename is None:
                    flash('非法的配置文件名。', 'error')
                    return redirect(url_for('config_list'))

            if filename:
                filepath = os.path.join(config_dir, filename)
                if not os.path.exists(filepath):
                    alt = os.path.join(DISABLED_DIR, filename)
                    if os.path.exists(alt):
                        filepath = alt
                        in_disabled_dir = True
                    else:
                        flash(f'File {filename} not found.', 'error')
                        return redirect(url_for('config_list'))

                if request.method == 'GET':
                    try:
                        with open(filepath, 'r', encoding='utf-8') as f:
                            content = f.read()
                    except OSError as e:
                        flash(f'读取 {filename} 失败：{e}', 'error')
                        return redirect(url_for('config_list'))

            if request.method == 'POST':
                action = request.form.get('action', '')
                edit_mode = request.form.get('edit_mode', 'yaml')
                new_filename = request.form.get('new_filename', filename)

                if edit_mode == 'form' and filename:
                    from .settings_store import apply_task_form, extract_task_form
                    try:
                        with open(filepath, 'r', encoding='utf-8') as f:
                            existing_text = f.read()
                    except OSError as e:
                        flash(f'读取 {filename} 失败：{e}', 'error')
                        return redirect(url_for('config_list'))
                    try:
                        content = apply_task_form(existing_text, request.form)
                    except ValueError as e:
                        flash(str(e), 'error')
                        return render_template(
                            'config_edit.html', filename=filename,
                            content=existing_text, check_result=None,
                            disabled=in_disabled_dir,
                            task_form=extract_task_form(existing_text),
                        )
                else:
                    content = request.form.get('content', '')
                    # Normalize line endings to avoid triple spacing (CRLF -> LF)
                    content = content.replace('\r\n', '\n')

                # 表单里的新文件名同样来自用户输入，必须过一遍白名单
                new_filename = safe_config_name(new_filename)
                if new_filename is None:
                    flash('非法的配置文件名（只允许 configs/ 下的单层 .yml）。', 'error')
                    return redirect(url_for('config_list'))

                # Validation
                try:
                    yaml.safe_load(content)
                    valid = True
                    check_result = "YAML Format OK"
                except Exception as e:
                    valid = False
                    check_result = f"YAML Error: {e}"

                if action == 'save':
                    if filename and (filename.startswith('example-') or filename.lower() == 'global.yml'):
                        flash('全局配置或示例文件不支持通过 WebUI 修改。', 'error')
                        return redirect(url_for('config_list')), 403
                    if new_filename and new_filename.lower() == 'global.yml':
                        flash('不允许覆盖全局配置文件 global.yml。', 'error')
                        return redirect(url_for('config_list')), 403

                    if valid:
                        if not new_filename.endswith('.yml'):
                            new_filename += '.yml'

                        # 保存目录 = 原目录（新建则写 configs/）
                        save_dir = DISABLED_DIR if in_disabled_dir else config_dir
                        save_path = os.path.join(save_dir, new_filename)

                        # ⚠️ 改名时旧文件必须删掉，否则会留下两份同房间号的配置
                        #    （DMR 会把它们当成两个任务，同一场直播录两遍）。
                        renamed = bool(filename) and new_filename != filename
                        if renamed:
                            other_dir = DISABLED_DIR if in_disabled_dir else TASK_DIR
                            if os.path.exists(os.path.join(other_dir, new_filename)):
                                flash(
                                    f'另一侧已存在 {new_filename}'
                                    f'（{"启用中" if in_disabled_dir else "已停用"}），'
                                    f'改名冲突，请先处理那个文件。', 'error')
                                return redirect(url_for('config_list'))
                            if os.path.exists(save_path):
                                flash(f'{new_filename} 已存在，无法改名保存。', 'error')
                                return redirect(url_for('config_list'))
                        try:
                            # 原子写：写一半崩溃不至于毁掉一份能用的任务配置
                            # （DMR 会热加载 configs/，坏文件会让任务消失）
                            _atomic_write_text(save_path, content)
                            if renamed:
                                try:
                                    os.remove(os.path.join(save_dir, filename))
                                except OSError as e:
                                    flash(f'新文件已写好，但旧文件 {filename} '
                                          f'删除失败：{e}', 'error')
                            flash(f'Config {new_filename} saved successfully.', 'success')
                            return redirect(url_for('config_list'))
                        except Exception as e:
                            flash(f'Error saving file: {e}', 'error')
                    else:
                        flash('Invalid YAML format. Please fix errors before saving.', 'error')

            task_form = None
            if filename and not filename.startswith('example-') and filename.lower() != 'global.yml':
                from .settings_store import extract_task_form
                task_form = extract_task_form(content)
            return render_template('config_edit.html', filename=filename,
                                   content=content, check_result=check_result,
                                   disabled=in_disabled_dir,
                                   task_form=task_form)

        @app.route('/config/delete/<filename>', methods=['POST'])
        @self.login_required
        def config_delete(filename):
            config_dir = 'configs'
            filename = safe_config_name(filename)
            if filename is None:
                flash('非法的配置文件名。', 'error')
                return redirect(url_for('config_list'))
            if filename:
                if filename.startswith('example-') or filename.lower() == 'global.yml':
                    flash('全局配置或示例文件不支持删除。', 'error')
                    return redirect(url_for('config_list')), 403
                
                filepath = os.path.join(config_dir, filename)
                if os.path.exists(filepath):
                    try:
                        os.remove(filepath)
                        flash(f'Config {filename} deleted successfully.', 'success')
                    except Exception as e:
                        flash(f'Error deleting file: {e}', 'error')
                else:
                    flash(f'File {filename} not found.', 'error')
            return redirect(url_for('config_list'))

        @app.route('/api/failed_uploads/retry/<uuid>', methods=['POST'])
        @self.login_required
        def failed_uploads_retry(uuid):
            if self.engine and 'uploader' in self.engine.plugin_dict:
                uploader = self.engine.plugin_dict['uploader']['class']
                if uploader:
                    if uploader.retry_task(uuid):
                        return {'status': 'success', 'message': 'Task retry scheduled.'}
                    else:
                        return {'status': 'error', 'message': 'Task not found or failed to retry.'}
            return {'status': 'error', 'message': 'Uploader not available.'}

        @app.route('/api/failed_uploads/delete/<uuid>', methods=['POST'])
        @self.login_required
        def failed_uploads_delete(uuid):
            if self.engine and 'uploader' in self.engine.plugin_dict:
                uploader = self.engine.plugin_dict['uploader']['class']
                if uploader:
                    if uploader.delete_failed_task(uuid):
                        return {'status': 'success', 'message': 'Task deleted.'}
                    else:
                        return {'status': 'error', 'message': 'Task not found.'}
            return {'status': 'error', 'message': 'Uploader not available.'}

        # ── 网盘备份统一页（通道 A：DMR rclone 上传 + 通道 B：BaiduBackupd 冷备）──
        @app.route('/backup-panel')
        @self.login_required
        def backup_panel():
            return render_template('backup.html')

        # 「完整面板」入口：页面上的链接固定写 /backup/。
        #   * 走 Tailscale HTTPS 时，Serve 把 /backup 挂到 127.0.0.1:19810，请求根本到不了这里；
        #   * 直连 http://<主机>:5000 时落到 Flask，在这里 302 到同主机的 BaiduBackupd 端口。
        # 这样不靠前端猜端口，任何访问方式点击都能打开。
        @app.route('/backup')
        @app.route('/backup/')
        @self.login_required
        def backup_full_panel_redirect():
            from urllib.parse import urlsplit
            host = urlsplit('//' + (request.host or '127.0.0.1')).hostname or '127.0.0.1'
            if ':' in host:
                host = f'[{host}]'
            port = self.backup_client.public_port() if hasattr(self.backup_client, 'public_port') else 19810
            return redirect(f'http://{host}:{port}/', code=302)

        @app.route('/api/backup/status')
        @self.login_required
        def api_backup_status():
            snap = self.get_tasks_data()

            def _names(t):
                return [str((f or {}).get('name') or '') for f in (t.get('files') or []) if f]

            uploading = [{
                'name': '、'.join(_names(t)) or '（无文件名）',
                'file_count': len(_names(t)),
                'account': t.get('account'),
                'engine': t.get('engine'),
                'status': t.get('status'),
                'is_sync': bool(t.get('is_sync')),
            } for t in (snap.get('upload_tasks') or [])]
            failed = [{
                'uuid': t.get('uuid'),
                'name': '、'.join(_names(t)) or '（无文件名）',
                'file_count': len(_names(t)),
                'account': t.get('account'),
                'engine': t.get('engine'),
            } for t in (snap.get('failed_tasks') or [])]
            return {
                'ok': True,
                'dmr_upload': {
                    'uploading': uploading,
                    'failed': failed,
                    'uploading_count': len(uploading),
                    'failed_count': len(failed),
                },
                'backupd': self.backup_client.get_status(),
            }

        @app.route('/api/backup/files')
        @self.login_required
        def api_backup_files():
            try:
                limit = int(request.args.get('limit') or 120)
            except (TypeError, ValueError):
                limit = 120
            return self.backup_client.get_files(
                q=request.args.get('q') or '',
                status=request.args.get('status') or 'all',
                limit=limit,
            )

        @app.route('/api/backup/events')
        @self.login_required
        def api_backup_events():
            try:
                limit = int(request.args.get('limit') or 200)
            except (TypeError, ValueError):
                limit = 200
            return self.backup_client.get_events(
                level=request.args.get('level') or 'all',
                date=(request.args.get('date') or '').strip(),
                limit=limit,
            )

        @app.route('/api/backup/runs')
        @self.login_required
        def api_backup_runs():
            try:
                limit = int(request.args.get('limit') or 20)
            except (TypeError, ValueError):
                limit = 20
            return self.backup_client.get_runs(limit=limit)

        @app.route('/api/backup/log')
        @self.login_required
        def api_backup_log():
            try:
                lines = int(request.args.get('lines') or 60)
            except (TypeError, ValueError):
                lines = 60
            return self.backup_client.get_log_tail(lines=lines)

        @app.route('/api/backup/action/<action>', methods=['POST'])
        @self.login_required
        def api_backup_action(action):
            if action not in ALLOWED_ACTIONS:
                return {'ok': False, 'error': f'Unsupported action: {action}'}, 400
            res = self.backup_client.trigger_action(action)
            if not res.get('available'):
                return res, 502
            if res.get('ok') is False:
                return res, int(res.get('http_status') or 400)
            return res

        @app.route('/api/failed_renders/retry/<uuid>', methods=['POST'])
        @self.login_required
        def failed_renders_retry(uuid):
            if self.engine and 'render' in self.engine.plugin_dict:
                render = self.engine.plugin_dict['render']['class']
                if render:
                    if render.retry_task(uuid):
                        return {'status': 'success', 'message': 'Task retry scheduled.'}
                    else:
                        return {'status': 'error', 'message': 'Task not found or failed to retry.'}
            return {'status': 'error', 'message': 'Render not available.'}

        @app.route('/api/failed_renders/delete/<uuid>', methods=['POST'])
        @self.login_required
        def failed_renders_delete(uuid):
            if self.engine and 'render' in self.engine.plugin_dict:
                render = self.engine.plugin_dict['render']['class']
                if render:
                    if render.delete_failed_task(uuid):
                        return {'status': 'success', 'message': 'Task deleted.'}
                    else:
                        return {'status': 'error', 'message': 'Task not found.'}
            return {'status': 'error', 'message': 'Render not available.'}

        return app

    def _state_repo(self):
        """拿到状态库实例（拿不到就返回 None）。

        状态库是注入到 **downloader 插件**的（见 DMR/__init__.py 的
        ``plugin_config['state_repo']`），不在 engine 上。
        engine 上只有主程序的 ``DanmakuRepo.state_repo``，那是另一层对象，
        这里两个都试一下，避免依赖某一种装配方式。
        """
        if not self.engine:
            return None
        plugin = (self.engine.plugin_dict or {}).get('downloader') or {}
        repo = getattr(plugin.get('class'), 'state_repo', None)
        if repo is not None:
            return repo
        return getattr(self.engine, 'state_repo', None)

    def _task_output_dirs(self):
        """``{taskname: 录制目录绝对路径}``，取自各任务的 ``output_dir``。

        为什么不直接拼 ``source_root()/<主播名>``：任务名和目录名**并不总是**
        一致（老配置沿用旧目录名、有的任务加了后缀）。用配置里声明的
        ``output_dir`` 才是唯一可靠映射，而且它本来就是写盘用的那个路径。
        """
        out = {}
        if not (self.engine and 'downloader' in self.engine.plugin_dict):
            return out
        downloader = self.engine.plugin_dict['downloader'].get('class')
        if not downloader:
            return out
        for taskname, task in (getattr(downloader, 'download_tasks', None) or {}).items():
            d = getattr(task, 'output_dir', None)
            if not d:
                continue
            # 配置里普遍写相对路径（./直播回放/原视频/xx），相对的是项目根
            out[str(taskname)] = d if os.path.isabs(d) else os.path.join(ROOT, d)
        return out

    def get_last_live_map(self):
        """``{taskname: 最后开播时间戳}`` —— 状态库为主，目录为辅。

        **为什么需要两路**（2026-12-12 实测）：
          * 状态库 ``sessions`` 表只有 31 行 / 12 个任务，而任务有 44 个、
            主播目录 56 个。其余三十多个任务一律落在「很久没开播」，
            用户看到的排序就等于没排 —— 但实际上它们当中不少昨晚还在录
            （``直播回放/原视频/忧郁敏`` 最新文件就在几个小时前）。
            状态库是 2026-11 才落地的，历史场次根本没进去。
          * 目录里的文件名自带开播时刻（``{CTIME}`` 模板），是现成的权威数据。

        合并规则：**取两者较大值**。状态库更新则用状态库；状态库没有记录
        （或记录比磁盘旧）就用目录。任一来源异常都只丢这一路，不让整页 500。

        成本：56 个目录 scandir 实测 2ms，另有 30 秒缓存兜住每秒轮询。
        """
        out = {}

        # ── 1. 状态库（最准，开播时刻是录下来的，不是文件名推的） ──
        repo = self._state_repo()
        if repo is not None:
            try:
                for s in repo.list_sessions():
                    ts = int(s.started_at or 0)
                    if ts > out.get(s.taskname, 0):
                        out[s.taskname] = ts
            except Exception as e:                            # noqa: BLE001
                self.logger.warning(f'读取状态库场次失败，改用录制目录推算：{e}')

        # ── 2. 录制目录（覆盖状态库里没有的任务） ──────────────────
        try:
            for taskname, path in self._task_output_dirs().items():
                ts = newest_start_in_dir(path)
                if ts > out.get(taskname, 0):
                    out[taskname] = ts
        except Exception as e:                                # noqa: BLE001
            self.logger.warning(f'扫描录制目录失败，仅用状态库排序：{e}')

        return out

    # ──────────────────────────────────────────────────────────────
    # 运行状态 / 控制台 / 重启（2026-12-23 新增）
    # ──────────────────────────────────────────────────────────────
    @staticmethod
    def _version_text() -> str:
        """运行中的 DMR 版本号。main.py 以 __main__ 运行时才有 VERSION 属性。"""
        try:
            import __main__
            v = getattr(__main__, 'VERSION', None)
            if v:
                return str(v)
        except Exception:                                     # noqa: BLE001
            pass
        return ''

    def get_runtime_status(self) -> dict:
        """运行状态快照：进程、uptime、日志活性、各队列计数。

        判断「程序是否在启用」的三条硬指标都在这：
          1. 这个接口能返回（WebUI 线程在跑 = 进程活着）；
          2. ``log.age_seconds``：当前日志最后写入距今多少秒；
          3. ``log.last_heartbeat``：最近一条 [心跳]（空闲时最长 30 分钟一条）。
        """
        now = time.time()
        boot = float(getattr(self, 'boot_time', now) or now)
        log_info = {'file': '', 'size': 0, 'mtime': 0.0, 'age_seconds': None,
                    'last_heartbeat': None}
        try:
            log_path = find_current_log('logs')
        except Exception as e:                                # noqa: BLE001
            self.logger.warning(f'查找当前日志失败：{e}')
            log_path = None
        if log_path:
            try:
                st = os.stat(log_path)
                log_info.update(
                    file=os.path.basename(log_path),
                    size=st.st_size,
                    mtime=st.st_mtime,
                    age_seconds=max(0.0, now - st.st_mtime),
                )
            except OSError:
                pass
            try:
                hb = scan_last_heartbeat(log_path)
                if hb:
                    log_info['last_heartbeat'] = hb
            except Exception as e:                            # noqa: BLE001
                self.logger.debug(f'扫描心跳失败：{e}')

        counts = {'recording': 0, 'render_queue': 0, 'upload_queue': 0,
                  'failed_renders': 0, 'failed_uploads': 0}
        try:
            from contextlib import nullcontext
            plugins = (getattr(self.engine, 'plugin_dict', None) or {}) if self.engine else {}
            dl = (plugins.get('downloader') or {}).get('class')
            if dl is not None:
                with getattr(dl, '_lock', nullcontext()):
                    dl_tasks = list((getattr(dl, 'download_tasks', None) or {}).values())
                for task in dl_tasks:
                    if not getattr(task, 'stoped', True):
                        counts['recording'] += 1
            rn = (plugins.get('render') or {}).get('class')
            if rn is not None:
                with getattr(rn, '_lock', nullcontext()):
                    counts['render_queue'] = len(getattr(rn, 'render_tasks', None) or {})
                    counts['failed_renders'] = len(getattr(rn, 'failed_tasks', None) or {})
            up = (plugins.get('uploader') or {}).get('class')
            if up is not None:
                with getattr(up, '_lock', nullcontext()):
                    counts['upload_queue'] = len(getattr(up, 'upload_tasks', None) or {})
                    counts['failed_uploads'] = len(getattr(up, 'failed_tasks', None) or {})
        except Exception as e:                                # noqa: BLE001
            self.logger.warning(f'读取队列计数失败：{e}')

        mem_mb = None
        try:
            import psutil
            mem_mb = round(psutil.Process(os.getpid()).memory_info().rss / 1048576, 1)
        except Exception:                                     # noqa: BLE001
            mem_mb = None

        uptime = max(0.0, now - boot)
        return {
            'ok': True,
            'pid': os.getpid(),
            'boot_time': boot,
            'now': now,
            'uptime_seconds': uptime,
            'uptime_text': format_uptime(uptime),
            'hostname': socket.gethostname(),
            'version': self._version_text(),
            'memory_mb': mem_mb,
            'log': log_info,
            'counts': counts,
            'metrics': collect_system_metrics(self.engine),
        }

    def get_console_tail(self, *, name: str = '', offset=None, level: str = 'info',
                         limit: int = 300) -> dict:
        """控制台输出 tail 接口的后端实现（详见 ``console_tail.tail_log``）。"""
        logs_dir = 'logs'
        path = None
        if name and is_log_filename(name):
            cand = os.path.join(logs_dir, name)
            if os.path.exists(cand):
                path = cand
        if path is None:
            path = find_current_log(logs_dir)
            # 客户端指定的文件已经不在（被轮转/清理）→ 强制 reset 到新文件
            offset = None
        if path is None:
            return {'lines': [], 'offset': 0, 'reset': True, 'size': 0, 'mtime': 0.0,
                    'file': '', 'more': False,
                    'error': 'logs/ 下没有找到 DMR 日志文件'}
        if name and is_log_filename(name) and os.path.basename(path) != name:
            offset = None
        return tail_log(path, offset=offset, level=level, limit=limit)

    def trigger_restart(self) -> dict:
        """从 WebUI 触发优雅重启：后台拉起 ``tools/restart_dmr.py``（脱离本进程）。

        ⚠️ WebUI 跑在 DMR 进程里，重启会先停掉本进程，所以：
          1. 用 DETACHED_PROCESS + 新进程组启动，父进程退出后子进程继续跑；
          2. 立即返回，不等它；页面侧轮询 ``/api/runtime/status`` 直到重新连上；
          3. 60 秒内拒绝重复触发（防手抖连点把重启流程撞乱）。
        """
        script = os.path.join(ROOT, 'tools', 'restart_dmr.py')
        if not os.path.exists(script):
            return {'ok': False, 'message': '找不到 tools/restart_dmr.py，无法重启。'}
        marker = os.path.join(TEMP, 'webui_restart.ts')
        now = time.time()
        with _restart_lock:
            try:
                if os.path.exists(marker):
                    with open(marker, 'r', encoding='utf-8') as f:
                        last = float((f.read() or '').strip() or 0)
                    if 0 <= now - last < 60:
                        return {'ok': False,
                                'message': '重启流程刚被触发过（1 分钟内不重复执行），请稍候。'}
            except (OSError, ValueError):
                pass
            try:
                os.makedirs(TEMP, exist_ok=True)
                _atomic_write_text(marker, str(now))
            except OSError as e:
                self.logger.debug(f'写入重启标记失败（忽略）：{e}')
        try:
            os.makedirs('logs', exist_ok=True)
        except OSError:
            pass
        flags = 0
        if os.name == 'nt':
            flags = (getattr(subprocess, 'DETACHED_PROCESS', 0)
                     | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
        try:
            with open(os.path.join('logs', 'webui_restart.log'), 'ab') as out:
                subprocess.Popen(
                    [sys.executable, script],
                    cwd=ROOT, stdin=subprocess.DEVNULL, stdout=out,
                    stderr=subprocess.STDOUT, creationflags=flags, close_fds=True)
        except Exception as e:                                # noqa: BLE001
            self.logger.error(f'WebUI 触发重启失败：{type(e).__name__}: {e}')
            return {'ok': False, 'message': f'触发重启失败：{e}'}
        self.logger.info('WebUI 收到重启请求，已拉起 tools/restart_dmr.py（优雅重启），'
                         '过程输出见 logs/webui_restart.log。')
        return {'ok': True,
                'message': '已触发优雅重启：正在录制的分段会收尾切段，'
                           '约 10~60 秒后本页自动恢复。'}

    def trigger_stop(self) -> dict:
        """从 WebUI 触发优雅停止：脱离进程拉起 ``tools/stop_dmr.py``。"""
        script = os.path.join(ROOT, 'tools', 'stop_dmr.py')
        if not os.path.exists(script):
            return {'ok': False, 'message': '找不到 tools/stop_dmr.py，无法停止。'}
        try:
            os.makedirs('logs', exist_ok=True)
        except OSError:
            pass
        flags = 0
        if os.name == 'nt':
            flags = (getattr(subprocess, 'DETACHED_PROCESS', 0)
                     | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
        try:
            with open(os.path.join('logs', 'webui_stop.log'), 'ab') as out:
                subprocess.Popen(
                    [sys.executable, script],
                    cwd=ROOT, stdin=subprocess.DEVNULL, stdout=out,
                    stderr=subprocess.STDOUT, creationflags=flags, close_fds=True)
        except Exception as e:                                # noqa: BLE001
            self.logger.error(f'WebUI 触发停止失败：{type(e).__name__}: {e}')
            return {'ok': False, 'message': f'触发停止失败：{e}'}
        self.logger.info('WebUI 收到停止请求，已拉起 tools/stop_dmr.py。')
        return {'ok': True, 'message': '已触发优雅停止，录制分段会尽量收尾改名后退出。'}

    def get_tasks_data(self):
        from contextlib import nullcontext
        # Get Recording Tasks
        recording_tasks = []
        if self.engine and 'downloader' in self.engine.plugin_dict:
            downloader = self.engine.plugin_dict['downloader']['class']
            if downloader:
                with getattr(downloader, '_lock', nullcontext()):
                    dl_items = list(downloader.download_tasks.items())
                for taskname, task in dl_items:
                    # Basic info
                    status = 1 if not getattr(task, 'stoped', True) else 0
                    # 未开播时「时长」列给一个破折号，而不是再写一遍「未开播」——
                    # 状态列已经有徽章写着「未开播」，两列同一句话读起来像 bug。
                    duration = '—'

                    if status == 1:
                        if hasattr(task, 'segment_start_time'):
                             delta = datetime.now() - task.segment_start_time
                             duration = str(delta).split('.')[0]
                    
                    recording_tasks.append({
                        'name': taskname,
                        'platform': task.plat,
                        'url': task.url,
                        'status': status,
                        'duration': duration
                    })

        # ── 排序：正在录的最前，其余按最后开播时间倒序 ──────────────────
        # 「概况」页的第一诉求是「现在有谁在播」，40 多个任务里通常只有
        # 两三个在录。用户 2026-12-12 的要求：未开播的不必收起，
        # 但**刚播过的要排在前面**，很久没播的沉到最后 —— 这样不用翻页
        # 也能看出「最近活跃的是谁」。
        last_live = self.get_last_live_map()
        now_ts = time.time()
        for t in recording_tasks:
            ts = last_live.get(t['name'], 0)
            t['last_live_ts'] = ts
            t['last_live_text'] = humanize_ago(ts, now_ts)
        recording_tasks = sort_recording_tasks(recording_tasks, last_live)

        # Get Upload Tasks
        upload_tasks_list = []
        failed_tasks_list = []
        if self.engine and 'uploader' in self.engine.plugin_dict:
            uploader = self.engine.plugin_dict['uploader']['class']
            if uploader:
                with getattr(uploader, '_lock', nullcontext()):
                    up_items = list(uploader.upload_tasks.items())
                    up_failed = list(uploader.failed_tasks.items())
                for uuid, task in up_items:
                    upload_tasks_list.append({
                        'files': [{'name': os.path.basename(f.path)} for f in task.get('files', [])],
                        'account': task.get('args', {}).get('account', 'Unknown'),
                        'engine': task.get('engine', 'Unknown'),
                        'is_sync': bool(task.get('stream_queue')),
                        'status': task.get('status', 'waiting')
                    })
                
                for uuid, task in up_failed:
                    failed_tasks_list.append({
                        'uuid': uuid,
                        'files': [{'name': os.path.basename(f.path)} for f in task.get('files', [])],
                        'account': task.get('args', {}).get('account', 'Unknown'),
                        'engine': task.get('engine', 'Unknown'),
                        'command': task.get('command'),
                    })

        # Get Render Tasks
        render_tasks_list = []
        failed_renders_list = []
        if self.engine and 'render' in self.engine.plugin_dict:
            render = self.engine.plugin_dict['render']['class']
            if render:
                with getattr(render, '_lock', nullcontext()):
                    rn_items = list(render.render_tasks.items())
                    rn_failed = list(render.failed_tasks.items())
                for uuid, task in rn_items:
                    video_path = task.get('video').path if task.get('video') else 'Unknown'
                    render_tasks_list.append({
                        'video': os.path.basename(video_path),
                        'output': os.path.basename(task.get('output', 'Unknown')),
                        'mode': task.get('mode', 'Unknown'),
                        'status': task.get('status', 'waiting')
                    })
                
                for uuid, task in rn_failed:
                    video_path = task.get('video').path if task.get('video') else 'Unknown'
                    failed_renders_list.append({
                        'uuid': uuid,
                        'video': os.path.basename(video_path),
                        'output': os.path.basename(task.get('output', 'Unknown')),
                        'mode': task.get('mode', 'Unknown'),
                    })
        
        return {
            'recording_tasks': recording_tasks, 
            'upload_tasks': upload_tasks_list, 
            'failed_tasks': failed_tasks_list,
            'render_tasks': render_tasks_list,
            'failed_renders': failed_renders_list
        }

    def start_helper(self):
        try:
            from werkzeug.serving import make_server
            self.webapp = self.create_app()
            self._server = make_server(self.host, self.port, self.webapp, threaded=True)
            self._server.serve_forever()
        except OSError as e:
            # 最常见的两个：端口被占（10048/10013）、没有绑定该地址的权限。
            # 这个函数跑在 daemon 线程里，异常默认只会往 stderr 吐一段 traceback，
            # 主程序照常跑、日志里也没有「WebUI 挂了」的明确记录 ——
            # 用户只会看到「网页打不开」。这里必须留下一条能查的 ERROR。
            self.logger.error(
                f'Web UI 启动失败（{self.host}:{self.port}）：{e}。'
                f'可能原因：端口被占用，或该地址没有监听权限。'
                f'WebUI 不可用，但录制/渲染/上传不受影响。')
        except Exception as e:                                   # noqa: BLE001
            self.logger.error(f'Web UI 启动异常：{type(e).__name__}: {e}')

    @staticmethod
    def _format_webui_urls(host: str, port: int, *, probe_tailscale: bool = True) -> list[str]:
        """生成可直接在终端 Ctrl+左键点击打开的 WebUI 地址行（URL 末尾不贴标点）。"""
        local_host = '127.0.0.1' if str(host or '').strip() in ('0.0.0.0', '::', '', '*') else str(host).strip()
        local_url = f'http://{local_host}:{port}/'
        lines = [f'  本机: {local_url}']
        if probe_tailscale:
            try:
                import importlib.util
                mod_path = os.path.join(ROOT, 'tools', 'open_webui.py')
                if os.path.exists(mod_path):
                    spec = importlib.util.spec_from_file_location('_dmr_open_webui', mod_path)
                    if spec and spec.loader:
                        mod = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(mod)
                        urls = mod.discover_webui_urls(ROOT, probe_tailscale=True)
                        remote = urls.get('https') or urls.get('ts_http') or ''
                        if remote and remote != local_url:
                            lines.append(f'  远程: {remote}')
            except Exception:
                pass
        return lines

    def start(self):
        self._server = None
        self.webapp_thread = threading.Thread(target=self.start_helper,
                                             daemon=True,
                                             name='DMR-WebUI')
        self.webapp_thread.start()
        self.stoped = False
        url_lines = self._format_webui_urls(self.host, self.port)
        self.logger.info('WebUI 管理（Ctrl+左键打开）:')
        for ln in url_lines:
            self.logger.info(ln)

    def stop(self):
        self.stoped = True
        srv = getattr(self, '_server', None)
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception as e:                               # noqa: BLE001
                self.logger.debug(f'关闭 WebUI server 失败: {e}')
            self._server = None
