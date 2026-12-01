#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_install_gate_service.py —— install_gate_service.sh 的离线自测

★ 为什么这个文件单独存在:
  install_gate_service.sh 在真机上要往 /etc/systemd/system 装 unit、
  要 enable/restart 【正在跑的服务】、还会改 config/gate.env 的锁路径 ——
  所以测试里【绝对不能】真跑一遍。
  做法: 脚本的安装/卸载目标全部用环境变量重定向到临时目录, 再把 systemctl
  换成桩(只记录调用, 什么都不做)。这样整套"装 -> 验 -> 卸"都在 /tmp 里
  跑完: 一个字节都不碰真机的 /etc, 更碰不到正在跑的服务与数据。

覆盖 v2.7.1 的要求:
  ① rk-gate-hub.service / rk-web-console.service 被收录进安装/卸载流程
  ② 这两个 unit 的状态目录保持 /var/lib/rk-gate/{hub,web-console},
     不会被日志目录重写带走(P-9 的假重启就出在日志那两棵镜像树上)
  ③ 卸载只回收 /etc 下的 unit, 【绝不】删用户数据
     (audit.db 与 console.token 都必须原封不动地还在)
  ④ 缺管理口令时只给指引: 不阻断核心安装, 也不自动写一个弱口令
  ⑤ 安装过程【绝不】改仓库里的 config/gate.env(那是 Git 跟踪的禁改文件)

跑法: python3 -m unittest discover -s tests -p "test_*.py"
"""
from __future__ import annotations

import hashlib
import os
import pwd
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
SCRIPT = os.path.join(PROJ, "scripts", "install_gate_service.sh")
UNIT_DIRS = os.path.join(PROJ, "scripts", "systemd")

ALL_UNITS = ("rk-gate.service", "rk-gate-watchdog.service",
             "rk-collect-crash.service", "rk-gate-fanout.service",
             "rk-gate-hub.service", "rk-web-console.service")
NEW_UNITS = ("rk-gate-hub.service", "rk-web-console.service")
START_SCRIPTS = ("start_gate_hub.sh", "start_web_console_service.sh")


def _sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class InstallSandbox:
    """一套"临时目录 + systemctl 桩"的安装环境。"""

    def __init__(self):
        self.td = tempfile.mkdtemp(prefix="rk_install_test_")
        self.unit_dir = os.path.join(self.td, "unit")
        self.logrotate_dir = os.path.join(self.td, "logrotate.d")
        self.state_dir = os.path.join(self.td, "etc-state")
        self.run_dir = os.path.join(self.td, "run")
        self.runtime_dir = os.path.join(self.td, "run-systemd")
        self.log_dir = os.path.join(self.td, "logs")
        self.hub_data_dir = os.path.join(self.td, "var-lib", "rk-gate", "hub")
        self.token_file = os.path.join(self.td, "console.token")
        self.stub_log = os.path.join(self.td, "systemctl.calls")
        self.env_file = os.path.join(self.td, "gate.env")
        for d in (self.unit_dir, self.logrotate_dir, self.state_dir,
                  self.run_dir, self.runtime_dir, self.log_dir,
                  self.hub_data_dir):
            os.makedirs(d, exist_ok=True)
        # ★ 用户数据: 审计库 + 控制台口令 —— 卸载【绝不许】删它们
        self.audit_db = os.path.join(self.hub_data_dir, "audit.db")
        with open(self.audit_db, "w", encoding="utf-8") as f:
            f.write("fake-audit-db\n")
        with open(self.token_file, "w", encoding="utf-8") as f:
            f.write("fake-token\n")
        # ★ systemctl 桩: 只记录调用, 什么都不做 —— 真机上的服务一个都不碰
        self.stub = os.path.join(self.td, "systemctl")
        with open(self.stub, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n"
                    'printf "%%s\\n" "$*" >> "%s"\n'
                    "exit 0\n" % self.stub_log)
        os.chmod(self.stub, 0o755)
        # ★ 环境配置: 日志目录/锁路径全指到临时目录, 绝不写真机
        with open(self.env_file, "w", encoding="utf-8") as f:
            f.write("GATE_LOG_DIR=%s\n" % self.log_dir)
            f.write("GATE_SERVICE_USER=%s\n" % pwd.getpwuid(os.getuid()).pw_name)
            f.write("GATE_BIN=%s\n" % os.path.join(self.td, "fake_rk_gate"))
            f.write("GATE_LOCK_FILE=%s\n" % os.path.join(self.run_dir,
                                                         "rk-gate.lock"))
        with open(os.path.join(self.td, "fake_rk_gate"), "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(os.path.join(self.td, "fake_rk_gate"), 0o755)

    def env(self) -> dict:
        e = dict(os.environ)
        e.update({
            "RK_GATE_OFFLINE_TEST": "1",
            "RK_GATE_UNIT_DIR": self.unit_dir,
            "RK_GATE_LOGROTATE_DIR": self.logrotate_dir,
            "RK_GATE_STATE_DIR": self.state_dir,
            "RK_GATE_RUN_DIR": self.run_dir,
            "RK_GATE_SYSTEMD_RUNTIME_DIR": self.runtime_dir,
            "RK_GATE_SYSTEMCTL": self.stub,
            "RK_GATE_ENV_FILE": self.env_file,
            "RK_GATE_HUB_DATA_DIR": self.hub_data_dir,
            "RK_GATE_TOKEN_FILE": self.token_file,
            # ★ 不读真机的外挂配置(gate.env.local 会改写日志目录)
            "GATE_ENV_LOCAL": os.path.join(self.td, "no-such-gate.env.local"),
        })
        return e

    def run_script(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", SCRIPT, *args], env=self.env(),
                              capture_output=True, text=True, timeout=120)

    def systemctl_calls(self) -> list:
        if not os.path.exists(self.stub_log):
            return []
        with open(self.stub_log, "r", encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip()]

    def cleanup(self):
        shutil.rmtree(self.td, ignore_errors=True)


class TestInstallGateService(unittest.TestCase):

    def setUp(self):
        self.sb = InstallSandbox()

    def tearDown(self):
        self.sb.cleanup()

    # ------------------------------------------------------------------
    # ① 脚本本身: 语法必须过
    # ------------------------------------------------------------------
    def test_01_script_syntax_ok(self):
        r = subprocess.run(["bash", "-n", SCRIPT], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 0,
                         f"install_gate_service.sh 语法错误: {r.stderr}")

    # ------------------------------------------------------------------
    # ② 安装: 6 个 unit 都要装上, 其中包含中枢与控制台
    # ------------------------------------------------------------------
    def test_02_install_registers_all_six_units(self):
        r = self.sb.run_script()
        self.assertEqual(r.returncode, 0, f"安装失败:\n{r.stdout}\n{r.stderr}")
        for u in ALL_UNITS:
            p = os.path.join(self.sb.unit_dir, u)
            self.assertTrue(os.path.exists(p), f"unit 没装上: {u}")
        # 中枢与控制台确实被【收录】进了安装流程(不只是仓库里有模板)
        for u in NEW_UNITS:
            self.assertIn(u, r.stdout, f"{u} 没有出现在安装输出里")

    # ------------------------------------------------------------------
    # ③ 路径保护: 两个新 unit 的状态目录不许被日志目录改写带走
    # ------------------------------------------------------------------
    def test_03_new_units_keep_their_own_state_paths(self):
        r = self.sb.run_script()
        self.assertEqual(r.returncode, 0, f"安装失败:\n{r.stdout}\n{r.stderr}")
        expect = {"rk-gate-hub.service": "/var/lib/rk-gate/hub",
                  "rk-web-console.service": "/var/lib/rk-gate/web-console"}
        for u, path in expect.items():
            installed = os.path.join(self.sb.unit_dir, u)
            with open(installed, "r", encoding="utf-8") as f:
                text = f.read()
            self.assertIn(path, text, f"{u} 里的状态目录 {path} 没了")
            # ★ 逐字节安装: 与仓库模板完全一致(日志目录重写碰不到它)
            with open(os.path.join(UNIT_DIRS, u), "rb") as f:
                repo_bytes = f.read()
            with open(installed, "rb") as f:
                got_bytes = f.read()
            self.assertEqual(got_bytes, repo_bytes,
                             f"{u} 必须逐字节安装(不得被日志路径重写改掉)")
            # ★ 就算日志目录是 /var/log 或 /var/log.hdd, 也不能出现
            self.assertNotIn("/var/log/", text,
                             f"{u} 里不该有 /var/log/ 前缀(会跟日志树混在一起)")

    # ------------------------------------------------------------------
    # ④ 启动脚本必须有 x 位(unit 的 ExecStart 直接调它们)
    # ------------------------------------------------------------------
    def test_04_start_scripts_are_executable(self):
        r = self.sb.run_script()
        self.assertEqual(r.returncode, 0, f"安装失败:\n{r.stdout}\n{r.stderr}")
        for s in START_SCRIPTS:
            p = os.path.join(PROJ, "scripts", s)
            self.assertTrue(os.path.exists(p), f"缺启动脚本: {s}")
            mode = os.stat(p).st_mode & 0o777
            self.assertEqual(mode, 0o755,
                             f"{s} 权限必须是 0755(unit 直接 ExecStart 它)")

    # ------------------------------------------------------------------
    # ⑤ 卸载: 回收 unit, 但【绝不】删用户数据
    # ------------------------------------------------------------------
    def test_05_uninstall_keeps_user_data(self):
        r = self.sb.run_script()
        self.assertEqual(r.returncode, 0, f"安装失败:\n{r.stdout}\n{r.stderr}")
        audit_before = _sha256(self.sb.audit_db)
        token_before = _sha256(self.sb.token_file)

        u = self.sb.run_script("--uninstall")
        self.assertEqual(u.returncode, 0, f"卸载失败:\n{u.stdout}\n{u.stderr}")

        # unit 必须回收干净
        for name in ALL_UNITS:
            self.assertFalse(os.path.exists(os.path.join(self.sb.unit_dir, name)),
                             f"卸载后 unit 还在: {name}")
        self.assertFalse(os.path.exists(
            os.path.join(self.sb.logrotate_dir, "rk-gate")),
            "卸载后 logrotate 规则还在")
        # ★ 用户数据必须原封不动
        self.assertTrue(os.path.exists(self.sb.audit_db),
                        "★ 卸载删掉了审计库 audit.db —— 绝对不允许")
        self.assertEqual(_sha256(self.sb.audit_db), audit_before,
                         "★ 审计库内容被改了")
        self.assertTrue(os.path.exists(self.sb.token_file),
                        "★ 卸载删掉了控制台口令 console.token —— 绝对不允许")
        self.assertEqual(_sha256(self.sb.token_file), token_before,
                         "★ 控制台口令内容被改了")

    # ------------------------------------------------------------------
    # ⑥ 缺口令: 只给指引, 不阻断安装, 也不自动写弱口令
    # ------------------------------------------------------------------
    def test_06_missing_token_only_warns(self):
        os.unlink(self.sb.token_file)
        r = self.sb.run_script()
        self.assertEqual(r.returncode, 0,
                         f"缺口令【不许】阻断核心安装:\n{r.stdout}\n{r.stderr}")
        self.assertIn("console.token", r.stdout, "输出里必须提到口令文件")
        self.assertIn("openssl rand -hex 16", r.stdout,
                      "必须给出清晰的生成指引")
        self.assertFalse(os.path.exists(self.sb.token_file),
                         "★ 脚本绝不许自动写一个弱口令")
        # 核心安装照样完成
        for u in ALL_UNITS:
            self.assertTrue(os.path.exists(os.path.join(self.sb.unit_dir, u)),
                            f"缺口令时 unit 仍要装上: {u}")

    # ------------------------------------------------------------------
    # ⑦ enable/restart 也要带上中枢与控制台
    # ------------------------------------------------------------------
    def test_07_enable_and_restart_cover_new_units(self):
        r = self.sb.run_script()
        self.assertEqual(r.returncode, 0, f"安装失败:\n{r.stdout}\n{r.stderr}")
        calls = self.sb.systemctl_calls()
        joined = "\n".join(calls)
        for u in NEW_UNITS:
            self.assertIn(u, joined,
                          f"{u} 必须出现在 enable/restart 的调用里")
        # 顺序: 中枢先起, 控制台后起(控制台的 unit 里是 Wants=hub)
        if "restart rk-gate-hub.service" in calls and \
                "restart rk-web-console.service" in calls:
            self.assertLess(calls.index("restart rk-gate-hub.service"),
                            calls.index("restart rk-web-console.service"),
                            "必须先起中枢再起控制台")

    # ------------------------------------------------------------------
    # ⑧ 静态检查: 脚本里【不许】出现删用户数据的命令
    # ------------------------------------------------------------------
    def test_08_script_source_never_deletes_user_data(self):
        with open(SCRIPT, "r", encoding="utf-8") as f:
            src = f.read()
        for line in src.splitlines():
            stripped = line.strip()
            if not stripped.startswith(("rm ", "rm -", "rm\t")):
                continue
            self.assertNotIn("/var/lib/rk-gate", stripped,
                             f"脚本里有删用户数据的命令: {stripped}")
            self.assertNotIn("console.token", stripped,
                             f"脚本里有删控制台口令的命令: {stripped}")

    # ------------------------------------------------------------------
    # ⑨ 安装绝不许改仓库里的 config/gate.env(Git 跟踪的禁改文件)
    # ------------------------------------------------------------------
    def test_09_install_does_not_touch_repo_gate_env(self):
        gate_env = os.path.join(PROJ, "config", "gate.env")
        before = _sha256(gate_env)
        r = self.sb.run_script()
        self.assertEqual(r.returncode, 0, f"安装失败:\n{r.stdout}\n{r.stderr}")
        self.assertEqual(_sha256(gate_env), before,
                         "★ 安装脚本改动了 config/gate.env —— 这是禁改文件")


if __name__ == "__main__":
    unittest.main()
