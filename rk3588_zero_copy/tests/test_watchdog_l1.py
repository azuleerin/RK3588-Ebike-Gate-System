#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_watchdog_l1.py —— 看门狗 L1(日志心跳)的健壮性单测

★ 这个文件回答任务书里的那个问题:
    "确认 gate_watchdog.sh 不会在 copytruncate 瞬间把合法轮转误判为整机卡死"

三条用例, 每条都跑【真命令】而不是模拟:

  ① copytruncate 轮转: inode 不变、mtime 被刷新 -> L1 的 age 仍然很小,
     绝不会判"整机卡死"。
     (用系统里真的 logrotate 跑一遍, 不是自己写个假轮转)
  ② 改名式轮转(rsync 覆盖就是这么干的): inode 变了 -> L1 必须重新计时,
     不能拿"刚换过的文件"去判停滞。
  ③ 日志被 unlink(rsync 覆盖的真正后果): 进程还攥着旧 inode ->
     L1 必须判"日志管道断了", 而不是"整机卡死"。

★ 用到的东西都是现成的: 系统里的 logrotate、/proc/<pid>/fd。
★ 不碰任何生产文件, 全部在临时目录里做。
★ 跑法: python3 tests/test_watchdog_l1.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
L1_SH = os.path.join(PROJ, "scripts", "gate_watchdog_l1.sh")

STALL_SEC = 60          # 与 scripts/gate_watchdog.sh 的默认值一致


def sh(cmd: list) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.stdout.strip()


def l1_sink_state(err_log: str, pid: str) -> str:
    out = subprocess.run(["bash", "-c",
                          f'. "{L1_SH}"; l1_sink_state "{err_log}" "{pid}"'],
                         capture_output=True, text=True)
    return out.stdout.strip()


def l1_rotation_kind(err_log: str, prev: str) -> str:
    out = subprocess.run(["bash", "-c",
                          f'. "{L1_SH}"; l1_rotation_kind "{err_log}" "{prev}"'],
                         capture_output=True, text=True)
    return out.stdout.strip()


def l1_log_age(err_log: str, now: int) -> int:
    out = subprocess.run(["bash", "-c",
                          f'. "{L1_SH}"; l1_log_age "{err_log}" "{now}"'],
                         capture_output=True, text=True)
    return int(out.stdout.strip() or "999999")


class TestWatchdogL1(unittest.TestCase):

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="wd_l1_")
        self.log = os.path.join(self.td, "rk-gate-error.log")
        with open(self.log, "w") as f:
            f.write("[ch1] [车牌] 噪声行\n" * 100)
        self.proc = None

    def tearDown(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait(timeout=5)
        shutil.rmtree(self.td, ignore_errors=True)

    # ---------------------------------------------------------------
    def _start_writer(self):
        """起一个进程, 它的【fd 2】一直往 self.log 写(模拟 rk_gate)。

        ★ 必须用 os.dup2 真正改 fd 2, 不能只改 Python 的 sys.stderr ——
          sys.stderr=f 换的是【对象】, /proc/<pid>/fd/2 指向的还是原来那个。
          看门狗看的就是 /proc/<pid>/fd/2, 所以这里必须动真的 fd。
        """
        self.proc = subprocess.Popen(
            [sys.executable, "-c",
             "import os,sys,time\n"
             "f=open(sys.argv[1],'a',buffering=1)\n"
             "os.dup2(f.fileno(),2)\n"
             "while True:\n"
             "    os.write(2,b'tick\\n')\n"
             "    time.sleep(0.2)\n",
             self.log])
        time.sleep(1.0)
        return self.proc.pid

    # ---- ① copytruncate 不会误判 ----
    def test_01_copytruncate_keeps_inode_and_refreshes_mtime(self):
        """用【真的 logrotate】跑一遍 copytruncate。

        ★ 这是任务书那句"确认不会在 copytruncate 瞬间误判"的直接证据:
          · inode 不变     -> 进程手里的 fd 依然有效, 日志不丢
          · mtime 被刷新   -> L1 算出来的 age 一直很小, 不会判停滞
        """
        if not shutil.which("logrotate"):
            self.skipTest("系统里没有 logrotate, 跳过")
        pid = self._start_writer()
        inode_before = os.stat(self.log).st_ino
        # 先让它写一会儿, 保证文件有内容
        deadline = time.time() + 3
        while time.time() < deadline and os.path.getsize(self.log) < 200:
            time.sleep(0.1)

        cfg = os.path.join(self.td, "lr.conf")
        with open(cfg, "w") as f:
            f.write(f"{self.log} {{\n    size 1k\n    rotate 3\n"
                    f"    copytruncate\n    missingok\n    notifempty\n}}\n")
        r = subprocess.run(["logrotate", "-f", "-s", os.path.join(self.td, "st"),
                            cfg], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"logrotate 失败: {r.stderr}")

        st = os.stat(self.log)
        self.assertEqual(st.st_ino, inode_before,
                         "copytruncate 必须是同一个 inode(进程 fd 不该失效)")
        age = l1_log_age(self.log, int(time.time()))
        self.assertLess(age, STALL_SEC,
                        f"copytruncate 后日志 age={age}s, 超过阈值 {STALL_SEC}s "
                        f"就会被误判成整机卡死")
        # 进程还攥着这个 inode -> 管道没断
        self.assertEqual(l1_sink_state(self.log, str(pid)), "OK",
                         "copytruncate 之后 stderr 必须还指着这个文件")
        # 轮转判据: inode 没变 -> SAME(不是"刚被换过")
        self.assertEqual(l1_rotation_kind(self.log, str(inode_before)), "SAME")

    # ---- ② 改名式轮转: inode 变了 -> 重新计时 ----
    def test_02_rename_rotation_changes_inode(self):
        """改名式轮转(logrotate 默认的 create 模式 / rsync 覆盖)会换 inode。

        ★ L1 靠这个信号识别"刚轮转过", 重新计时, 不拿它判停滞。
        """
        inode_before = os.stat(self.log).st_ino
        os.rename(self.log, self.log + ".1")
        with open(self.log, "w"):
            pass
        inode_after = os.stat(self.log).st_ino
        self.assertNotEqual(inode_before, inode_after, "改名后 inode 必须变了")
        self.assertEqual(l1_rotation_kind(self.log, str(inode_before)), "ROTATED",
                         "L1 必须认出这是刚被换过的日志文件")

    # ---- ③ 日志被 unlink: 判"管道断了", 不判"整机卡死" ----
    def test_03_deleted_inode_is_reported_as_broken_sink(self):
        """★ 这就是 P-9 的真正后果: 进程攥着已被 unlink 的旧 inode。

        · 路径上的文件不再被写 -> mtime 冻结 -> L1 会看到"很久没日志"
        · 但这【不是】整机卡死, 是日志管道断了
        · 判定必须是 BROKEN, 报告里不能写"整机卡死"(会把排查方向带偏)
        """
        pid = self._start_writer()
        self.assertEqual(l1_sink_state(self.log, str(pid)), "OK")
        # 复现 rsync 覆盖的动作: 写临时文件 + rename 覆盖(旧 inode 被 unlink)
        tmp = self.log + ".tmpXXXX"
        with open(tmp, "w") as f:
            f.write("陈旧副本\n")
        os.rename(tmp, self.log)
        time.sleep(0.5)
        # 进程的老 fd 现在指向已被删除的 inode
        fd_target = os.readlink(f"/proc/{pid}/fd/2")
        self.assertIn("(deleted)", fd_target,
                      f"复现失败: fd2 现在指向 {fd_target}, 没变成 deleted")
        self.assertEqual(l1_sink_state(self.log, str(pid)), "BROKEN",
                         "日志管道断了必须判 BROKEN, 不能判成整机卡死")

    # ---- ④ 判据本身的一致性 ----
    def test_04_sink_state_unknown_when_no_pid(self):
        self.assertEqual(l1_sink_state(self.log, "0"), "UNKNOWN")
        self.assertEqual(l1_sink_state(self.log, ""), "UNKNOWN")
        self.assertEqual(l1_sink_state("", "1234"), "UNKNOWN")
        # 文件不存在时 age 给一个很大的值(触发告警而不是静默)
        self.assertGreater(l1_log_age(os.path.join(self.td, "nope.log"),
                                      int(time.time())), STALL_SEC)


if __name__ == "__main__":
    unittest.main(verbosity=2)
