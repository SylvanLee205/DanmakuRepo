import logging
import os
import threading
import queue
import time
import json
from concurrent.futures import ThreadPoolExecutor
from os.path import join, exists, basename
from datetime import datetime
from typing import Tuple

from DMR.utils import VideoInfo, PipeMessage, DateTimeEncoder, DateTimeDecoder, uuid


def _import_engine(module: str, cls: str):
    """惰性导入上传引擎类（避免在模块导入期就加载全部引擎依赖）。"""
    import importlib

    return getattr(importlib.import_module(module, __package__), cls)


#: 引擎名 -> 惰性加载器。集中在此处，新增引擎只需加一行。
#: ⚠️ 2026-11-16 第二轮复审：`youtubev3` 已从仓库删除（模块文件不存在），
#:    但注册表里一直挂着它，配置里一旦写了 engine: youtubev3 会在上传时才
#:    ModuleNotFoundError。默认配置里的 youtube 段也一并删掉，避免"模板自带的
#:    坑"（用默认配置新建任务就会被带进去）。要恢复 YouTube 上传请先补回
#:    DMR/Uploader/youtubev3.py，再加一行注册。
_UPLOADER_ENGINES = {
    'biliuprs': lambda: _import_engine('.biliuprs', 'biliuprs'),
    'subprocess': lambda: _import_engine('.subprocess_uploader', 'SubprocessUploader'),
    'biliwebapi': lambda: _import_engine('.biliwebapi', 'BiliWebApi'),
}

#: 支持"按远端稿件标识追加/续传"的引擎。
#: - ``biliwebapi``：``resume_bvid`` → 载入既有稿件，新分段作为新分P追加
#: - ``biliuprs``  ：``resume_bvid`` → 使用 ``biliup append --vid <bvid>`` 追加
#: 其余引擎（youtubev3 / subprocess）没有"追加到既有稿件"的概念。
_RESUME_CAPABLE_ENGINES = frozenset({'biliwebapi', 'biliuprs'})


class Uploader():
    def __init__(self,
                 pipe:Tuple[queue.Queue, queue.Queue],
                 nuploaders:int=1,
                 state_repo=None,
                 uploader_factory=None,
                 **kwargs,
                 ) -> None:
        
        self.nuploaders = int(nuploaders)
        self.send_queue, self.recv_queue = pipe
        self.logger = logging.getLogger(__name__)
        self.kwargs = kwargs

        # 状态持久化（P1）：记录每个 upload_group 对应的远端稿件（bvid），
        # 使进程重启后新分段仍追加到同一稿件，而不是新建稿件。
        self.state_repo = state_repo
        # 可注入的构造工厂，便于单测替换掉"需要登录/联网"的上传引擎
        self._uploader_factory = uploader_factory

        self.stoped = True
        self._piperecvprocess = None
        self._uploader_pool = {}
        self.upload_tasks = {}
        self.failed_tasks = {}
        self.failed_tasks_file = '.temp/failed_uploads.json'
        self.load_failed_tasks()
        
        self.upload_executors = ThreadPoolExecutor(max_workers=self.nuploaders)
        self._lock = threading.Lock()

    def load_failed_tasks(self):
        if exists(self.failed_tasks_file):
            try:
                with open(self.failed_tasks_file, 'r', encoding='utf-8') as f:
                    data = json.load(f, cls=DateTimeDecoder)
                    # Restore datetime objects and VideoInfo objects
                    for uuid, task in data.items():
                        if 'files' in task:
                            restored_files = []
                            # Wrap in VideoInfo
                            for f in task['files']:
                                restored_files.append(VideoInfo(**f))
                            task['files'] = restored_files
                            # Also update files in config
                            # if 'config' in task and 'files' in task['config']:
                            #     task['config']['files'] = restored_files
                        # 清理源文件已全部不存在的僵尸失败记录
                        if restored_files and not any(
                            os.path.exists(str(getattr(rf, 'path', '') or ''))
                            for rf in restored_files
                        ):
                            self.logger.info(f'启动时移除失效失败上传记录 {uuid}（本地文件均已不存在）。')
                            continue
                        self.failed_tasks[uuid] = task
                _n_failed = len(self.failed_tasks)
                if _n_failed:
                    self.logger.info(f'Loaded {_n_failed} failed upload tasks.')
                else:
                    self.logger.debug('Loaded 0 failed upload tasks.')
                # ⚠️ 曾经想在这里按状态库 UPLOADED 清掉"其实已传成功"的旧失败记录，
                #    实测行不通：状态库只保留未完结的场次，一场直播全部产物进终态后，
                #    下次启动对账的 D4 会把整场删掉（"清理场次 N 个"），证据随之消失。
                #    真正的清理时机是**上传成功那一刻**，见 _forget_failed_for_files。
            except Exception as e:
                # ⚠️ 2026-11-02：把坏文件挪走，否则每次启动都报同一句错，
                #    而这份"待重试上传"清单其实已经废了 —— 那些文件既不会被
                #    重传、也不会被清理，只会一直占着磁盘。
                self.logger.error(f'Failed to load failed tasks: {e}')
                try:
                    bad = f'{self.failed_tasks_file}.corrupt-{datetime.now():%Y%m%d-%H%M%S}'
                    os.replace(self.failed_tasks_file, bad)
                    self.logger.error(f'损坏的待重试上传清单已另存为 {bad}（需人工检查）')
                except OSError:
                    pass

    def save_failed_tasks(self):
        """原子写入（同 Render 那份清单，理由一样）。

        清单丢了 = 这些文件永远不会重试上传，也不会被清理 → 无限堆积。
        """
        try:
            os.makedirs(os.path.dirname(self.failed_tasks_file) or '.', exist_ok=True)
            tmp = self.failed_tasks_file + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.failed_tasks, f, cls=DateTimeEncoder,
                          ensure_ascii=False, indent=4)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.failed_tasks_file)
        except Exception as e:
            self.logger.error(f'Failed to save failed tasks: {e}')

    # ---------------------------------------------------------------- 失败清单自净

    @staticmethod
    def _norm_path(path) -> str:
        """把产物路径归一成可比较的形式（分隔符/相对前缀/大小写）。"""
        if not path:
            return ''
        p = str(path).replace('/', os.sep).strip()
        if p.startswith('.' + os.sep):
            p = p[2:]
        try:
            return os.path.normcase(os.path.normpath(p))
        except Exception:                                        # noqa: BLE001
            return p

    def _forget_failed_for_files(self, files) -> None:
        """同一个文件后来传成功了 → 作废它以前留下的失败记录。

        2026-11-19 实测：目录名 emoji 造成的 14 条失败上传，在「目录名清洗」
        修好之后由状态库对账补传**全部成功**，但旧记录没人删 —— 每次启动都打印
        「Loaded 14 failed upload tasks」，WebUI 里也一直挂着待重试；点一下就会
        把已经在云端的文件（合计 2GB+）重传一遍。和当初「Loaded 5 failed render
        tasks」是同一种假队列。

        ⚠️ 不能在启动时拿状态库当证据：库只保留未完结的场次，一场直播的产物
        全部进终态后，下次启动对账会把整场删掉（D4「清理场次 N 个」），
        证据随之消失 —— 本函数第一版就是因此一条都清不掉。上传成功这一刻
        按文件路径对账，才是不依赖历史的可靠时机。

        判定保守：一个任务带多个文件时，**全部**命中才算收敛。
        """
        if not self.failed_tasks:
            return
        done = {self._norm_path(getattr(f, 'path', None)) for f in files}
        done.discard('')
        if not done:
            return
        settled = []
        for uid, task in self.failed_tasks.items():
            paths = {self._norm_path(getattr(f, 'path', None))
                     for f in (task.get('files') or [])}
            paths.discard('')
            if paths and paths <= done:
                settled.append(uid)
        if not settled:
            return
        for uid in settled:
            self.failed_tasks.pop(uid, None)
        self.logger.info(
            f'作废 {len(settled)} 条同一文件的旧失败上传记录'
            f'（已传成功，剩余待重试 {len(self.failed_tasks)} 条）。')
        self.save_failed_tasks()

    def retry_task(self, uuid):
        with self._lock:
            if uuid not in self.failed_tasks:
                return False
            task = self.failed_tasks[uuid]
            paths = {self._norm_path(getattr(f, 'path', None))
                     for f in (task.get('files') or [])}
            paths.discard('')
            if paths:
                for active in self.upload_tasks.values():
                    active_paths = {self._norm_path(getattr(f, 'path', None))
                                    for f in (active.get('files') or [])}
                    active_paths.discard('')
                    if active_paths and paths <= active_paths:
                        self.logger.info(
                            f'跳过重复重试上传 {uuid}：相同文件已在上传队列中。')
                        return False

            task = self.failed_tasks.pop(uuid)
            self.save_failed_tasks()
            task['status'] = 'waiting'
            self.upload_tasks[task['uuid']] = task
            if task.get('stream_queue'):
                threading.Thread(target=self._upload_subprocess, args=(task,), daemon=True).start()
            else:
                self.upload_executors.submit(self._upload_subprocess, task)
            return True

    def delete_failed_task(self, uuid):
        with self._lock:
            if uuid in self.failed_tasks:
                self.failed_tasks.pop(uuid)
                self.save_failed_tasks()
                return True
            return False

    def _pipeSend(self, event, msg, target='engine', request_id=None, dtype=None, data=None, **kwargs):
        if self.send_queue:
            msg = PipeMessage(
                source='uploader',
                target=target,
                event=event,
                request_id=request_id,
                msg=msg,
                dtype=dtype,
                data=data,
                **kwargs,
            )
            self.send_queue.put(msg)

    def _pipeRecvMonitor(self):
        while self.stoped == False and self.recv_queue is not None:
            message:PipeMessage = self.recv_queue.get()
            try:
                if message.target == 'uploader':
                    if message.event == 'newtask':
                        self.add_task(message)
            except Exception as e:
                self.logger.error(f'Message:{message} raise an error.')
                self.logger.exception(e)

    def start(self):
        self.stoped = False
        self._piperecvprocess = threading.Thread(target=self._pipeRecvMonitor, daemon=True)
        self._piperecvprocess.start()

    def _free_uploader_pool(self):
        with self._lock:
            for upload_group in list(self._uploader_pool.keys()):
                expire = self._uploader_pool[upload_group]['expire']
                if expire > 0 and time.time() - self._uploader_pool[upload_group]['ctime'] > expire:
                    self._uploader_pool[upload_group]['class'].stop()
                    self._uploader_pool.pop(upload_group)
                    self.logger.debug(f'Uploader {upload_group} expired and removed.')

    def add_task(self, msg:PipeMessage):
        with self._lock:
            config = msg.data
            # ⚠️ 2026-12-07 修（审查 P2）：原来是 ``config.get('files')[0]``，
            #    files 为空列表/None 时抛 IndexError/TypeError，被 _pipeRecvMonitor
            #    的 except 吞掉 → 任务既不进 upload_tasks、也不进 failed_tasks，
            #    那些产物**永远不会重传、也永远不会被清理**（静默堆积）。
            #    现在显式判定并留 error 日志，便于定位是谁发的空任务。
            files_cfg = (config or {}).get('files') or []
            if not files_cfg:
                self.logger.error(
                    f'上传任务缺少文件列表，已丢弃（source={msg.source!r}, '
                    f'request_id={msg.request_id!r}, upload_group={(config or {}).get("upload_group")!r}）')
                return
            file = files_cfg[0]
            stream_queue = None
            if hasattr(file, 'stream_queue') and file.stream_queue is not None:
                stream_queue = file.stream_queue
            task = {
                'uuid': uuid(),
                'source': msg.source,
                'request_id': msg.request_id,
                'upload_group': config.get('upload_group'),
                'engine': config.get('engine', 'biliuprs'),
                'args': config.get('args', {}),
                'files': files_cfg,
                'stream_queue': stream_queue,
                # 'config': config,
                'status': 'waiting',
            }
            self.upload_tasks[task['uuid']] = task
            if stream_queue:
                threading.Thread(target=self._upload_subprocess, args=(task,), daemon=True).start()
            else:
                self.upload_executors.submit(self._upload_subprocess, task)

    def _get_or_create_uploader(self, task: dict):
        """取出或新建某上传组的上传器实例。

        **状态持久化的关键接点**：实例是按需创建并可在空闲后释放的，因此"同一
        upload_group 属于同一稿件"这件事不能只靠实例的内存状态维系。新建实例时若
        状态库中已记录该组的 ``remote_id``（bvid），就注入给引擎，使其把新的分段
        追加到既有稿件。
        """
        upload_group: str = task['upload_group']
        upload_args = task['args']

        with self._lock:
            if upload_group in self._uploader_pool:
                entry = self._uploader_pool[upload_group]
                entry['ctime'] = time.time()
                return entry['class']

            extra = {}
            remote_id = self._lookup_group_remote_id(upload_group)
            if remote_id and self._supports_resume(task.get('engine')):
                # 复用既有稿件；引擎内部若发现稿件已不存在会自行回退为新建
                extra['resume_bvid'] = remote_id
                self.logger.info(
                    f'上传组 {upload_group} 复用既有稿件 {remote_id}。'
                )

            target_uploader = self._create_uploader(task.get('engine'),
                                                    {**upload_args, **extra})
            self._uploader_pool[upload_group] = {
                'class': target_uploader,
                'ctime': time.time(),
                'expire': task.get('expire', 7*24*3600)
            }
            return target_uploader

    def _create_uploader(self, engine: str, args: dict):
        """构造上传引擎实例。``uploader_factory`` 可注入以替换默认实现。"""
        if self._uploader_factory is not None:
            return self._uploader_factory(engine, args)
        try:
            loader = _UPLOADER_ENGINES[engine]
        except KeyError:
            raise ValueError(f'Unknown engine: {engine}')
        return loader()(**args)

    @staticmethod
    def _supports_resume(engine: str) -> bool:
        """该引擎是否支持"按远端稿件标识续传/追加"。

        目前只有 B 站 Web API 实现了 ``resume_bvid``（把新分P追加到既有稿件）。
        """
        return engine in _RESUME_CAPABLE_ENGINES

    def _lookup_group_remote_id(self, upload_group: str) -> str | None:
        """从状态库读取该上传组的远端稿件标识；无状态库或未记录时返回 None。"""
        if self.state_repo is None:
            return None
        try:
            group = self.state_repo.get_upload_group(upload_group)
        except Exception as e:
            self.logger.debug(f'读取上传组 {upload_group} 失败: {e}')
            return None
        return getattr(group, 'remote_id', None) if group else None

    def _persist_upload_group(self, task: dict, target_uploader) -> None:
        """把上传结果中的稿件归属写回状态库。

        仅当引擎自报的 bvid 与库中记录不一致时才写，避免每个分段都产生一次写操作。
        """
        if self.state_repo is None:
            return
        getter = getattr(target_uploader, 'get_remote_bvid', None)
        if not callable(getter):
            return
        try:
            remote_id = getter()
        except Exception as e:
            self.logger.debug(f'获取上传器稿件标识失败: {e}')
            return
        if not remote_id:
            return

        upload_group = task['upload_group']
        if self._lookup_group_remote_id(upload_group) == remote_id:
            return
        try:
            self.state_repo.get_or_create_upload_group(
                upload_group,
                taskname=task.get('taskname') or '',
                target=task.get('engine') or '',
                account=task.get('args', {}).get('account'),
                engine=task.get('engine'),
            )
            self.state_repo.set_upload_group_remote(upload_group, remote_id)
            self.logger.info(f'已记录上传组 {upload_group} 的稿件：{remote_id}。')
        except Exception as e:
            # 记录失败不应影响上传结果本身
            self.logger.warning(f'记录上传组 {upload_group} 的稿件标识失败: {e}')

    def _gather(self, task, status, desc=''):
        with self._lock:
            self.upload_tasks.pop(task['uuid'], None)
            if status == 'error':
                # Save to failed tasks
                # ignore stream uploads
                if task.get('stream_queue'):
                    task['stream_queue'] = None
                    # task['config']['stream_queue'] = None
                else:
                    # 按归一化文件路径集合去重，避免同一文件重复重试堆积多条 failed 记录
                    cur_paths = {self._norm_path(getattr(f, 'path', None))
                                 for f in (task.get('files') or [])}
                    cur_paths.discard('')
                    if cur_paths:
                        dup_ids = [
                            uid for uid, old in self.failed_tasks.items()
                            if {self._norm_path(getattr(f, 'path', None))
                                for f in (old.get('files') or []) if getattr(f, 'path', None)} == cur_paths
                        ]
                        for uid in dup_ids:
                            self.failed_tasks.pop(uid, None)
                    self.failed_tasks[task['uuid']] = task
                    self.save_failed_tasks()

                self._pipeSend(
                    event='error',
                    msg=f"上传视频 {[f.path for f in task['files']]} 时出现错误:{desc}",
                    target=task['source'],
                    request_id=task['request_id'],
                    dtype=str(type(desc)),
                    data=desc,
                )
            else:
                self._pipeSend(
                    event='end',
                    # ⚠️ 这条 msg 会被 DMR/Task/liveevents.py 的 onUploadEnd **原样打印**。
                    # 所以这里必须简短 —— 曾经写成
                    #   f"视频 {[f.path for f in task['files']]} 上传完成: {desc}"
                    # 而 desc 里又是 "File <完整路径> upload success."，
                    # 结果控制台出现一条消息里路径打两遍、还带 upload success 的乱象。
                    msg=f"{', '.join(basename(f.path) for f in task['files'])} 上传完成",
                    target=task['source'],
                    request_id=task['request_id'],
                    dtype='dict',
                    data={
                        # 'config': task['config'],
                    },
                )
                # 传成功了就把同一文件的旧失败记录作废，别让 WebUI 里那批
                # "待重试"永远挂着（点了会把已上传的文件再传一遍）。
                self._forget_failed_for_files(task.get('files') or [])

    def _upload_subprocess(self, task):
        task['status'] = 'uploading'
        try:
            upload_args = task['args']
            upload_group:str = task['upload_group']

            target_uploader = self._get_or_create_uploader(task)
            files = task['files']
            stream_queue = task.get('stream_queue', None)
            retry = upload_args.get('retry', 0)
            if stream_queue:
                retry = 0       # 流式上传无法重试
            status = info = None
            
            while retry >= 0:
                try:
                    if stream_queue:
                        self.logger.info(f"正在同步上传 {files[0].title} 至 {upload_args.get('account')}")
                    else:
                        # PROGRESS 级别：--quiet 模式下也能看到"正在上传"
                        self.logger.log(25,  # PROGRESS
                            f"正在上传: {', '.join(basename(f.path) for f in files)}")
                    # logging.debug(task)
                    res = target_uploader.upload(files=files, stream_queue=stream_queue, **upload_args)
                    
                    if len(res) == 3:
                        status, info, _ = res
                    else:
                        status, info = res

                except KeyboardInterrupt:
                    target_uploader.stop()
                    self.stop()
                    return
                except Exception as e:
                    status, info = False, e
                    self.logger.exception(e)
                
                retry -= 1
                if status or self.stoped:
                    break
                elif retry < 0:
                    self.logger.warning(
                        f'上传 {", ".join(basename(f.path) for f in files)} 失败，跳过上传.')
                    break
                else:
                    self.logger.warning(
                        f'上传 {", ".join(basename(f.path) for f in files)} 出错，即将重传.')
                    self.logger.debug(info)
                    time.sleep(60)
            
            if status:
                # 上传成功后才回写稿件归属：此时 bvid 已确定，供重启后复用
                self._persist_upload_group(task, target_uploader)
                self._gather(task, 'info', desc=info)
            else:
                self._gather(task, 'error', desc=info)

            self._free_uploader_pool()
        
        except Exception as e:
            self.logger.exception(e)
            self._gather(task, 'error', desc=e)

    def stop(self):
        self.stoped = True
        self.upload_executors.shutdown(wait=False)
        # 2026-11-16 修（审查报告 L-8）：
        #   ① 原来无锁遍历 self._uploader_pool，而 _free_uploader_pool 是在锁里
        #      pop 的 → 并发时 RuntimeError: dictionary changed size during
        #      iteration（Render 那边早就修过同类问题，Uploader 漏了）。
        #   ② 原来把**所有** upload_tasks 都抄进 failed_tasks，包括正在上传的。
        #      shutdown(wait=False) 并不保证它们已停下，工作线程可能随后成功；
        #      清单里却留下这条"失败记录"，人工一重试就变成重复投稿。
        #      现在只收"还没开始"的任务；在跑的交给状态库（UPLOADING → 重启
        #      对账降级为 RECORDED → 自动恢复），不做主观判断。
        with self._lock:
            pool = list(self._uploader_pool.values())
        for entry in pool:
            try:
                entry['class'].stop()
            except Exception as e:
                self.logger.exception(e)
        
        with self._lock:
            for task_uuid, task in list(self.upload_tasks.items()):
                if task.get('status') != 'waiting':
                    continue
                if task_uuid not in self.failed_tasks:
                    self.failed_tasks[task_uuid] = task
            self.save_failed_tasks()

        self.logger.info('Uploader stopped.')
