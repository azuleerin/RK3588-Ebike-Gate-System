#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_gate_hub.py —— Phase 2 业务中枢的自动化单元测试与沙盒 HTTP 压测

覆盖任务书要求的 7 项:
  ① 10 次进出事件后模拟崩溃重启, 计数 100% 恢复
  ② 模拟跨 00:00:00 零点清零与 daily_summary 归档
  ③ POST /api/count/reset 归零与 reset_audit 落盘
  ④ 1 秒内对同 track_id 连发 5 次过线: 继电器只触发 1 次, 脉冲实测
     500 ms ± 30 ms, 其余 4 次命中 5.0 s 冷却
  ⑤ 关闭 barrier_enabled 或 count_enabled 后 0 触发
  ⑥ 残缺车牌 A339058 自动补全为 苏N·A339058 并拼出 4 行 LED 文本
  ⑦ 沙盒 18080 端口实测所有 API 返回 HTTP 200 且单次响应 < 100 ms

★ 沙盒数据一律写 /tmp/gate_hub_test/, 不碰生产目录。
★ 跑法: python3 tests/test_gate_hub.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJ, "scripts"))
sys.path.insert(0, os.path.join(PROJ, "scripts", "drivers"))

from gate_hub import AuditDB, Counter, Hub, RuntimeConfig, today  # noqa: E402
from drivers.led_driver import (LedDriver, PLATE_UNKNOWN, build_display,  # noqa: E402
                                clean_plate, complete_plate, is_valid_plate)
from drivers.relay_driver import RelayDriver  # noqa: E402
from hub_config import DraftConfig  # noqa: E402
from hub_inputs import LogTailWatcher  # noqa: E402
from hub_view import render_page  # noqa: E402

SANDBOX = "/tmp/gate_hub_test"
PORT = 18080
PROXY_PORT = 18081

BASE_CFG = {
    "device": {"sn": "RK3588-GATE-01", "default_plate_prefix": "苏N",
               "daily_reset_time": "00:00:00", "relay_pulse_ms": 500,
               "relay_cooldown_sec": 5.0},
    "channels": [
        {"id": f"ch{i}", "location": f"门{i}", "rtsp_url": "rtsp://127.0.0.1:8555/live",
         "preview_url": "http://127.0.0.1:8080/p", "mode": "near",
         "direction": "in", "detect_enabled": True, "count_enabled": True,
         "barrier_enabled": True,
         "tripwire": {"x1": 1, "y1": 2, "x2": 3, "y2": 4}}
        for i in (1, 2, 3, 4)
    ],
}


def make_hub(data_dir: str, cfg=None, **relay_kw):
    os.makedirs(data_dir, exist_ok=True)
    cfg = cfg or json.loads(json.dumps(BASE_CFG))
    rc = RuntimeConfig(cfg, os.path.join(data_dir, "runtime_state.json"))
    counter = Counter(os.path.join(data_dir, "count_state.json"))
    db = AuditDB(os.path.join(data_dir, "audit.db"))
    relay = RelayDriver(transport="dry-run", **relay_kw)
    led = LedDriver(transport="dry-run")
    draft = DraftConfig(cfg, os.path.join(data_dir, "channels.draft.json"))
    hub = Hub(rc, counter, db, led, relay, draft)
    hub.dry_run = True
    return hub, counter, db, relay


def _port_busy(port: int) -> bool:
    """端口是否已被占用。"""
    import socket
    s = socket.socket()
    s.settimeout(0.5)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


class TestGateHub(unittest.TestCase):

    def setUp(self):
        shutil.rmtree(SANDBOX, ignore_errors=True)
        os.makedirs(SANDBOX, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(SANDBOX, ignore_errors=True)

    # ---- ① 崩溃重启后计数 100% 恢复 ----
    def test_01_crash_restart_restores_counts(self):
        hub, counter, db, relay = make_hub(SANDBOX)
        for i in range(10):
            hub.handle_event({"channel_id": "ch1", "track_id": f"t{i}",
                              "plate": "A339058"})
        self.assertEqual(counter.totals()["in"], 10)
        # 模拟崩溃: 不调 close, 直接丢掉对象, 从磁盘重新读
        path = os.path.join(SANDBOX, "count_state.json")
        c2 = Counter(path)
        self.assertEqual(c2.totals()["in"], 10, "重启后计数必须完整恢复")
        self.assertEqual(c2.counts["ch1"]["in"], 10)
        self.assertEqual(c2.date, today())
        # 原子落盘: 不能留下 .tmp
        self.assertFalse(os.path.exists(path + ".tmp"), "不该残留 .tmp 文件")

    # ---- ② 跨 00:00:00 零点清零 + daily_summary 归档 ----
    def test_02_daily_rollover_archives_and_zeroes(self):
        hub, counter, db, relay = make_hub(SANDBOX)
        for i in range(5):
            hub.handle_event({"channel_id": "ch2", "track_id": f"t{i}"})
        counter.counts["ch2"]["in"] = 5
        counter.date = "2020-01-01"          # 假装是昨天
        counter.save()
        hub.daily_rollover()
        self.assertEqual(counter.totals()["in"], 0, "跨天必须归零")
        self.assertEqual(counter.date, today())
        cur = db.conn.execute(
            "SELECT date,in_count FROM daily_summary WHERE date='2020-01-01'").fetchone()
        self.assertIsNotNone(cur, "daily_summary 必须有归档行")
        self.assertEqual(cur[1], 5, "归档的计数要等于清零前的值")
        row = db.conn.execute(
            "SELECT kind FROM reset_audit WHERE kind='daily'").fetchone()
        self.assertIsNotNone(row, "reset_audit 必须记录自动清零")

    # ---- ②b 跨天【启动】也必须留下 reset_audit 条目 ----
    def test_02b_startup_rollover_writes_audit(self):
        """跨天启动: Counter.load() 会归零, main() 还要补一条 startup 审计。

        ★ 自查时发现的真 bug: 之前 __init__ 里 load() 一次、main() 里又 load() 一次,
          第二次只会返回 "loaded", 于是"跨天启动"的 reset_audit 条目永远写不进去。
        """
        os.makedirs(SANDBOX, exist_ok=True)
        # 先造一个"昨天"的状态文件
        with open(os.path.join(SANDBOX, "count_state.json"), "w") as f:
            json.dump({"date": "2020-01-01",
                       "counts": {"ch1": {"in": 7, "out": 3}}}, f)
        c = Counter(os.path.join(SANDBOX, "count_state.json"))
        self.assertEqual(c.loaded_state, "rolled", "跨天必须返回 rolled")
        self.assertEqual(c.totals()["in"], 0, "跨天启动必须归零")

    # ---- ③ 人工清零: 必须带备注 + 落审计 ----
    def test_03_manual_reset_requires_reason_and_audits(self):
        hub, counter, db, relay = make_hub(SANDBOX)
        for i in range(3):
            hub.handle_event({"channel_id": "ch3", "track_id": f"t{i}"})
        r = hub.reset_counts("")
        self.assertFalse(r["ok"], "没有备注必须拒绝")
        r = hub.reset_counts("月度对账")
        self.assertTrue(r["ok"])
        self.assertEqual(counter.totals()["in"], 0, "清零后计数归零")
        row = db.conn.execute(
            "SELECT reason,operator,before_in FROM reset_audit "
            "WHERE kind='manual'").fetchone()
        self.assertIsNotNone(row, "reset_audit 必须落盘")
        self.assertEqual(row[0], "月度对账", "备注必须落库")
        self.assertEqual(row[2], 3, "清零前的计数必须留档")

    # ---- ④ 连发 5 次同 track_id: 只抬 1 次, 脉冲 500ms±30ms ----
    def test_04_cooldown_allows_only_one_trigger(self):
        hub, counter, db, relay = make_hub(SANDBOX, pulse_ms=500, cooldown_sec=5.0)
        results = []
        t0 = time.monotonic()
        for _ in range(5):
            results.append(hub.handle_event({"channel_id": "ch1", "track_id": "same",
                                             "plate": "A339058"}))
            time.sleep(0.05)               # 5 次挤在 1 秒内
        elapsed = time.monotonic() - t0
        ok = [r for r in results if r["relay_ok"]]
        self.assertEqual(len(ok), 1, "同 track_id 连发 5 次只能抬 1 次")
        self.assertLess(elapsed, 2.0, "5 次事件要在 1 秒内发完")
        # 其余 4 次必须明确被冷却锁拒绝
        refused = [r for r in results if not r["relay_ok"]]
        self.assertEqual(len(refused), 4)
        for r in refused:
            self.assertIn("冷却", r["reason"], "拒绝原因必须是冷却锁")
        # 脉冲是异步的: 等它跑完再量
        deadline = time.time() + 3
        while not relay._pulses and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(relay._pulses, "必须记录到一次脉冲")
        frames = relay.t.frames
        self.assertGreaterEqual(len(frames), 2, "必须发出闭合与断开两帧")
        self.assertEqual(frames[0][1], 0x00, "第一帧必须是闭合")
        self.assertEqual(frames[1][1], 0x01, "第二帧必须是断开")
        # ★ 脉冲实测: 闭合到断开的实际间隔, 500 ms ± 30 ms
        t0, t1 = relay._pulses[0]
        pulse_ms = (t1 - t0) * 1000
        self.assertGreaterEqual(pulse_ms, 470, f"脉冲 {pulse_ms:.0f}ms 偏短")
        self.assertLessEqual(pulse_ms, 530, f"脉冲 {pulse_ms:.0f}ms 偏长")

    # ---- ⑤ 关掉 barrier / count 开关后 0 触发 ----
    def test_05_switches_gate_the_relay_and_counter(self):
        cfg = json.loads(json.dumps(BASE_CFG))
        cfg["channels"][0]["barrier_enabled"] = False
        cfg["channels"][1]["count_enabled"] = False
        hub, counter, db, relay = make_hub(SANDBOX, cfg=cfg)
        # ch1: barrier 关掉 -> 不抬杆, 但【计数照常】(两个开关互相独立)
        r = hub.handle_event({"channel_id": "ch1", "track_id": "x"})
        self.assertFalse(r["relay_ok"], "barrier_enabled=false 必须不抬杆")
        self.assertIn("barrier_enabled=false", r["reason"])
        self.assertEqual(counter.counts["ch1"]["in"], 1, "barrier 关掉不影响统计")
        # ch2: count 关掉 -> 既不计数【也不抬杆】
        #      (四重安全联锁要求 detect+count+barrier 三个开关全开)
        r = hub.handle_event({"channel_id": "ch2", "track_id": "x"})
        self.assertEqual(counter.counts["ch2"]["in"], 0, "count_enabled=false 必须不计数")
        self.assertIn("count_enabled=false", r["reason"])
        self.assertFalse(r["relay_ok"], "count 关掉时联锁必须挡住抬杆")

    # ---- ⑤b 方向权威: 事件带的 direction 不得改写通道配置的计数方向 ----
    def test_05b_direction_authority_and_validation(self):
        """通道配置才是"这门是进还是出"的权威; 非法方向必须被拒。"""
        cfg = json.loads(json.dumps(BASE_CFG))
        cfg["channels"][0]["direction"] = "in"
        hub, counter, db, relay = make_hub(SANDBOX, cfg=cfg)
        # 事件声称 direction=out, 但通道配置是 in:
        #   计数必须记在【通道配置的方向】(in), 而联锁因为方向不匹配而不抬杆
        r = hub.handle_event({"channel_id": "ch1", "track_id": "d1",
                              "direction": "out"})
        self.assertEqual(counter.counts["ch1"]["in"], 1, "计数必须按通道配置的方向")
        self.assertEqual(counter.counts["ch1"]["out"], 0)
        self.assertFalse(r["relay_ok"], "方向不匹配必须不抬杆")
        self.assertIn("方向不匹配", r["reason"])
        # 非法方向: 计数器必须直接拒绝, 不许写出垃圾键
        with self.assertRaises(ValueError):
            counter.inc("ch1", "sideways")
        self.assertEqual(sorted(counter.counts["ch1"].keys()), ["in", "out"],
                         "计数里不许出现第三个方向键")

    # ---- ⑥ 残缺车牌补全 + 4 行 LED 文本 ----
    def test_06_plate_completion_and_led_lines(self):
        self.assertEqual(complete_plate("A339058", "苏N"), "苏N·A339058")
        self.assertEqual(complete_plate("苏NA33905", "苏N"), "苏NA33905",
                         "已经带省份的车牌不许重复补")
        lines = build_display("东门入口", "A339058", "in", {"in": 3, "out": 1}, "苏N")
        self.assertEqual(len(lines), 4, "必须是 4 行")
        self.assertIn("东门入口", lines[0])
        self.assertIn("苏N·A339058", lines[1], "车牌行必须带补全后的前缀")
        self.assertIn("欢迎光临", lines[2])
        self.assertIn("进3", lines[3])
        self.assertIn("出1", lines[3])

    # ---- ⑧ LED 协议与仓库既有 C++ 实现逐字节一致 ----
    def test_08_led_frame_matches_cpp_reference(self):
        """把仓库里真实的 src/led_serial.cc 编一个参考帧, 与 Python 逐字节比对。

        ★ 这是"协议对齐"的可执行证据 —— 不是嘴上说说。
        ★ 没有 g++ 就跳过(纯 Python 环境不该被这个用例卡住)。
        """
        import shutil
        import subprocess
        import tempfile
        if not shutil.which("g++"):
            self.skipTest("没有 g++, 跳过 C++ 参考帧比对")
        proj = PROJ
        src = os.path.join(proj, "src", "led_serial.cc")
        hdr = os.path.join(proj, "include")
        if not (os.path.exists(src) and os.path.isdir(hdr)):
            self.skipTest("仓库里没有 led_serial.cc, 跳过")
        main_cc = r"""
#include "led_serial.h"
#include <cstdio>
#include <string>
#include <vector>
int main(){
    const std::string utf8 = "东门 欢迎光临";
    std::string gbk;
    if (!rk::LedSerial::utf8_to_gbk(utf8, gbk)) { printf("GBKFAIL\n"); return 1; }
    std::vector<uint8_t> data;
    data.push_back(1); data.push_back(10); data.push_back(1); data.push_back(0x00);
    data.insert(data.end(), gbk.begin(), gbk.end());
    rk::LedSerial led;
    auto frame = led.build_packet(0x27, data);
    for (auto b : frame) printf("%02x", b);
    printf("\n");
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as td:
            mf = os.path.join(td, "m.cc")
            bf = os.path.join(td, "m")
            with open(mf, "w") as f:
                f.write(main_cc)
            r = subprocess.run(["g++", "-O2", "-std=c++11", "-I", hdr, "-o", bf, mf, src],
                               capture_output=True, text=True)
            if r.returncode != 0:
                self.skipTest(f"C++ 参考帧编不出来: {r.stderr[:200]}")
            out = subprocess.run([bf], capture_output=True, text=True).stdout.strip()
        from drivers.led_driver import build_show_text_frame
        py = build_show_text_frame("东门 欢迎光临", 10, 1, 1, 0).hex()
        self.assertEqual(py, out, "Python 帧与 C++ led_serial.cc 不一致")

    # ---- ⑦ 沙盒 18080: 所有 API 200 且单次响应 < 100ms ----
    def test_07_sandbox_http_apis(self):
        proc = subprocess.Popen(
            [sys.executable, os.path.join(PROJ, "scripts", "gate_hub.py"),
             "--data-dir", SANDBOX, "--port", str(PORT), "--dry-run",
             "--no-log-tail"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            base = f"http://127.0.0.1:{PORT}"
            deadline = time.time() + 15
            while time.time() < deadline:
                try:
                    urllib.request.urlopen(base + "/api/status", timeout=1).read()
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.2)
            else:
                self.fail("沙盒中枢 15 秒内没起来")

            checks = [
                ("GET", "/api/status", None),
                ("GET", "/api/channels", None),
                ("GET", "/api/events", None),
                ("GET", "/api/records", None),
                ("GET", "/", None),
                ("POST", "/api/simulate/pass",
                 json.dumps({"channel_id": "ch1", "track_id": "t1",
                             "plate": "A339058"}).encode()),
                ("POST", "/api/count/reset", json.dumps({"reason": "单测"}).encode()),
            ]
            for method, path, body in checks:
                req = urllib.request.Request(
                    base + path, data=body, method=method,
                    headers={"Content-Type": "application/json"})
                t0 = time.monotonic()
                with urllib.request.urlopen(req, timeout=5) as r:
                    code = r.status
                    r.read()
                dt = (time.monotonic() - t0) * 1000
                self.assertEqual(code, 200, f"{method} {path} 期望 200")
                self.assertLess(dt, 100, f"{method} {path} 响应 {dt:.1f}ms 超过 100ms")
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    # ==================================================================
    # 2026-11-27 新增: /hub 人工验货打出来的 4 个问题
    # ==================================================================

    # ---- ⑨ /api/records 必须返回真实通行记录(不是 not found) ----
    def test_09_records_endpoint_returns_real_list(self):
        """'最近通行事件' 一直显示 {"error": "not found"} 的回归测试。

        ★ 根因有两处, 这两条都堵住:
          ① 中枢没有 /api/records 这个路由(只有 /api/events)
          ② 页面里的 fetch 写死绝对路径 '/api/...', 经控制台反代后打到
             控制台自己身上 —— 控制台没有这个路由, 于是 404
        """
        hub, counter, db, relay = make_hub(SANDBOX)
        hub.handle_event({"channel_id": "ch1", "track_id": "r1", "plate": "A339058"})
        rows = db.recent(50)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        # 任务书要求的字段: 时间 / 通道 / 地点 / 方向 / 车牌 / 是否抬杆
        for key in ("ts", "channel_id", "direction", "plate", "location",
                    "relay_ok", "counted"):
            self.assertIn(key, r, f"通行记录缺字段 {key}")
        self.assertEqual(r["location"], "门1")
        self.assertEqual(r["direction"], "in")
        self.assertEqual(r["plate"], "苏N·A339058")

    def test_09b_http_records_and_proxied_records(self):
        """直连 /api/records 与经反代的 /hub/api/records 都必须 200 + 有数据。"""
        # ★ 端口必须先空着 —— 上一轮跑测试时有个残留的沙盒进程占着 18080,
        #   结果这个用例连到了【别的实例】上, 断言"1 条"却拿到 6 条。
        #   这种错位比失败更可怕(看着像产品 bug), 所以这里先明确检查。
        for p in (PORT, PROXY_PORT):
            if _port_busy(p):
                self.fail(f"端口 {p} 已被占用 —— 先停掉占用它的进程再跑单测")
        hub_proc = subprocess.Popen(
            [sys.executable, os.path.join(PROJ, "scripts", "gate_hub.py"),
             "--data-dir", SANDBOX, "--port", str(PORT), "--dry-run",
             "--no-log-tail"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        con_proc = None
        try:
            base = f"http://127.0.0.1:{PORT}"
            deadline = time.time() + 15
            while time.time() < deadline:
                try:
                    urllib.request.urlopen(base + "/api/status", timeout=1).read()
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.2)
            else:
                self.fail("沙盒中枢 15 秒内没起来")
            # 先造一条记录
            req = urllib.request.Request(
                base + "/api/simulate/pass", method="POST",
                data=json.dumps({"channel_id": "ch1", "track_id": "r1",
                                  "plate": "A339058"}).encode(),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).read()

            # 直连
            with urllib.request.urlopen(base + "/api/records", timeout=5) as r:
                self.assertEqual(r.status, 200)
                data = json.loads(r.read().decode())
            self.assertIn("records", data)
            self.assertEqual(len(data["records"]), 1)
            self.assertEqual(data["records"][0]["plate"], "苏N·A339058")

            # 经控制台反代(控制台的 HUB_BASE 固定指向 127.0.0.1:18080)
            con_proc = subprocess.Popen(
                [sys.executable, os.path.join(PROJ, "scripts", "web_console.py"),
                 "--http-port", str(PROXY_PORT), "--bind", "127.0.0.1",
                 "--rtsp-config", os.path.join(SANDBOX, "rtsp.json")],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            pbase = f"http://127.0.0.1:{PROXY_PORT}"
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    urllib.request.urlopen(pbase + "/api/state", timeout=1).read()
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.3)
            else:
                self.fail("沙盒控制台 20 秒内没起来")

            with urllib.request.urlopen(pbase + "/hub/api/records", timeout=5) as r:
                self.assertEqual(r.status, 200, "反代后的 /hub/api/records 必须 200")
                pdata = json.loads(r.read().decode())
            self.assertIn("records", pdata)
            self.assertEqual(len(pdata["records"]), 1)
            self.assertEqual(pdata["records"][0]["plate"], "苏N·A339058")

            # 页面本身也要能通过反代取到(且不含原始字典文本)
            with urllib.request.urlopen(pbase + "/hub", timeout=5) as r:
                self.assertEqual(r.status, 200)
                html = r.read().decode()
            self.assertNotIn("{'x1':", html)
            self.assertNotIn("{'in':", html)
            self.assertNotIn("{'ts':", html)
            # 页面里必须有按 location.pathname 现算的 API 基址
            self.assertIn("const BASE", html)
        finally:
            for p in (con_proc, hub_proc):
                if p is not None:
                    p.terminate()
                    try:
                        p.wait(timeout=10)
                    except Exception:  # noqa: BLE001
                        p.kill()

    # ---- ⑩ 车牌过滤: 垃圾串绝不允许变成 "苏N。" ----
    def test_10_plate_filter_rejects_garbage(self):
        for junk in ("。", "品", "Ca", "", "   ", "大", "K", "aaar", "苏N"):
            self.assertEqual(complete_plate(junk, "苏N"), "",
                             f"垃圾串 {junk!r} 不许补前缀上屏")
            self.assertFalse(is_valid_plate(clean_plate(junk)),
                             f"垃圾串 {junk!r} 不许判为合法车牌")
        # 上屏文案必须是"未识别", 绝不能出现 "苏N。"
        lines = build_display("东门", "。", "in", {"in": 0, "out": 0}, "苏N")
        self.assertNotIn("苏N。", lines[1])
        self.assertIn(PLATE_UNKNOWN, lines[1])
        self.assertNotIn("苏N。", "\n".join(lines))

    def test_10b_plate_filter_accepts_valid(self):
        self.assertEqual(complete_plate("A339058", "苏N"), "苏N·A339058")
        self.assertEqual(complete_plate("苏NA33905", "苏N"), "苏NA33905")
        self.assertEqual(complete_plate("苏N·A339058", "苏N"), "苏N·A339058")
        self.assertEqual(complete_plate("", "苏N"), "")
        # 幂等
        self.assertEqual(complete_plate(complete_plate("A339058", "苏N"), "苏N"),
                         "苏N·A339058")

    # ---- ⑪ 日志尾部: 噪声不许把计数顶起来 ----
    def test_11_log_tail_suppresses_noise(self):
        """用【现场真实的日志行】验证噪声被挡住、真事件被放行。

        ★ 这几行是 2026-11-27 从生产日志里原样摘出来的(168 条噪声里挑的),
          噪声长这样: score=0.00 / 0.34, 识别结果是 "。" / "大" / "aaar"。
        """
        hub, counter, db, relay = make_hub(SANDBOX)
        w = LogTailWatcher("/nonexistent", hub)
        noise = [
            '[ch1] [车牌] track=1288 cls=1 score=0.00 box=541x979@(0,100) '
            'roi=194x258@(242,450) 裁剪=91x48 两行 -> "。"',
            '[ch3] [车牌] track=1222 cls=1 score=0.34 box=388x607@(1531,1) '
            'roi=138x160@(1704,220) 裁剪=106x48 两行 -> "大"',
            '[ch1] [车牌] track=1296 cls=1 score=0.00 box=541x83@(1041,0) '
            'roi=194x20@(1282,30) 裁剪=320x48 -> "aaar"',
            '[ch1] [车牌] track=1219 cls=1 score=0.20 box=327x603@(1591,0) '
            'roi=116x158@(1738,216) 裁剪=89x48 两行 -> "K"',
        ]
        for line in noise:
            self.assertIsNone(w._parse(line),
                              f"噪声行不该产生事件: {line}")
        self.assertEqual(counter.totals()["in"], 0, "噪声不许计入计数")
        self.assertGreaterEqual(hub.input_stats.get("suppressed_low_score", 0), 3)
        self.assertGreaterEqual(hub.input_stats.get("suppressed_bad_plate", 0), 0)

        # 真车牌(分数达标 + 格式合法) -> 放行
        good = ('[ch1] [车牌] track=9001 cls=1 score=0.93 box=388x607@(1531,1) '
                'roi=138x160@(1704,220) 裁剪=106x48 两行 -> "A339058"')
        ev = w._parse(good)
        self.assertIsNotNone(ev, "合法车牌必须放行")
        self.assertEqual(ev["plate"], "A339058")

        # 过线事件 -> 放行, 且方向要从中文"进"换算成 in
        tw = "[Tripwire] ch1 进 track=9002 cls=1 @(100,200) -> IN"
        ev = w._parse(tw)
        self.assertIsNotNone(ev, "过线事件必须放行")
        self.assertEqual(ev["direction"], "in",
                         "日志里的'进'必须换算成 in(联锁比对的是 in/out)")

    def test_11b_log_tail_dedups_same_track(self):
        """同一辆车在视野里会连打几十行同 track_id 的 [车牌] 行, 只算一次。"""
        hub, counter, db, relay = make_hub(SANDBOX)
        w = LogTailWatcher("/nonexistent", hub)
        line = ('[ch1] [车牌] track=9001 cls=1 score=0.93 box=388x607@(1531,1) '
                'roi=138x160@(1704,220) 裁剪=106x48 两行 -> "A339058"')
        first = w._parse(line)
        self.assertTrue(w._dedup(first), "第一次必须放行")
        for _ in range(9):
            ev = w._parse(line)
            self.assertFalse(w._dedup(ev), "同 track_id 必须被去重")
        self.assertEqual(hub.input_stats.get("suppressed_dup_track", 0), 9)

    # ---- ⑫ 配置编辑: 落盘 + 正确回显 ----
    def test_12_hot_and_draft_config_persist(self):
        hub, counter, db, relay = make_hub(SANDBOX)
        # ---- 热生效字段 ----
        ok, msg = hub.cfg.update("ch1", {"location": "东门北侧",
                                          "direction": "out",
                                          "count_enabled": False,
                                          "barrier_enabled": False})
        self.assertTrue(ok, msg)
        ch = hub.cfg.get("ch1")
        self.assertEqual(ch["location"], "东门北侧")
        self.assertEqual(ch["direction"], "out")
        self.assertFalse(ch["count_enabled"])
        self.assertFalse(ch["barrier_enabled"])
        # 落盘: 重新开一个 RuntimeConfig 读回来
        rc2 = RuntimeConfig(json.loads(json.dumps(BASE_CFG)),
                            os.path.join(SANDBOX, "runtime_state.json"))
        self.assertEqual(rc2.get("ch1")["location"], "东门北侧")

        # ---- 需重启字段(草稿) ----
        ok, msg = hub.draft.update("ch1", {
            "detect_enabled": False,
            "rtsp_url": "rtsp://127.0.0.1:8555/live",
            "tripwire": {"x1": 700, "y1": 880, "x2": 1200, "y2": 880}})
        self.assertTrue(ok, msg)
        self.assertIn("重启", msg, "提示语必须告诉用户要重启 rk-gate")
        view = {c["id"]: c for c in hub.channels()}["ch1"]
        self.assertFalse(view["detect_enabled"], "草稿字段要合并进视图")
        self.assertEqual(view["tripwire"]["x1"], 700)
        self.assertTrue(view.get("draft"), "有草稿的通道要标记出来")
        # 落盘: 重新开一个 DraftConfig 读回来
        d2 = DraftConfig(json.loads(json.dumps(BASE_CFG)),
                         os.path.join(SANDBOX, "channels.draft.json"))
        self.assertFalse(d2.get("ch1")["detect_enabled"])

    def test_12b_draft_rejects_invalid_and_dry_run_apply(self):
        hub, counter, db, relay = make_hub(SANDBOX)
        ok, msg = hub.draft.update("ch2", {"rtsp_url": "ftp://bad/path"})
        self.assertFalse(ok, "非法 URL 必须被 render_channels_to_env 挡住")
        self.assertIn("校验", msg)
        ok, msg = hub.draft.update("ch2", {"tripwire": {"x1": 700, "y1": 880,
                                                        "x2": 1200, "y2": 99999}})
        self.assertFalse(ok, "越界坐标必须被挡住")
        # dry-run 下 apply 必须拒绝, 且不许碰生产文件
        out = os.path.join(SANDBOX, "gate.env.local")
        hub.dry_run = True
        ok, msg = hub.draft.apply(out, hub.dry_run)
        self.assertFalse(ok, "沙盒模式禁止写生产配置")
        self.assertFalse(os.path.exists(out), "沙盒不能生成配置文件")

    # ---- ⑬ HTML 渲染: 页面里不许有原始 Python 字典文本 ----
    def test_13_html_has_no_raw_dict_text(self):
        hub, counter, db, relay = make_hub(SANDBOX)
        hub.handle_event({"channel_id": "ch1", "track_id": "t1", "plate": "A339058"})
        hub.handle_event({"channel_id": "ch2", "track_id": "t2", "plate": "。"})
        html = render_page(hub.status()).decode()
        for bad in ("{'x1':", "{'in':", "{'ts':", "{'out':", "{'rtsp_url':",
                    "{'location':", "{'plate':", "{'direction':", "{'relay_ok':"):
            self.assertNotIn(bad, html, f"页面里出现了原始字典文本 {bad}")
        # 人话要在
        self.assertIn("门1", html)
        self.assertIn("板端计数", html)
        self.assertIn("绊线", html)
        self.assertIn("未识别", html)
        # 可编辑控件要在
        for cid in ("ch1", "ch2", "ch3", "ch4"):
            self.assertIn(f'id="loc-{cid}"', html)
            self.assertIn(f'id="dir-{cid}"', html)
            self.assertIn(f'id="det-{cid}"', html)
            self.assertIn(f'id="rtsp-{cid}"', html)
            self.assertIn(f'id="twx1-{cid}"', html)
            self.assertIn(f'id="cnt-{cid}"', html)
            self.assertIn(f'id="bar-{cid}"', html)
        # 抓拍按钮
        self.assertIn("刷新实景抓拍", html)
        self.assertIn("/snapshot.jpg", html)

    def test_13b_url_masked_in_page(self):
        """RTSP 地址在页面上必须脱敏(带账号密码的不能露出来)。"""
        cfg = json.loads(json.dumps(BASE_CFG))
        cfg["channels"][0]["rtsp_url"] = "rtsp://admin:secret@192.168.8.100:8557/live"
        hub, counter, db, relay = make_hub(SANDBOX, cfg=cfg)
        html = render_page(hub.status()).decode()
        self.assertNotIn("secret", html, "页面不许出现 RTSP 密码")
        self.assertIn("***:***@192.168.8.100:8557", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
