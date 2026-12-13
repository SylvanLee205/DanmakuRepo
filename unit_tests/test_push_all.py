# -*- coding: utf-8 -*-
"""推送脚本的「假 nochange」回归测试（2026-12-13）。

背景
----
那天一次 GitHub TLS 断线，把公开树推成了**半截**：本地 `public` 分支已经
提交了 ``2b241f3``，远端 `origin/main` 还停在 ``e61b893``。

之后再跑 ``push_all.py --apply``，因为 worktree 是干净的，老代码直接走
``nochange`` 分支返回，一声不响地跳过推送，输出还写着「无变化」。

于是三方看起来全都正常：本地 `git log` 有提交、`git status` 干净、脚本说
无变化 —— **只有代码没上去**。得 ``git ls-remote origin main`` 才能看出来。

修法
----
``settle_nochange()``：本地干净时再核一次远端 sha，不一致就补推。
这里锁住三种情况，防止有人把它「优化」回原来的直连 return。
"""
from __future__ import annotations

import importlib.util
import os
import unittest

_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    'tools', 'push_all.py')


def load_module():
    spec = importlib.util.spec_from_file_location('dmr_push_all_under_test', _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSettleNoChange(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.m = load_module()

    def _run(self, local_sha, remote_sha):
        """跑一次 settle_nochange，返回 (结果, 是否调用了 push)。"""
        pushed = []

        def fake_git(cwd, *args, **kwargs):
            if 'rev-parse' in args:
                return local_sha
            return ''

        def fake_ls_remote(cwd, remote, branch):
            return remote_sha

        def fake_push(cwd, remote, refspec):
            pushed.append(refspec)
            return True, 'ok'

        m = self.m
        old = (m.git, m.ls_remote_sha, m.git_push)
        m.git, m.ls_remote_sha, m.git_push = fake_git, fake_ls_remote, fake_push
        try:
            result = m.settle_nochange('/fake/wt', 'origin', 'public', 'main')
        finally:
            m.git, m.ls_remote_sha, m.git_push = old
        return result, pushed

    def test_same_sha_is_nochange(self):
        """本地与远端一致 → 真的没变化，不该推。"""
        result, pushed = self._run('a' * 40, 'a' * 40)
        self.assertEqual(result, 'nochange')
        self.assertEqual(pushed, [])

    def test_local_ahead_pushes(self):
        """本地有提交、远端落后 → 必须补推（就是 2026-12-13 那次的状态）。"""
        result, pushed = self._run('b' * 40, 'a' * 40)
        self.assertEqual(result, 'pushed')
        self.assertEqual(pushed, ['public:main'])

    def test_unknown_remote_does_not_pretend_change(self):
        """查不到远端（离线）时不能当成「需要推」，也不能崩。"""
        result, pushed = self._run('b' * 40, '')
        self.assertEqual(result, 'nochange')
        self.assertEqual(pushed, [])

    def test_both_nochange_branches_call_settle(self):
        """回归护栏：两个仓库的 apply 分支都必须走 settle_nochange。

        写死在源码里检查，是因为这两个入口全靠「本地 status 为空」判断，
        一旦有人图省事改回 ``print('  无变化'); return 'nochange'``，
        断线后的补推能力就悄悄消失了 —— 而且不会有任何测试失败。
        """
        with open(_PATH, encoding='utf-8') as f:
            src = f.read()
        self.assertEqual(src.count('settle_nochange('), 3,
                         '公开/私有两条 nochange 分支都应调用 settle_nochange（+1 定义）')


if __name__ == '__main__':
    unittest.main()
