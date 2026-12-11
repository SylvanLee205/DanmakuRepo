import logging
import threading
import queue
import secrets
import os
import re
import time
import yaml
import glob
from flask import Flask, request, render_template, redirect, url_for, flash, session
from functools import wraps
from datetime import datetime, timedelta

from DMR.utils import *
# DMR.utils 是「星号重导出」的集中地，但它只导 utils/ 下的子模块，
# 不含 DMR/paths.py —— paths 里的 ROOT/CONFIGS/TEMP 从来没有进过 utils。
# 这里必须显式导入，否则 .temp/ 下持久化会话密钥会直接 NameError。
from DMR.paths import TEMP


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


def sort_recording_tasks(tasks):
    """正在录的排前面，同组内按主播名（中文按拼音序）排。

    为什么排序要放在后端（而不是只在前端 sort）：
    ``/api/tasks`` 是共用接口，将来别的客户端（脚本、别的页面）也吃这份数据。
    前端排序只能救「概况」页，接口本身的顺序仍然是乱的。

    二级键取名字是**必须**的：状态相同的任务之间如果顺序不稳定，
    概况页每秒重排一次就会看到卡片来回跳。
    """
    def _key(t):
        return (0 if t.get('status') == 1 else 1, str(t.get('name', '')))
    return sorted(tasks, key=_key)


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
                return redirect(url_for('login', next=request.url))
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

        # ── 「保持登录」的时长 ─────────────────────────────────────────
        # 默认 Flask 的会话是「浏览器会话级」：手机上切到别的 App、系统回收
        # 后台，Cookie 就可能没了，回来还得重新敲 16 位强口令。
        # 勾了「保持 30 天」→ session.permanent = True，按下面的时长存活。
        # 没勾 → 仍是会话级，关掉浏览器即失效。
        app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)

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
                    # 记住我：只有勾了才延长到 30 天（复选框默认勾选，
                    # 因为这个 WebUI 基本只在本人设备上开）
                    session.permanent = bool(request.form.get('remember'))
                    # 登录后跳回原来想去的页面（被 login_required 拦截时带过来的）
                    nxt = request.args.get('next') or ''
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

        # 保留之前的兼容性
        @app.route('/api/put_message', methods=['POST'])
        @self.login_required
        def api_v1_func():
            req_data = request.get_json()
            message = PipeMessage(**req_data['data'])
            self.send_queue.put(message)
            return 'success', 200

        @app.route('/tasks')
        @self.login_required
        def tasks_page():
            return render_template('tasks.html', **self.get_tasks_data())

        @app.route('/api/tasks')
        @self.login_required
        def tasks_api():
            return self.get_tasks_data()

        @app.route('/api/check_config', methods=['POST'])
        @self.login_required
        def check_config_api():
            try:
                content = request.json.get('content')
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
            fn = safe_config_name(filename)
            if fn is None:
                flash('非法的配置文件名。', 'error')
                return redirect(url_for('tasks_manage'))
            src = os.path.join(DISABLED_DIR, fn)
            if not os.path.exists(src):
                flash(f'configs/temp/{fn} 不存在。', 'error')
                return redirect(url_for('tasks_manage'))

            # 恢复时把「停用撞名」打上的 -YYYYmmddHHMMSS 后缀去掉，
            # 否则 DMR 会当成一个新任务（任务名 = 文件名去前缀），
            # 之前记的录制进度/待上传队列全对不上（logs/dmr_state.db 按任务名索引）。
            #
            # 注意要在**去掉 .yml 之后**再匹配，否则 ``$`` 永远对不上
            # （文件名以 ``.yml`` 结尾，不是以那 14 位数字结尾）。
            target_fn = fn
            ext = '.yml' if fn.lower().endswith('.yml') else ''
            stem = fn[:len(fn) - len(ext)] if ext else fn
            m = RE_DISABLE_SUFFIX.search(stem)
            if m:
                restored = stem[:m.start()] + ext
                if safe_config_name(restored):
                    target_fn = restored

            dst = os.path.join(TASK_DIR, target_fn)
            if os.path.exists(dst):
                if target_fn != fn:
                    flash(
                        f'configs/{target_fn} 已存在（同一主播的另一个副本），'
                        f'无法按原名恢复。请先决定保留哪一份。', 'error')
                else:
                    flash(f'configs/{fn} 已存在，请先处理同名文件。', 'error')
                return redirect(url_for('tasks_manage'))
            try:
                os.replace(src, dst)
                if target_fn != fn:
                    flash(f'已启用 {fn}，并恢复成原名 {target_fn}。'
                          f'DMR 会在下个检查周期自动加载。', 'success')
                else:
                    flash(f'已启用 {fn}。DMR 会在下个检查周期自动加载。', 'success')
            except Exception as e:
                flash(f'启用失败：{e}', 'error')
            return redirect(url_for('tasks_manage'))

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
                content = request.form.get('content', '')
                # Normalize line endings to avoid triple spacing (CRLF -> LF)
                content = content.replace('\r\n', '\n')
                action = request.form.get('action', '')
                new_filename = request.form.get('new_filename', filename)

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
                    if filename and filename.startswith('example-'):
                        flash('示例文件不支持修改。', 'error')
                        return redirect(url_for('config_list'))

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

            return render_template('config_edit.html', filename=filename,
                                   content=content, check_result=check_result,
                                   disabled=in_disabled_dir)

        @app.route('/config/delete/<filename>', methods=['POST'])
        @self.login_required
        def config_delete(filename):
            config_dir = 'configs'
            filename = safe_config_name(filename)
            if filename is None:
                flash('非法的配置文件名。', 'error')
                return redirect(url_for('config_list'))
            if filename:
                if filename.startswith('example-'):
                    flash('示例文件不支持删除。', 'error')
                    return redirect(url_for('config_list'))
                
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

    def get_tasks_data(self):
        # Get Recording Tasks
        recording_tasks = []
        if self.engine and 'downloader' in self.engine.plugin_dict:
            downloader = self.engine.plugin_dict['downloader']['class']
            if downloader:
                for taskname, task in downloader.download_tasks.items():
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

        # ── 排序：正在录的排前面，其余按名字 ────────────────────────────
        # 「概况」页的第一诉求是「现在有谁在播」，40 多个任务里通常只有
        # 两三个在录。不排序的话得一路翻到底才能确认，等于没有概况。
        # 排序放在后端做：/api/tasks 是共用接口，前端排序只解决概况页，
        # 别处（将来别的客户端）照样拿到乱序。
        recording_tasks = sort_recording_tasks(recording_tasks)

        # Get Upload Tasks
        upload_tasks_list = []
        failed_tasks_list = []
        if self.engine and 'uploader' in self.engine.plugin_dict:
            uploader = self.engine.plugin_dict['uploader']['class']
            if uploader:
                for uuid, task in uploader.upload_tasks.items():
                    upload_tasks_list.append({
                        'files': [{'name': os.path.basename(f.path)} for f in task.get('files', [])],
                        'account': task.get('args', {}).get('account', 'Unknown'),
                        'engine': task.get('engine', 'Unknown'),
                        'is_sync': bool(task.get('stream_queue')),
                        'status': task.get('status', 'waiting')
                    })
                
                for uuid, task in uploader.failed_tasks.items():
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
                for uuid, task in render.render_tasks.items():
                    video_path = task.get('video').path if task.get('video') else 'Unknown'
                    render_tasks_list.append({
                        'video': os.path.basename(video_path),
                        'output': os.path.basename(task.get('output', 'Unknown')),
                        'mode': task.get('mode', 'Unknown'),
                        'status': task.get('status', 'waiting')
                    })
                
                for uuid, task in render.failed_tasks.items():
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
            self.webapp = self.create_app()
            self.webapp.run(host=self.host, port=self.port,
                            debug=False, use_reloader=False)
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

    def start(self):
        self.webapp_thread = threading.Thread(target=self.start_helper,
                                             daemon=True,
                                             name='DMR-WebUI')
        self.webapp_thread.start()
        self.stoped = False
        self.logger.info(f'DanmakuRepo started at http://{self.host}:{self.port}')

    def stop(self):
        self.stoped = True
        # Flask 用 .run() 起来时没有干净的停止方式；线程是 daemon，
        # 主进程退出时它会跟着结束。要做到真正可控得换 waitress/gunicorn，
        # 但那会多一个依赖，而这里的需求只是"别拖住进程退出"。
