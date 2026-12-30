/* 公共运维操作控制器：供首页「快捷控制台」与「控制台」运维工具箱共用。 */
(function () {
    function byId(id) { return id ? document.getElementById(id) : null; }

    function bind(opts) {
        opts = opts || {};
        var bar = byId(opts.barId);
        var dirBar = byId(opts.dirBarId);
        var dirHint = byId(opts.dirHintId);
        var wrap = byId(opts.outputWrapId);
        var titleEl = byId(opts.outputTitleId);
        var outEl = byId(opts.outputId);
        var closeBtn = byId(opts.closeId);
        var btnRestart = byId(opts.restartBtnId);
        var btnStop = byId(opts.stopBtnId);
        var pollTimer = null;

        function setHint(text, cls) {
            if (typeof opts.onHint === 'function') {
                opts.onHint(text, cls);
                return;
            }
            var el = byId(opts.hintId);
            if (!el) return;
            el.style.display = 'block';
            el.className = 'hint rt-hint ' + (cls || '');
            el.textContent = text;
        }

        function pollJob(jobId, label) {
            if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
            fetch('/api/ops/job/' + encodeURIComponent(jobId), { cache: 'no-store' })
                .then(function (r) { return r.json(); })
                .then(function (j) {
                    if (!j || !j.ok) {
                        if (titleEl) titleEl.textContent = label + ' · 获取状态失败';
                        return;
                    }
                    if (outEl) {
                        outEl.textContent = j.output || '（等待输出…）';
                        outEl.scrollTop = outEl.scrollHeight;
                    }
                    if (j.status === 'running') {
                        if (titleEl) titleEl.textContent = label + ' · 运行中…';
                        pollTimer = setTimeout(function () { pollJob(jobId, label); }, 800);
                    } else {
                        var tag = j.status === 'done' ? '完成' : '失败 (exit ' + j.exit_code + ')';
                        if (titleEl) {
                            titleEl.textContent = label + ' · ' + tag + (j.truncated ? '（输出已截断）' : '');
                        }
                        if (typeof opts.onDone === 'function') opts.onDone(j);
                    }
                })
                .catch(function (e) {
                    if (titleEl) titleEl.textContent = label + ' · 轮询出错: ' + e;
                });
        }

        function runTool(tool, label) {
            if (tool === 'push_apply' && !window.confirm('确认把当前本地 main 提交推送到 GitHub 公开与私有仓库？（会自动执行敏感扫描）')) {
                return;
            }
            if (wrap) wrap.style.display = 'block';
            if (titleEl) titleEl.textContent = label + ' · 启动中…';
            if (outEl) outEl.textContent = '';
            fetch('/api/ops/run', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ tool: tool })
            })
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    if (!d.ok) {
                        if (titleEl) titleEl.textContent = label + ' · 未启动';
                        if (outEl) outEl.textContent = d.message || '执行失败';
                        return;
                    }
                    pollJob(d.job_id, d.label || label);
                })
                .catch(function (e) {
                    if (titleEl) titleEl.textContent = label + ' · 请求失败';
                    if (outEl) outEl.textContent = String(e);
                });
        }

        function doRestart() {
            if (typeof opts.isRestarting === 'function' && opts.isRestarting()) {
                setHint('重启流程已在进行中，请稍候…', 'warn');
                return;
            }
            var ok = window.confirm(
                '确定要优雅重启 DMR 吗？\n\n' +
                '· 正在录制的分段会收尾切段（通常只丢几秒）\n' +
                '· 正在渲染的会被中断，重启后自动补派\n' +
                '· 约 10~60 秒后页面自动恢复'
            );
            if (!ok) return;
            fetch('/api/runtime/restart', { method: 'POST' })
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    if (d.ok) {
                        if (typeof opts.onRestartStarted === 'function') opts.onRestartStarted();
                        setHint(d.message || '已触发重启…', 'warn');
                    } else {
                        setHint(d.message || '触发失败', 'err');
                    }
                })
                .catch(function (e) { setHint('请求失败：' + e, 'err'); });
        }

        function doStop() {
            var ok = window.confirm(
                '确定要停止 DMR 吗？\n\n' +
                '· 停止后后台录制和本 WebUI 都会关闭\n' +
                '· 正在录制的分段会尽量优雅收尾改名\n' +
                '· 下次双击桌面「DanmakuRepo」图标会自动重新拉起'
            );
            if (!ok) return;
            fetch('/api/runtime/stop', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ confirm: 'yes' })
            })
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    setHint(d.message || (d.ok ? '已发送停止请求' : '停止失败'), d.ok ? 'warn' : 'err');
                })
                .catch(function (e) { setHint('请求失败：' + e, 'err'); });
        }

        if (bar) {
            bar.addEventListener('click', function (ev) {
                var opsEl = ev.target.closest('[data-ops]');
                if (opsEl) {
                    var confirmMsg = opsEl.getAttribute('data-confirm');
                    if (confirmMsg && !window.confirm(confirmMsg)) {
                        return;
                    }
                    runTool(opsEl.getAttribute('data-ops'), (opsEl.getAttribute('data-label') || opsEl.textContent || '').trim());
                    return;
                }
                var actEl = ev.target.closest('[data-runtime-action]');
                if (actEl) {
                    var act = actEl.getAttribute('data-runtime-action');
                    if (act === 'restart') doRestart();
                    else if (act === 'stop') doStop();
                }
            });
        }
        if (dirBar) {
            dirBar.addEventListener('click', function (ev) {
                var btn = ev.target.closest('[data-open-dir]');
                if (!btn) return;
                var key = btn.getAttribute('data-open-dir');
                if (dirHint) {
                    dirHint.style.display = 'inline';
                    dirHint.textContent = '正在打开…';
                }
                fetch('/api/ops/open_dir', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ key: key })
                })
                    .then(function (r) { return r.json(); })
                    .then(function (d) {
                        if (dirHint) {
                            dirHint.style.display = 'inline';
                            dirHint.textContent = (d.ok ? (d.opened ? '✅ ' : 'ℹ️ ') : '❌ ') + (d.message || '');
                            dirHint.style.color = d.ok ? (d.opened ? '#34d399' : '#93c5fd') : '#f87171';
                        }
                    })
                    .catch(function (e) {
                        if (dirHint) {
                            dirHint.style.display = 'inline';
                            dirHint.textContent = '❌ 请求失败：' + e;
                            dirHint.style.color = '#f87171';
                        }
                    });
            });
        }
        if (btnRestart) btnRestart.addEventListener('click', doRestart);
        if (btnStop) btnStop.addEventListener('click', doStop);
        if (closeBtn) {
            closeBtn.addEventListener('click', function () {
                if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
                if (wrap) wrap.style.display = 'none';
            });
        }
    }

    window.DmrOps = { bind: bind };
})();
