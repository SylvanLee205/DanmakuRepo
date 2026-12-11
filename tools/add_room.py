# -*- coding: utf-8 -*-
"""从剪贴板（或手动粘贴）读取抖音直播间链接，自动生成 configs/DMR-<主播名>.yml。

为什么要有这个脚本
------------------
手工加一个主播要：复制 DMR-灰蒙蒙.yml -> 改 url -> 改 output_dir -> 改文件名 ->
拖进 configs。四步全靠手，容易漏。而实际上一个任务真正个性化的只有两样：
**直播间地址** 和 **输出目录**（其余全部由 configs/global.yml 全局调控）。

所以这里做的就是把这两样自动化：
    复制直播间链接 -> 双击 DMR-添加主播.bat -> 完事

主播名不用手填：直接从抖音接口取（DMR.LiveAPI.douyin.get_info）。
取不到（比如主播下播、接口抽风）时，会请你手动敲一个名字，不会卡住。

生成后 DMR 会在下一个配置检查周期自动加载新文件（Config/__init__.py:225
检测新增的 DMR-*.yml 并 add_task_config），**不需要重启**。

用法：
    .venv\\Scripts\\python.exe tools\\add_room.py              # 读剪贴板
    .venv\\Scripts\\python.exe tools\\add_room.py --dry-run    # 只预览，不写文件
    .venv\\Scripts\\python.exe tools\\add_room.py "https://..."  # 直接给链接
"""
import argparse
import glob
import os
import re
import sys

# 控制台可能是 GBK（chcp 936），这里的中文 print 会 UnicodeEncodeError 直接崩。
# 2026-10-20 实测：stop_dmr.py 就栽在这上面，无人值守脚本必须容忍编码问题。
try:
    sys.stdout.reconfigure(errors='replace')
    sys.stderr.reconfigure(errors='replace')
except Exception as e:
    print(f'[警告] 控制台重配置失败（{type(e).__name__}: {e}），继续运行',
          file=sys.stderr)

UP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIGS = os.path.join(UP, 'configs')

TEMPLATE = """# DMR 录制任务 —— 由 tools/add_room.py 自动生成
# 添加时间: {ts}
# 主播: {name}    房间号: {rid}
# 除直播间地址与输出目录外，其余参数均由 configs/global.yml 全局调控。
common_event_args:
  auto_render: True
  auto_upload: True
  auto_clean: True
  auto_transcode: False

download_args:
  dltype: live
  url: '{url}'
  output_dir: {output_dir}
  output_name: '{{STREAMER.NAME}}-{{CTIME.YEAR}}年{{CTIME.MONTH:02d}}月{{CTIME.DAY:02d}}日{{CTIME.HOUR:02d}}点{{CTIME.MINUTE:02d}}分'
"""

# Windows 文件名非法字符
BAD_CHARS = '\\/:*?"<>|\r\n\t'


def yaml_squote(value: str) -> str:
    """把任意字符串安全地塞进 YAML 的单引号标量里。

    为什么必须做（2026-12-11 修）：``output_dir`` 原来是**不加引号**拼进模板的

        output_dir: ./直播回放/原视频/{name}

    主播名里只要带一个 `` #``（空格+井号），YAML 就把后面当成注释 ——
    实测 ``APEX #1`` 会让 output_dir 变成 ``./直播回放/原视频/APEX``，
    两个主播的产物叠进同一个目录。冒号、以 ``-`` / ``?`` 开头同理。

    YAML 单引号标量里唯一的转义是 ``''`` 表示一个单引号，够用且不破坏
    中文和 emoji（不像双引号要处理 ``\\n`` / ``\\u`` 那些）。
    """
    return "'" + str(value).replace("'", "''") + "'"


def _read_clipboard_ctypes(retries: int = 5):
    """用 ctypes 读剪贴板。返回 ``(是否读到剪贴板, 文本)``。

    ``(True, '')`` = 剪贴板确实没有文本（正常情况，不该再折腾）；
    ``(False, '')`` = 根本没拿到剪贴板访问权（句柄失效/被占用），该走兜底。

    ★ 2026-11-06：**必须显式声明 GetClipboardData 的 restype 为 c_void_p**。

    这是本函数崩溃（退出码 -1073741819 = 0xC0000005 访问冲突）的真正根因，
    而不是 10-23 当时以为的"剪贴板被占用/句柄失效"。机制：

      ctypes 调用 Win32 API 时，没声明 ``restype`` 就一律按 ``c_int`` 处理。
      在 64 位 Python 下 ``c_int`` 只有 32 位，而 ``HANDLE``/``HGLOBAL``
      是 64 位指针 —— **高位被静默截断**。

      实测（本机 64 位 Python 3.11）：
          完整句柄 0x24b64eccd10
          截断后   0x64eccd10        ← 只剩低 32 位
      把截断值传给 ``GlobalLock`` → 访问冲突 → 进程直接段错误，
      **不打印任何 traceback**（崩溃发生在 C 层，Python 没机会捕获）。

    所以会出现"双击后只弹一句请按任意键继续、什么输出都没有"的现象 ——
    和剪贴板占用无关，纯属指针位宽问题。同样的坑也适用于
    GlobalSize / GlobalUnlock 等所有吃句柄的 API。

    另外：``c_char_p`` / ``c_wchar_p`` 作 restype 时 ctypes 会尝试把返回值
    **转换为 Python 字符串**，遇到无效指针同样会崩。稳妥做法是用
    ``c_void_p`` 拿原始句柄，再用 ``ctypes.wstring_at`` 手动读内存。
    """
    try:
        import ctypes
        import time
        CF_UNICODETEXT = 13
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        # ── 关键：所有返回句柄的 API 都要显式声明成 c_void_p ──
        # 不声明 = c_int = 32 位 = 高位截断 = 段错误。
        user32.GetClipboardData.restype = ctypes.c_void_p
        user32.GetClipboardData.argtypes = [ctypes.c_uint]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_int
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalSize.restype = ctypes.c_size_t
        kernel32.GlobalSize.argtypes = [ctypes.c_void_p]

        # OpenClipboard 会被"正握着剪贴板的进程"拒绝（复制图片、某些输入法、
        # 远程桌面剪贴板同步时很常见），重试几次再放弃。
        opened = False
        for _ in range(max(1, retries)):
            if user32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.1)
        if not opened:
            return (False, '')
        try:
            # 先确认格式真的在，避免 GetClipboardData 返回奇怪句柄
            if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return (True, '')
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return (True, '')
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return (True, '')
            try:
                # 用 wstring_at 手动读，不用 c_wchar_p 作 restype：
                # 后者会让 ctypes 自己去解引用，指针一旦可疑就直接崩。
                text = ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
            return (True, text or '')
        finally:
            user32.CloseClipboard()
    except Exception:
        return (False, '')


def _read_clipboard_powershell() -> str:
    """ctypes 拿不到剪贴板时的兜底：PowerShell 的 Get-Clipboard。

    ``stdin=DEVNULL`` 是必须的：PowerShell 会吃掉继承来的 stdin，
    2026-10-23 实测把用户粘贴的那一行链接吞掉，表现为"脚本说没输入内容"。
    """
    try:
        import subprocess
        # 铁律：venv 进程 PATH 里没有 System32，外部命令一律走 DMR/paths.py。
        if UP not in sys.path:
            sys.path.insert(0, UP)
        from DMR.paths import powershell_exe
        out = subprocess.run(
            [powershell_exe(), '-NoProfile', '-Command',
             'Get-Clipboard -Raw -Format Text -ErrorAction SilentlyContinue'],
            capture_output=True, timeout=15, stdin=subprocess.DEVNULL)
        if out.returncode != 0:
            return ''
        return out.stdout.decode('utf-8', errors='replace').strip('\r\n')
    except Exception:
        return ''


def read_clipboard() -> str:
    """读剪贴板文本；读不到返回空串（不抛异常）。

    **2026-11-06 纠正归因**（此处以前写的是"剪贴板被占用/句柄失效"，那是错的）：

    真正的崩溃原因是 ``GetClipboardData`` 没声明 ``restype``，ctypes 默认按
    ``c_int``（32 位）处理返回值，64 位句柄的高 32 位被静默截断，再把残指针
    传给 ``GlobalLock`` → 访问冲突 ``0xC0000005`` → 进程段错误，
    **C 层崩溃，Python 不会有 traceback**。详见 `_read_clipboard_ctypes()`。

    所以 10-23 那次"加固"（重试 OpenClipboard、先查格式）并没有修掉根因，
    只是降低了触发概率 —— 于是 11-06 又崩了一次，症状完全一样。
    现在根因已修（显式 c_void_p），这几层防御作为额外保险保留。

    分层兜底策略：
      1) OpenClipboard 失败会重试（剪贴板被占用确实是常见情况，值得重试）
      2) 先确认 CF_UNICODETEXT 可用再取句柄
      3) 只有"没拿到剪贴板访问权"才退回 PowerShell；剪贴板确实是空的不兜底
         （免得每次空剪贴板都白等一秒，还顺带吃掉用户的输入）
    """
    ok, text = _read_clipboard_ctypes()
    if ok:
        return text
    return _read_clipboard_powershell()


UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

# 移动端 UA 是必须的：抖音分享短链在移动端才会跳到 reflow 页，
# 而 reflow 页的 HTML 里内嵌了 ``"webRid"`` 字段，桌面端拿不到同样内容。
UA_MOBILE = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
             'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 '
             'Mobile/15E148 Safari/604.1')

# 网页版直播间地址，路径本身就是 web_rid
RE_LIVE_RID = re.compile(r'live\.douyin\.com/(\d{6,})')
# 分享出来的短链
RE_SHORT_LINK = re.compile(r'https?://v\.douyin\.com/[A-Za-z0-9_\-/]+')
# 短链跳转后的分享页（完整 URL，后面还要再抓 webRid）
RE_REFLOW_URL = re.compile(r'https?://[^\s"\']*?/reflow/(\d{6,})')
# reflow 页内嵌 JSON 里的 webRid（注意是驼峰，不是 web_rid）
RE_WEBRID_JSON = re.compile(r'"webRid"\s*:\s*"(\d{6,})"')

# 房间号合法长度区间。抖音 web_rid 目前 12 位，但历史上变过，
# 留宽一点；下限 6 是为了挡住「8」「22」这类噪声。
RID_MIN_LEN = 6
RID_MAX_LEN = 15


def _resolve_short_link(url: str, timeout: int = 10) -> str:
    """展开 v.douyin.com 短链，返回最终地址；失败返回空串。

    先试 ``HEAD``（省流量），失败或没跳转再退回 ``GET``。
    抖音对部分 UA 的 HEAD 请求会直接返回 200 不跳转，所以必须有这条退路。
    """
    try:
        import requests
    except Exception:
        return ''
    try:
        r = requests.head(url, allow_redirects=True, timeout=timeout,
                          headers={'User-Agent': UA_MOBILE})
        if r.url and r.url != url:
            return r.url
    except Exception:
        pass
    try:
        r = requests.get(url, allow_redirects=True, timeout=timeout,
                         headers={'User-Agent': UA_MOBILE}, stream=True)
        return r.url or ''
    except Exception:
        return ''


def _fetch_web_rid_from_page(url: str, timeout: int = 15) -> str:
    """从直播间/分享页 HTML 里抠出真正的主播 ``web_rid``；失败返回空串。

    为什么不能直接用 URL 里的数字
    ----------------------------
    短链跳转后形如 ``webcast.amemv.com/douyin/webcast/reflow/7717316281631804175``。
    那个 19 位数字是**分享页 id**，喂给 DMR 接口会返回
    ``status_code=4001038 该内容暂时无法查看``。真正的 web_rid 藏在页面
    内嵌 JSON 的 ``"webRid"`` 字段里（实测 ``536221292683``）。

    页面数据是 ``\\"`` 转义过的，先还原再正则。
    """
    try:
        import requests
    except Exception:
        return ''
    try:
        r = requests.get(url, timeout=timeout,
                         headers={'User-Agent': UA_MOBILE},
                         allow_redirects=True)
        if r.status_code != 200:
            return ''
        html = r.text.replace('\\"', '"')
        m = RE_WEBRID_JSON.search(html)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ''


def expand_short_links(text: str) -> str:
    """把文本里的短链展开后追加回文本（兼容旧接口，新代码请用 extract_web_rids）。"""
    shorts = RE_SHORT_LINK.findall(text)
    if not shorts:
        return text
    for s in shorts:
        final = _resolve_short_link(s)
        if final:
            text += '\n' + final
    return text


def extract_web_rids(text: str, resolve: bool = True) -> list:
    """从任意文本里抽出抖音 web_rid（支持一次粘贴多个链接）。

    ``resolve=False`` 时不发任何网络请求（单测用）。

    分层策略 —— 顺序很重要，**能拿到 URL 就绝不走裸数字兜底**：

      1) ``live.douyin.com/<rid>``：路径即 web_rid，最可靠
      2) 直接粘的 reflow 链接：抓页面里的 ``"webRid"``
      3) ``v.douyin.com`` 短链：展开 → 按 1) 或 2) 处理
      4) 裸数字：**仅当上面全都没命中**，且必须整段 token 全是数字

    ★ 2026-12-09 修：第 4) 步原来是 ``(?<!\\d)(\\d{8,})(?!\\d)`` 扫全文，
    这在真实分享文本上会批量误报。实测一条
    ``... https://v.douyin.com/fRTxTA9pTtI/ 2@3.com :9pm`` 展开后，
    原实现吐出 5 个假房间号：

        7717316281631804175   reflow 分享页 id（不是房间号）
        227717319130612973833 ``%22``（URL 编码的引号）粘上了后面的数字
        2220261209225941      同上，from_request_id 前缀被污染
        67558840 / 1796828389836   ``ug_share_id`` 被从中间切成两半

    后果是往 configs/ 里写 5 个无效任务。改成只认「整段都是数字的 token」
    之后，分享文本里的 ``2@3.com``、``8-``、``:9pm`` 全都被挡住。
    """
    found = []

    def _add(rid: str) -> None:
        if rid and rid not in found and RID_MIN_LEN <= len(rid) <= RID_MAX_LEN:
            found.append(rid)

    # 1) 网页版直播间地址，路径即 web_rid
    for m in RE_LIVE_RID.finditer(text):
        _add(m.group(1))

    # 2) 直接粘的 reflow 链接（不带域名的 /reflow/N 也认）
    if resolve:
        for m in RE_REFLOW_URL.finditer(text):
            _add(_fetch_web_rid_from_page(m.group(0)))

    # 3) 短链：展开后再判定，展开结果可能是直播间地址也可能是 reflow
    if resolve:
        for m in RE_SHORT_LINK.finditer(text):
            final = _resolve_short_link(m.group(0))
            if not final:
                continue
            hit = RE_LIVE_RID.search(final)
            if hit:
                _add(hit.group(1))
                continue
            if '/reflow/' in final:
                _add(_fetch_web_rid_from_page(final))

    if found:
        return found

    # 4) 裸房间号兜底：只认「整段 token 全是数字」，
    #    绝不在长文本里扫数字串 —— 那是上面那个 5 假号 bug 的来源。
    for tok in re.split(r'[\s,;、|／/]+', text):
        tok = tok.strip('.,:;!?()[]{}<>"\'')
        if tok.isdigit() and RID_MIN_LEN <= len(tok) <= RID_MAX_LEN:
            _add(tok)
    return found


def parse_room_ids(text: str, resolve: bool = True) -> list:
    """旧名字，等价于 :func:`extract_web_rids`（保留以兼容既有调用与测试）。"""
    return extract_web_rids(text, resolve=resolve)


def sanitize(name: str) -> str:
    """把主播名整理成能当文件名/目录名的形式。"""
    for c in BAD_CHARS:
        name = name.replace(c, '')
    # 主播名常混着半角/全角括号（实测有 "APEX-QQ (皮蛋）" 这种），统一成全角，
    # 免得下游按半角括号切分字符串时出问题。
    name = name.replace('(', '（').replace(')', '）')
    name = re.sub(r'\s+', ' ', name).strip().strip('.')
    return name[:40]


def fetch_name(rid: str) -> str:
    """用 DMR 自己的抖音接口取主播昵称；失败返回空串。"""
    try:
        sys.path.insert(0, UP)
        from DMR.LiveAPI.douyin import douyin
        api = douyin(rid)
        _, uname, _, _ = api.get_info()
        return sanitize(uname or '')
    except Exception as e:
        print('      (取主播名失败: %s)' % str(e)[:60])
        return ''


def build_task_yaml(name: str, rid: str, ts: str = None) -> str:
    """按模板生成任务配置文本。

    单独抽出来是为了让 WebUI 和命令行**用同一份生成逻辑** ——
    否则一处改了引号、另一处没改，同名主播在两个入口下就会生成不同配置。
    ``name`` 同时进文件名和 output_dir，所以两个地方都做转义。
    """
    import time as _time
    ts = ts or _time.strftime('%Y-%m-%d %H:%M')
    safe_name = sanitize(name)
    out_dir = './直播回放/原视频/%s' % safe_name
    return TEMPLATE.format(
        ts=ts, name=safe_name, rid=rid,
        url='https://live.douyin.com/%s' % rid,
        output_dir=yaml_squote(out_dir),
    )


def existing_room_ids() -> dict:
    """扫描 configs 下已有的任务，返回 {room_id: 文件名}。"""
    out = {}
    for f in glob.glob(os.path.join(CONFIGS, 'DMR-*.yml')):
        try:
            with open(f, 'r', encoding='utf-8') as fh:
                txt = fh.read()
            for m in re.finditer(r'live\.douyin\.com/(\d{6,})', txt):
                out.setdefault(m.group(1), os.path.basename(f))
        except Exception:
            pass
    return out


def add_one(rid: str, dry_run: bool, existing: dict) -> bool:
    base = os.path.basename(existing.get(rid, ''))
    if rid in existing:
        print('  - 跳过 %s：已存在（%s）' % (rid, base))
        return False

    print('  + 房间 %s' % rid)
    name = fetch_name(rid)
    if not name:
        print('      抖音接口没返回主播名，请手动输入（直接回车用房间号代替）：')
        try:
            name = sanitize(input('      主播名 > ').strip())
        except EOFError:
            name = ''
        if not name:
            name = rid
    # 兜底再 sanitize 一次：input() 那条路已经 sanitize 过，fetch_name 也做过，
    # 但 rid 分支没做。统一在这里收口，保证 name 一定能当文件名。
    name = sanitize(name) or rid
    print('      主播名: %s' % name)

    target = os.path.join(CONFIGS, 'DMR-%s.yml' % name)
    if os.path.exists(target):
        print('      ! 文件已存在，改名追加房间号: DMR-%s-%s.yml' % (name, rid[-4:]))
        target = os.path.join(CONFIGS, 'DMR-%s-%s.yml' % (name, rid[-4:]))

    # 统一走 build_task_yaml：output_dir 会被安全转义，
    # 主播名里的 `` #`` / 冒号不会破坏 YAML（2026-12-11 修）。
    content = build_task_yaml(name, rid)
    if dry_run:
        print('      [dry-run] 将写入: %s' % os.path.basename(target))
        return True
    with open(target, 'w', encoding='utf-8') as f:
        f.write(content)
    print('      -> 已写入 %s' % os.path.basename(target))
    return True


def main():
    ap = argparse.ArgumentParser(description='粘贴抖音直播间链接即可添加录制任务')
    ap.add_argument('links', nargs='*', help='直播间链接或房间号（不给则读剪贴板）')
    ap.add_argument('--dry-run', action='store_true', help='只预览不写文件')
    args = ap.parse_args()

    raw = ' '.join(args.links)
    if not raw:
        raw = read_clipboard()
        if raw:
            print('从剪贴板读到内容，正在解析…')
    if not raw:
        print('剪贴板里没有文本。请粘贴直播间链接后回车（支持一次粘多个）：')
        try:
            raw = input('> ')
        except EOFError:
            raw = ''

    rids = parse_room_ids(raw)
    if not rids:
        print()
        # 用户什么都没给（空剪贴板 + 空输入）不算错误，别让 bat 弹错误横幅
        benign = not raw.strip()
        print('没认出直播间地址。支持的格式：')
        print('  https://live.douyin.com/123456789012')
        print('  123456789012')
        print('  或者一段包含上面任一种的文字（抖音分享文本也行）')
        if benign:
            print()
            print('（剪贴板是空的，也没有输入内容 —— 先去抖音复制直播间链接再来。）')
        _wait_to_close()
        return 0 if benign else 1

    print()
    print('识别到 %d 个直播间：' % len(rids))
    existing = existing_room_ids()
    added = 0
    for rid in rids:
        if add_one(rid, args.dry_run, existing):
            added += 1

    print()
    if added:
        print('完成：新增 %d 个任务。DMR 会在下一个配置检查周期自动加载，无需重启。' % added)
        print('（想立刻生效可以去 DMR-看实时日志 确认，或重启一次。）')
    else:
        print('没有新增任务。')
    _wait_to_close()
    return 0


def _wait_to_close() -> None:
    """等用户看一眼结果再关窗口（双击运行时才有意义）。

    放在脚本里而不是 bat 的 pause：这样万一脚本自己崩了，bat 能看到非 0
    退出码并给出明确提示，而不是像以前那样只弹一句"请按任意键继续"。
    """
    print()
    print('按回车键关闭本窗口…')
    try:
        input()
    except EOFError:
        pass


if __name__ == '__main__':
    sys.exit(main())
