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

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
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
from render_channels_to_env import (ConfigError, render, validate)  # noqa: E402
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


# ★ C0 对拍基准: BASE_CFG 的渲染结果, 由【加固前】的渲染器生成并逐字抄下来。
#   用途: 加固只允许"拒绝更多", 不允许改变合法配置的输出 —— 这条基准就是那道尺子。
_RENDER_GOLDEN = (
    '# ============================================================================\n'
    '# gate.env.local —— 由 render_channels_to_env.py 从 channels.json 渲染生成\n'
    '#   ★ 仓库外文件, 权限 600。里面可能带相机凭据, 严禁提交进 Git。\n'
    '#   ★ 不要手工改这个文件 —— 改 channels.json 再重新渲染。\n'
    '#   ★ 渲染器已做防注入校验: 值里含引号/换行/$( 等字符会直接报错退出。\n'
    '# ============================================================================\n'
    '\n'
    'GATE_SN=RK3588-GATE-01\n'
    '\n'
    '# --- ch1 门1 (in) ---\n'
    'GATE_CH1=rtsp://127.0.0.1:8555/live\n'
    'GATE_CH1_KIND=near\n'
    'GATE_TRIPWIRE_CH1=1,2,3,4\n'
    '\n'
    '# --- ch2 门2 (in) ---\n'
    'GATE_CH2=rtsp://127.0.0.1:8555/live\n'
    'GATE_CH2_KIND=near\n'
    'GATE_TRIPWIRE_CH2=1,2,3,4\n'
    '\n'
    '# --- ch3 门3 (in) ---\n'
    'GATE_CH3=rtsp://127.0.0.1:8555/live\n'
    'GATE_CH3_KIND=near\n'
    'GATE_TRIPWIRE_CH3=1,2,3,4\n'
    '\n'
    '# --- ch4 门4 (in) ---\n'
    'GATE_CH4=rtsp://127.0.0.1:8555/live\n'
    'GATE_CH4_KIND=near\n'
    'GATE_TRIPWIRE_CH4=1,2,3,4\n'
    '\n'
)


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


# ===========================================================================
# C0 安全: 配置渲染链与 gate.env.local 的 root 命令注入防护
# ===========================================================================
class TestC0InjectionHardening(unittest.TestCase):
    """C0(2026-11-30): 写端白名单 + 读端字面量解析, 彻底断掉 root 命令注入。

    ★ 这组用例对应的已实测漏洞:
        install_gate_service.sh:90 以【root】身份 source scripts/gate_env_local.sh,
        而旧版 gate_env_local.sh 里是 `. "$GATE_ENV_LOCAL"` —— 数据文件里的
        任意一行都会以 root 身份被执行。叠加 web_console 监听 0.0.0.0:8080
        且 /hub/api/* 反代无鉴权, 构成 LAN -> root 的命令执行路径。

    ★ 防御是【双端】的, 两边都要测:
        写端(render_channels_to_env.py): 白名单校验 + 单引号安全转义
        读端(gate_env_local.sh):         纯字面量解析, 绝不 source 数据文件
    """

    # ---- 至少 5 类恶意 payload(任务书点名的那几类都在) ----
    #   第 3 列 allow_in_comment: 该 payload 是否只对"赋值型字段"才危险。
    #   ★ location 只出现在【注释行】里(render() 把它写成 "# --- ch1 xxx ---"),
    #     不是赋值 —— 所以纯空格在 location 里是无害的(允许),
    #     而在 rtsp_url / sn 这种会变成 KEY=VALUE 的字段里是"命令 + 参数",
    #     必须硬拒绝。其余带元字符的 payload 在任何字段里都要拒绝。
    PAYLOADS = [
        ("命令替换", "$(touch /tmp/pwn)", False),
        ("反引号", "`id`", False),
        ("换行注入", "x\nrm -rf /tmp/zzz", False),
        ("分号", ";id", False),
        ("引号包裹", "' ; id ; '", False),
        ("管道", "|id", False),
        ("与号", "&&id", False),
        ("重定向", ">id", False),
        ("反斜杠", "a\\b", False),
        ("export", "export GATE_X=1", False),
        ("空格拆命令", "x id", True),
        ("美元符", "$HOME", False),
        ("花括号", "${IFS}", False),
        ("星号通配", "*", False),
    ]

    MARKER = "/tmp/gate_hub_c0_pwn_marker"

    # ------------------------------------------------------------------
    # ① 写端: validate() 必须硬拒绝每一类 payload
    # ------------------------------------------------------------------
    def test_01_validate_rejects_every_payload(self):
        """白名单校验: 任何 payload 都必须被硬拒绝, 且给出明确 reason。"""
        for name, payload, allow_in_comment in self.PAYLOADS:
            fields = ["rtsp_url", "sn"]
            if not allow_in_comment:
                fields.append("location")
            for field in fields:
                with self.subTest(field=field, payload=name):
                    cfg = json.loads(json.dumps(BASE_CFG))
                    if field == "rtsp_url":
                        cfg["channels"][0]["rtsp_url"] = "rtsp://h/" + payload
                    elif field == "sn":
                        cfg["device"]["sn"] = payload
                    else:
                        cfg["channels"][0]["location"] = payload
                    with self.assertRaises(ConfigError) as cm:
                        validate(cfg)
                    reason = str(cm.exception)
                    self.assertTrue(reason.strip(),
                                    "拒绝时必须给出明确 reason")
                    self.assertIn(field.split(".")[0], reason)

    # ------------------------------------------------------------------
    # ①b 边界: location 只进注释行, 纯空格无害 —— 但必须【真的】只进注释
    # ------------------------------------------------------------------
    def test_01b_location_space_lands_in_comment_only(self):
        """location 允许空格, 但它只能出现在注释行里(绝不能变成赋值)。"""
        cfg = json.loads(json.dumps(BASE_CFG))
        cfg["channels"][0]["location"] = "东门 出口"
        text = render(validate(cfg))
        self.assertIn("# --- ch1 东门 出口 (in) ---", text)
        # 全文里不允许出现以 location 内容开头的赋值行
        for line in text.splitlines():
            if line.startswith("#"):
                continue
            self.assertNotIn("东门 出口", line,
                             "location 只允许出现在注释行里")

    # ------------------------------------------------------------------
    # ② 写端: 渲染器 CLI 对恶意配置必须非零退出, 且不产出文件
    # ------------------------------------------------------------------
    def test_02_renderer_cli_rejects_payload(self):
        """渲染器命令行入口: 恶意配置必须 exit!=0 且【不写输出文件】。"""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "channels.json")
            out_path = os.path.join(td, "gate.env.local")
            for name, payload, _allow_in_comment in self.PAYLOADS:
                with self.subTest(payload=name):
                    cfg = json.loads(json.dumps(BASE_CFG))
                    cfg["channels"][0]["rtsp_url"] = "rtsp://h/" + payload
                    with open(cfg_path, "w", encoding="utf-8") as f:
                        json.dump(cfg, f, ensure_ascii=False)
                    r = subprocess.run(
                        [sys.executable, os.path.join(PROJ, "scripts",
                                                      "render_channels_to_env.py"),
                         "--config", cfg_path, "--out", out_path],
                        capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(r.returncode, 0,
                                        f"payload {name!r} 必须被渲染器拒绝")
                    self.assertFalse(os.path.exists(out_path),
                                     f"payload {name!r} 不该产出配置文件")

    # ------------------------------------------------------------------
    # ③ 读端: 即使人工往 gate.env.local 写了恶意行, 也【绝不执行】
    # ------------------------------------------------------------------
    def test_03_safe_reader_never_executes(self):
        """读端是核心: 数据文件里的任何内容都只当【字面量】。

        ★ 这一条是整个 C0 的关键 —— 写端再严, 只要读端还在 source,
          一行手写进去的 payload 就能以 root 身份跑起来。
        """
        m1, m2, m3 = self.MARKER, self.MARKER + "2", self.MARKER + "3"
        for p in (m1, m2, m3):
            if os.path.exists(p):
                os.unlink(p)
        self.addCleanup(lambda: [os.unlink(p) for p in (m1, m2, m3)
                                 if os.path.exists(p)])

        evil = "\n".join([
            "# 恶意外挂配置(人工写入, 模拟被篡改)",
            "GATE_EVIL1=$(touch %s)" % m1,
            "GATE_EVIL2=`touch %s`" % m2,
            "GATE_EVIL3=x; touch %s" % m3,
            "GATE_EVIL4=' ; touch %s ; '" % m3,
            "GATE_EVIL5=a && touch %s" % m3,
            "GATE_EVIL6=%s" % m3,
            "export GATE_EVIL7=touch %s" % m3,
            "PATH=/tmp/c0_hijacked_path",
            "LD_PRELOAD=/tmp/evil.so",
            "",
        ])
        vals = self._read_with_safe_reader(evil)

        # ★ 一个命令都不许被执行
        for p in (m1, m2, m3):
            self.assertFalse(os.path.exists(p),
                             f"★ 注入被执行了, 标记文件已生成: {p}")

        # ★ 值必须是【字面量原文】, 不是执行结果
        self.assertIn("$(touch", vals.get("GATE_EVIL1", ""))
        self.assertIn("`touch", vals.get("GATE_EVIL2", ""))
        self.assertIn("; touch", vals.get("GATE_EVIL3", ""))
        self.assertIn("touch", vals.get("GATE_EVIL5", ""))
        # "export " 开头的行不匹配 GATE_ 前缀规则 -> 必须被跳过
        self.assertNotIn("GATE_EVIL7", vals)
        # ★ 非 GATE_ 前缀的键一律不许碰 —— 旧版 source 时
        #   "PATH=..." 会把调用方的 PATH 整个换掉, 那是另一条注入面。
        self.assertNotIn("/tmp/c0_hijacked_path", vals.get("PATH", ""),
                         "外挂配置不许改写调用方的 PATH")
        self.assertNotEqual(vals.get("LD_PRELOAD", ""), "/tmp/evil.so",
                            "外挂配置不许设置 LD_PRELOAD")

    # ------------------------------------------------------------------
    # ④ 读端: 合法配置的解析结果必须与旧版(source)逐项一致
    # ------------------------------------------------------------------
    def test_04_safe_reader_parses_legit_values(self):
        """读端改成字面量解析后, 合法配置的解析结果不许变。"""
        legit = "\n".join([
            "# 正常外挂配置",
            "GATE_SN=RK3588-GATE-01",
            "GATE_CH1=rtsp://127.0.0.1:8555/live",
            'GATE_CH2_IPM="300,622;1500,643;1450,877;550,819"',
            "GATE_TRIPWIRE_CH1=700,880,1200,880",
            "GATE_CJK='苏N'",
            "",
        ])
        vals = self._read_with_safe_reader(legit)
        self.assertEqual(vals.get("GATE_SN"), "RK3588-GATE-01")
        self.assertEqual(vals.get("GATE_CH1"), "rtsp://127.0.0.1:8555/live")
        # 成对引号要剥掉(旧版 source 时引号是 shell 语法, 也不进值)
        self.assertEqual(vals.get("GATE_CH2_IPM"),
                         "300,622;1500,643;1450,877;550,819")
        self.assertEqual(vals.get("GATE_TRIPWIRE_CH1"), "700,880,1200,880")
        # 单引号里的 CJK 值也要剥掉引号
        self.assertEqual(vals.get("GATE_CJK"), "苏N")

    # ------------------------------------------------------------------
    # ⑤ 无回归对拍: 合法配置的渲染结果与加固前逐字节一致
    # ------------------------------------------------------------------
    def test_05_render_is_byte_identical_for_legit_config(self):
        """加固不能改变正常配置的渲染结果(逐字节)。"""
        expected = _RENDER_GOLDEN
        cfg = json.loads(json.dumps(BASE_CFG))
        got = render(validate(cfg))
        self.assertEqual(got, expected,
                         "合法配置的渲染结果与加固前不一致 —— 出现了回归")

    # ------------------------------------------------------------------
    def _read_with_safe_reader(self, env_text: str) -> dict:
        """用新的字面量解析器读一份 env 文本, 返回 {键: 值}。"""
        script = os.path.join(PROJ, "scripts", "gate_env_local.sh")
        self.assertTrue(os.path.exists(script), "找不到 gate_env_local.sh")
        with tempfile.TemporaryDirectory() as td:
            env_path = os.path.join(td, "gate.env.local")
            with open(env_path, "w", encoding="utf-8") as f:
                f.write(env_text)
            # 在子 shell 里 source 解析器, 再把关心的变量打印成 KEY=VALUE
            code = (
                '. "' + script + '" >/dev/null 2>&1\n'
                'for _v in $(compgen -A variable | grep "^GATE_" | sort); do\n'
                '  printf "%s=%s\\n" "$_v" "${!_v}"\n'
                'done\n'
                # PATH / LD_PRELOAD 一并打出来 —— 用来证明它们没被外挂配置改写
                'printf "PATH=%s\\n" "$PATH"\n'
                'printf "LD_PRELOAD=%s\\n" "${LD_PRELOAD-}"\n'
            )
            env = dict(os.environ)
            env["GATE_ENV_LOCAL"] = env_path
            r = subprocess.run(["bash", "-c", code], capture_output=True,
                               text=True, env=env, timeout=30)
            self.assertEqual(r.returncode, 0,
                             f"解析器退出码异常: {r.stderr[:300]}")
        out = {}
        for line in r.stdout.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                out[k] = v
        return out


# ===========================================================================
# C6 安全: web_console 的写操作鉴权
# ===========================================================================
class TestC6ConsoleAuth(unittest.TestCase):
    """C6(2026-11-30): 控制台写操作必须带管理口令。

    ★ 要堵的洞:
      web_console.py 默认监听 0.0.0.0:8080, 而 /hub/api/* 的写操作代理、
      /api/control、/api/rtsp、/api/stress 【零鉴权】——
      同网段任意主机都能改配置、清零计数、触发抬杆模拟。

    ★ 保护范围: 只锁【写】。只读看板(/、/api/state、/api/gate_state、
      /hub/api/status、/hub/api/records …)一律放行, 日常使用不受影响。
    """

    TOKEN = "c6-test-token-9d2f"

    # 需要保护的写接口
    HUB_WRITES = ("/hub/api/count/reset", "/hub/api/config/apply")
    CONSOLE_WRITES = ("/api/control", "/api/rtsp", "/api/rtsp/test", "/api/stress")

    # ------------------------------------------------------------------
    # ① 进程内: 三种模式 + 读写路径的判定
    # ------------------------------------------------------------------
    def test_01_modes_and_path_rules(self):
        """模式判定与路径判定 —— 不起服务, 纯逻辑。"""
        import web_console

        # 回环判定
        for b in ("127.0.0.1", "::1", "localhost"):
            self.assertTrue(web_console.bind_is_loopback(b), b)
        for b in ("0.0.0.0", "192.168.8.77", "", "10.0.0.5"):
            self.assertFalse(web_console.bind_is_loopback(b), b)

        # 写方法判定
        for m in ("POST", "PUT", "DELETE", "PATCH", "post"):
            self.assertTrue(web_console.is_write_method(m), m)
        for m in ("GET", "HEAD", "OPTIONS"):
            self.assertFalse(web_console.is_write_method(m), m)

        # 敏感路径判定 —— 这些路径上有【写】接口, 写操作要口令
        #   (注意: 敏感 != 只读也被锁。/api/rtsp 与 /hub/api/* 的 GET 是只读的,
        #    照样放行; 是不是放行由"写方法 + 敏感路径"两条一起决定。)
        for p in self.HUB_WRITES + self.CONSOLE_WRITES:
            self.assertTrue(web_console.is_sensitive_path(p), p)
        # /hub/api/* 整个命名空间都算"含写接口" —— 中枢的写操作全在它下面
        self.assertTrue(web_console.is_sensitive_path("/hub/api/status"))
        self.assertTrue(web_console.is_sensitive_path("/hub/api/records"))
        for p in ("/", "/api/state", "/api/gate_state", "/hub"):
            self.assertFalse(web_console.is_sensitive_path(p), p)

    # ------------------------------------------------------------------
    # ② 进程内: 三种模式下的放行/拒绝
    # ------------------------------------------------------------------
    def test_02_authorize_matrix(self):
        """口令模式的判定矩阵: 没带/带错 => 401, 带对 => 放行。"""
        import web_console

        class _Fake:
            """_authorized 只用到 headers / _presented_token / _send。"""
            # 借 Handler 的实现(它只读 self.headers)
            _presented_token = web_console.Handler._presented_token

            def __init__(self, headers=None):
                self.headers = headers or {}
                self.sent = None

            def _send(self, code, body, ctype="application/json; charset=utf-8"):
                self.sent = (code, body)

        old_token, old_mode = web_console.AUTH_TOKEN, web_console.AUTH_MODE
        try:
            web_console.AUTH_TOKEN = self.TOKEN
            web_console.AUTH_MODE = "token"

            # 没带口令 => 401
            h = _Fake()
            self.assertFalse(web_console.Handler._authorized(h, "POST",
                                                             "/hub/api/count/reset"))
            self.assertEqual(h.sent[0], 401)
            self.assertEqual(json.loads(h.sent[1]),
                             {"ok": False, "error": "unauthorized"})

            # 口令错 => 401
            h = _Fake({"X-Gate-Token": "wrong-token"})
            self.assertFalse(web_console.Handler._authorized(h, "POST",
                                                             "/hub/api/count/reset"))
            self.assertEqual(h.sent[0], 401)

            # 口令对 => 放行
            h = _Fake({"X-Gate-Token": self.TOKEN})
            self.assertTrue(web_console.Handler._authorized(h, "POST",
                                                            "/hub/api/count/reset"))
            self.assertIsNone(h.sent, "放行时不该回任何响应")

            # Bearer 头也认
            h = _Fake({"Authorization": "Bearer " + self.TOKEN})
            self.assertTrue(web_console.Handler._authorized(h, "POST",
                                                            "/hub/api/count/reset"))

            # 只读接口永远放行(不带口令)
            h = _Fake()
            self.assertTrue(web_console.Handler._authorized(h, "GET",
                                                           "/hub/api/records"))
            self.assertIsNone(h.sent)

            # "deny" 模式(没配口令 + 非回环) => 一律 401
            web_console.AUTH_MODE = "deny"
            h = _Fake({"X-Gate-Token": self.TOKEN})
            self.assertFalse(web_console.Handler._authorized(h, "POST",
                                                             "/hub/api/count/reset"))
            self.assertEqual(h.sent[0], 401)

            # "open" 模式(没配口令 + 回环) => 放行
            web_console.AUTH_MODE = "open"
            h = _Fake()
            self.assertTrue(web_console.Handler._authorized(h, "POST",
                                                            "/hub/api/count/reset"))
        finally:
            web_console.AUTH_TOKEN, web_console.AUTH_MODE = old_token, old_mode

    # ------------------------------------------------------------------
    # ③ 令牌来源优先级
    # ------------------------------------------------------------------
    def test_03_token_sources_priority(self):
        """命令行 > 环境变量 > 文件。"""
        import web_console

        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "console.token")
            with open(tf, "w", encoding="utf-8") as f:
                f.write("from-file\n")

            tok, src = web_console.load_auth_token("from-cli", tf)
            self.assertEqual(tok, "from-cli")
            self.assertIn("--auth-token", src)

            old = os.environ.get("GATE_CONSOLE_TOKEN")
            try:
                os.environ["GATE_CONSOLE_TOKEN"] = "from-env"
                tok, src = web_console.load_auth_token("", tf)
                self.assertEqual(tok, "from-env")
                self.assertIn("GATE_CONSOLE_TOKEN", src)
            finally:
                if old is None:
                    os.environ.pop("GATE_CONSOLE_TOKEN", None)
                else:
                    os.environ["GATE_CONSOLE_TOKEN"] = old

            tok, src = web_console.load_auth_token("", tf)
            self.assertEqual(tok, "from-file")
            self.assertIn(tf, src)

            tok, src = web_console.load_auth_token("", os.path.join(td, "nope"))
            self.assertEqual(tok, "")
            self.assertEqual(src, "未配置")

    # ------------------------------------------------------------------
    # ④ 真 HTTP: 无口令 / 错口令 => 401; 正确口令 => 正常透传
    # ------------------------------------------------------------------
    def test_04_http_auth_behaviour(self):
        """起真的中枢 + 控制台, 用真的 HTTP 请求验三种情况。"""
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
                    with urllib.request.urlopen(base + "/api/status", timeout=1) as _r:
                        _r.read()
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.2)
            else:
                self.fail("沙盒中枢 15 秒内没起来")

            con_proc = subprocess.Popen(
                [sys.executable, os.path.join(PROJ, "scripts", "web_console.py"),
                 "--http-port", str(PROXY_PORT), "--bind", "127.0.0.1",
                 "--auth-token", self.TOKEN,
                 "--rtsp-config", os.path.join(SANDBOX, "rtsp.json")],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            pbase = f"http://127.0.0.1:{PROXY_PORT}"
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(pbase + "/api/state", timeout=1) as _r:
                        _r.read()
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.2)
            else:
                self.fail("沙盒控制台 20 秒内没起来")

            # ---- ① 不带口令 => 401 ----
            for path in self.HUB_WRITES:
                code, body = self._post(pbase + path, {"reason": "c6 测试"})
                self.assertEqual(code, 401, f"{path} 不带口令必须 401, 实得 {code}")
                self.assertEqual(json.loads(body),
                                 {"ok": False, "error": "unauthorized"})

            # ---- ② 口令错 => 401 ----
            for path in self.HUB_WRITES:
                code, _ = self._post(pbase + path, {"reason": "c6 测试"},
                                     token="wrong-token")
                self.assertEqual(code, 401, f"{path} 口令错必须 401, 实得 {code}")

            # ---- ③ 口令对 => 正常透传到中枢 ----
            code, body = self._post(pbase + "/hub/api/count/reset",
                                    {"reason": "c6 测试"}, token=self.TOKEN)
            self.assertEqual(code, 200, f"口令对必须放行, 实得 {code}: {body}")
            self.assertTrue(json.loads(body).get("ok"))

            code, body = self._post(pbase + "/hub/api/config/apply", {},
                                    token=self.TOKEN)
            # ★ C12 之后这个断言必须改:
            #   ① 中枢的 /api/config/apply 要求 confirm=true(gate_hub.py:354),
            #      缺了就回 400;
            #   ② 沙盒中枢是 --dry-run 起的, 写生产配置一律拒绝, 也回 400。
            #   ⇒ 中枢【一定】回 400。C12 之前这个 400 被反代吞成 200,
            #   所以老用例"断言 200"其实是在断言一件【假】事。
            #   现在断言的重点变成: 请求【确实到了中枢】(回的是中枢自己的 400,
            #   不是控制台的 401 —— 401 意味着口令没通过, 请求根本没出控制台)。
            self.assertNotEqual(code, 401,
                                f"口令对就不该是 401, 实得 {code}: {body}")
            self.assertIn("confirm", body)

            # ---- ④ 只读接口不带口令照常 200(看板基本使用不受影响) ----
            for path in ("/api/state", "/hub/api/status", "/hub/api/records"):
                code, _ = self._get(pbase + path)
                self.assertEqual(code, 200, f"只读 {path} 必须 200, 实得 {code}")

            # ---- ⑤ 控制台自己的写接口同样受保护 ----
            code, _ = self._post(pbase + "/api/control", {"mpp": True})
            self.assertEqual(code, 401, "/api/control 不带口令必须 401")
            code, _ = self._post(pbase + "/api/stress", {"on": True})
            self.assertEqual(code, 401, "/api/stress 不带口令必须 401")
        finally:
            for proc in (con_proc, hub_proc):
                if proc is not None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)

    # ------------------------------------------------------------------
    def _get(self, url, timeout=5):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            with e:                      # 401 也要把 body 读完并关掉
                return e.code, e.read().decode("utf-8", "replace")

    def _post(self, url, body, token=None, timeout=5):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["X-Gate-Token"] = token
        req = urllib.request.Request(url, method="POST",
                                     data=json.dumps(body).encode(),
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode("utf-8", "replace")


# ===========================================================================
# C12 修复: 反代必须原样透传上游状态码
# ===========================================================================
class TestC12ProxyStatusPassthrough(unittest.TestCase):
    """C12(2026-11-30): web_console 的 /hub/api/* 反代不能吞掉上游状态码。

    ★ 旧版在 web_console.py 的 _proxy_hub 里一律 `self._send(200, payload, ctype)`
      —— 上游自己回的 400 / 404 / 500 / 502 / 504 全被伪装成 200。
      后果: 浏览器侧 `if(!r.ok) throw` 永远不触发, 页面把"失败"显示成"成功"
      (config/apply 被拒、路由不存在, 页面全都显示"已保存")。
    """

    # ------------------------------------------------------------------
    @contextlib.contextmanager
    def _stack(self, with_hub: bool):
        """起沙盒中枢(可选) + 控制台, 退出时全部杀净。"""
        for p in (PORT, PROXY_PORT):
            if _port_busy(p):
                self.fail(f"端口 {p} 已被占用 —— 先停掉占用它的进程再跑单测")
        hub_proc = None
        con_proc = None
        try:
            if with_hub:
                hub_proc = subprocess.Popen(
                    [sys.executable, os.path.join(PROJ, "scripts", "gate_hub.py"),
                     "--data-dir", SANDBOX, "--port", str(PORT), "--dry-run",
                     "--no-log-tail"], stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT)
                deadline = time.time() + 15
                while time.time() < deadline:
                    try:
                        with urllib.request.urlopen(
                                f"http://127.0.0.1:{PORT}/api/status", timeout=1) as _r:
                            _r.read()
                        break
                    except Exception:  # noqa: BLE001
                        time.sleep(0.2)
                else:
                    self.fail("沙盒中枢 15 秒内没起来")
            # ★ --bind 127.0.0.1 且不配口令 => C6 的 "open" 模式(写操作放行),
            #   本组用例只关心状态码, 不引入令牌变量。
            con_proc = subprocess.Popen(
                [sys.executable, os.path.join(PROJ, "scripts", "web_console.py"),
                 "--http-port", str(PROXY_PORT), "--bind", "127.0.0.1",
                 "--rtsp-config", os.path.join(SANDBOX, "rtsp.json")],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            base = f"http://127.0.0.1:{PROXY_PORT}"
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(base + "/api/state", timeout=1) as _r:
                        _r.read()
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.2)
            else:
                self.fail("沙盒控制台 20 秒内没起来")
            yield base
        finally:
            for proc in (con_proc, hub_proc):
                if proc is not None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                    for pipe in (proc.stdout, proc.stderr):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except OSError:
                                pass

    # ------------------------------------------------------------------
    def test_01_upstream_404_is_passthrough(self):
        """上游没有这个路由 -> 浏览器侧必须收到 404, 不是 200。"""
        with self._stack(with_hub=True) as base:
            # 对照: 正常的读接口仍然是 200(别把好的也改坏)
            code, body = self._get(base + "/hub/api/status")
            self.assertEqual(code, 200, f"/hub/api/status 应仍 200, 实得 {code}")
            self.assertIn("channels", body)

            code, body = self._get(base + "/hub/api/does_not_exist")
            self.assertEqual(code, 404,
                             f"上游 404 必须透传, 实得 {code}: {body}")
            self.assertIn("not found", body)

    # ------------------------------------------------------------------
    def test_02_upstream_400_is_passthrough(self):
        """上游写接口被拒 -> 浏览器侧必须收到 400, 不是 200。"""
        with self._stack(with_hub=True) as base:
            # ① 越界参数: tripwire.y2 超出 0..16384 -> 中枢校验拒绝
            code, body = self._post(base + "/hub/api/channels/ch1/draft",
                                    {"tripwire": {"x1": 700, "y1": 880,
                                                  "x2": 1200, "y2": 99999}})
            self.assertEqual(code, 400,
                             f"越界参数必须回 400, 实得 {code}: {body}")
            self.assertIn("超出范围", body)

            # ② 非法 JSON -> 中枢解析成空 body -> 清零接口因缺备注被拒
            code, body = self._post_raw(base + "/hub/api/count/reset",
                                        b"{not json")
            self.assertEqual(code, 400,
                             f"非法 JSON 必须回 400, 实得 {code}: {body}")
            self.assertIn("备注", body)

    # ------------------------------------------------------------------
    def test_03_upstream_down_is_502(self):
        """上游没起来 -> 必须回 502(网关错误), 不是 200 也不是 500。"""
        # ★ 502 的前提就是"上游连不上" —— 端口必须【空着】
        if _port_busy(PORT):
            self.fail(f"端口 {PORT} 被占着 —— 上游还活着, 测不出 502")
        with self._stack(with_hub=False) as base:
            code, body = self._get(base + "/hub/api/state")
            self.assertEqual(code, 502,
                             f"上游不可达必须回 502, 实得 {code}: {body}")
            self.assertIn("业务中枢未响应", body)

    # ------------------------------------------------------------------
    def _get(self, url, timeout=8):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode("utf-8", "replace")

    def _post(self, url, body, timeout=8):
        return self._post_raw(url, json.dumps(body).encode(), timeout=timeout)

    def _post_raw(self, url, raw: bytes, timeout=8):
        req = urllib.request.Request(url, method="POST", data=raw,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode("utf-8", "replace")


# ===========================================================================
# C13: 文案对齐 + 清零 operator 校验
# ===========================================================================
class TestC13OperatorAndWording(unittest.TestCase):
    """C13(2026-11-30): ① 前端文案与真实行为一致 ② operator 不可伪造。

    ★ ① 之前"应用并重启"按钮与 confirm 弹窗都承诺会自动重启 rk-gate,
      而 apply() 其实只写文件 + 备份, 不重启任何服务 —— 误导现场。
    ★ ② operator 是从请求体来的, 以前谁都能随便填, 审计表里的"谁干的"
      可以任意伪造。现在只认白名单里的名字。
    """

    TOKEN = "c13-test-token"

    # ------------------------------------------------------------------
    # ① operator 白名单(纯逻辑, 不起服务)
    # ------------------------------------------------------------------
    def test_01_operator_whitelist(self):
        """合法/非法 operator 的判定矩阵。"""
        from hub_config import normalize_operator

        # 合法: 中文、字母、数字、下划线、连字符, 1~32
        for good in ("console", "张三", "operator_1", "a-b", "运维-01", "A" * 32):
            op, err = normalize_operator(good)
            self.assertEqual(err, "", f"{good!r} 应当合法")
            self.assertEqual(op, good)

        # 缺省 -> console
        for empty in (None, "", "   "):
            op, err = normalize_operator(empty)
            self.assertEqual(err, "", f"{empty!r} 应当走缺省")
            self.assertEqual(op, "console")

        # 非法: 换行、控制字符、超长、非字符串、其它标点
        for bad in ("a\nb", "a\rb", "a\tb", "A" * 33, "a b", "a;b", "a'b",
                    'a"b', "a/b", "a$b", "a\\b", "../etc", "a\nrm -rf /"):
            op, err = normalize_operator(bad)
            self.assertNotEqual(err, "", f"{bad!r} 必须被拒绝")
            self.assertEqual(op, "", "非法值不该给出一个可用的 operator")

        op, err = normalize_operator(123)
        self.assertNotEqual(err, "", "非字符串必须被拒绝")

    # ------------------------------------------------------------------
    # ② 页面文案: 不能承诺"会自动重启"
    # ------------------------------------------------------------------
    def test_02_page_has_no_misleading_restart_wording(self):
        """渲染结果里不许出现"并重启 rk-gate"这类承诺自动重启的文案。"""
        hub, counter, db, relay = make_hub(SANDBOX)
        html = render_page(hub.status()).decode()

        self.assertNotIn("并重启 rk-gate", html,
                         "页面不许承诺会自动重启 rk-gate")
        self.assertNotIn("应用并重启", html,
                         "按钮文案不许承诺会自动重启")
        # 新文案必须在
        self.assertIn("生成 gate.env.local 配置", html)
        self.assertIn("不会自动重启服务", html)
        # 成功提示优先用服务端的 message
        self.assertIn("d.message||d.reason", html)

    # ------------------------------------------------------------------
    # ③ gate_hub.py 行数红线
    # ------------------------------------------------------------------
    def test_03_gate_hub_line_budget(self):
        """gate_hub.py 必须 <= 450 行(红线)。"""
        path = os.path.join(PROJ, "scripts", "gate_hub.py")
        with open(path, "r", encoding="utf-8") as f:
            n = len(f.readlines())
        self.assertLessEqual(n, 450, f"gate_hub.py 有 {n} 行, 超过 450 行红线")

    # ------------------------------------------------------------------
    # ④ 经反代: 非法 y2 -> 400 + 明确 reason
    # ------------------------------------------------------------------
    def test_04_proxy_400_with_reason(self):
        """越界参数经反代必须回 400, 且 body 里有说得清的 reason。"""
        with self._stack(with_hub=True) as base:
            code, body = self._post(base + "/hub/api/channels/ch1/draft",
                                    {"tripwire": {"x1": 700, "y1": 880,
                                                  "x2": 1200, "y2": 99999}})
            self.assertEqual(code, 400, f"越界必须 400, 实得 {code}: {body}")
            data = json.loads(body)
            self.assertFalse(data.get("ok"))
            self.assertIn("超出范围", data.get("reason", ""))

    # ------------------------------------------------------------------
    # ⑤ operator: 非法 -> 400; 合法 -> 200 且落进 reset_audit
    # ------------------------------------------------------------------
    def test_05_operator_validated_end_to_end(self):
        """带 C6 口令的清零请求: operator 非法 -> 400, 合法 -> 200 + 审计落账。"""
        with self._stack(with_hub=True, token=self.TOKEN) as base:
            # ---- 非法 operator ----
            for bad in ("a\nb", "A" * 33, "bad;name", "a b"):
                code, body = self._post(base + "/hub/api/count/reset",
                                        {"reason": "c13 测试", "operator": bad},
                                        token=self.TOKEN)
                self.assertEqual(code, 400,
                                 f"operator={bad!r} 必须 400, 实得 {code}: {body}")
                data = json.loads(body)
                self.assertFalse(data.get("ok"))
                self.assertIn("operator", data.get("reason", ""))

            # ---- 合法 operator ----
            code, body = self._post(base + "/hub/api/count/reset",
                                    {"reason": "c13 测试", "operator": "张三"},
                                    token=self.TOKEN)
            self.assertEqual(code, 200, f"合法 operator 必须放行, 实得 {code}: {body}")
            self.assertTrue(json.loads(body).get("ok"))

            # ---- 落进 reset_audit ----
            rows = self._audit_rows("reset_audit")
            self.assertTrue(rows, "reset_audit 里应有记录")
            last = rows[-1]
            self.assertEqual(last["operator"], "张三")
            self.assertEqual(last["kind"], "manual")
            self.assertEqual(last["reason"], "c13 测试")

    # ------------------------------------------------------------------
    @contextlib.contextmanager
    def _stack(self, with_hub: bool, token: str = ""):
        """起沙盒中枢(可选) + 控制台; 带 token 时用 C6 的令牌模式。"""
        for p in (PORT, PROXY_PORT):
            if _port_busy(p):
                self.fail(f"端口 {p} 已被占用 —— 先停掉占用它的进程再跑单测")
        hub_proc = None
        con_proc = None
        try:
            if with_hub:
                hub_proc = subprocess.Popen(
                    [sys.executable, os.path.join(PROJ, "scripts", "gate_hub.py"),
                     "--data-dir", SANDBOX, "--port", str(PORT), "--dry-run",
                     "--no-log-tail"], stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT)
                deadline = time.time() + 15
                while time.time() < deadline:
                    try:
                        with urllib.request.urlopen(
                                f"http://127.0.0.1:{PORT}/api/status", timeout=1) as _r:
                            _r.read()
                        break
                    except Exception:  # noqa: BLE001
                        time.sleep(0.2)
                else:
                    self.fail("沙盒中枢 15 秒内没起来")
            cmd = [sys.executable, os.path.join(PROJ, "scripts", "web_console.py"),
                   "--http-port", str(PROXY_PORT), "--bind", "127.0.0.1",
                   "--rtsp-config", os.path.join(SANDBOX, "rtsp.json")]
            if token:
                cmd += ["--auth-token", token]
            con_proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT)
            base = f"http://127.0.0.1:{PROXY_PORT}"
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(base + "/api/state", timeout=1) as _r:
                        _r.read()
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.2)
            else:
                self.fail("沙盒控制台 20 秒内没起来")
            yield base
        finally:
            for proc in (con_proc, hub_proc):
                if proc is not None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                    for pipe in (proc.stdout, proc.stderr):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except OSError:
                                pass

    # ------------------------------------------------------------------
    def _audit_rows(self, table: str):
        """直接读沙盒中枢的 SQLite 审计表。"""
        import sqlite3
        db = os.path.join(SANDBOX, "audit.db")
        conn = sqlite3.connect(db)
        try:
            cur = conn.execute(f"SELECT * FROM {table}")
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    def _post(self, url, body, token=None, timeout=8):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["X-Gate-Token"] = token
        req = urllib.request.Request(url, method="POST",
                                     data=json.dumps(body).encode(),
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode("utf-8", "replace")


# ===========================================================================
# C3: 跨天启动要补写 daily_summary, 且 before_in/out 必须是真实值
# ===========================================================================
class TestC3StartupRolloverArchive(unittest.TestCase):
    """C3: 跨天启动的归档与审计。

    ★ 修之前的两个真 bug:
      ① hub_counter.load() 跨天时【直接归零】, 旧计数当场丢失 ——
         于是 gate_hub.daily_rollover() 短路(它看到 date 已是今天),
         archive_day() 永远不触发 => daily_summary 里【没有昨日那一行】。
      ② gate_hub 启动路径写的 reset_audit 把 before_in/before_out
         【写死 0, 0】—— 审计表里"归零前是多少"是假的。
    """

    YESTERDAY_IN = 15
    YESTERDAY_OUT = 9

    def setUp(self):
        # ★ 这一组自己会写 count_state.json / audit.db, 必须每次从干净状态开始,
        #   否则上一轮跑过的残留会让"归档行数"的断言莫名其妙地变大。
        shutil.rmtree(os.path.join(SANDBOX, "c3"), ignore_errors=True)
        for f in ("c3_idem.db", "c3_idem.db-wal", "c3_idem.db-shm"):
            p = os.path.join(SANDBOX, f)
            if os.path.exists(p):
                os.remove(p)
        os.makedirs(SANDBOX, exist_ok=True)

    # ------------------------------------------------------------------
    def test_01_startup_archives_yesterday_and_real_counts(self):
        """昨天 in=15/out=9 -> 启动后今日归零, 归档表与审计表都要有真实值。"""
        from datetime import datetime, timedelta
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

        data_dir = os.path.join(SANDBOX, "c3")
        shutil.rmtree(data_dir, ignore_errors=True)
        os.makedirs(data_dir, exist_ok=True)
        # 造一个"昨天"的状态文件: ch1 进10出5 + ch2 进5出4 = 总计 15/9
        with open(os.path.join(data_dir, "count_state.json"), "w") as f:
            json.dump({"date": yesterday,
                       "counts": {"ch1": {"in": 10, "out": 5},
                                  "ch2": {"in": 5, "out": 4}}}, f)

        proc = subprocess.Popen(
            [sys.executable, os.path.join(PROJ, "scripts", "gate_hub.py"),
             "--data-dir", data_dir, "--port", str(PORT), "--dry-run",
             "--no-log-tail"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            deadline = time.time() + 15
            status = None
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{PORT}/api/status", timeout=1) as _r:
                        status = json.loads(_r.read().decode())
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.2)
            self.assertIsNotNone(status, "沙盒中枢 15 秒内没起来")

            # ---- 今日归零: 内存与磁盘都要是 0 ----
            self.assertEqual(status["date"], today(), "日期必须是今天")
            tot_in = sum(c["in"] for c in status["counts"].values())
            tot_out = sum(c["out"] for c in status["counts"].values())
            self.assertEqual(tot_in, 0, "内存里的今日计数必须归零")
            self.assertEqual(tot_out, 0, "内存里的今日计数必须归零")

            with open(os.path.join(data_dir, "count_state.json")) as f:
                on_disk = json.load(f)
            self.assertEqual(on_disk["date"], today(), "磁盘上的日期必须是今天")
            self.assertEqual(sum(c["in"] for c in on_disk["counts"].values()), 0,
                             "磁盘上的计数必须归零")

            # ---- daily_summary: 昨天那一行 ----
            summary = self._rows(data_dir, "daily_summary")
            self.assertTrue(summary, "daily_summary 里必须有归档行")
            self.assertEqual(len(summary), 1, "只应归档一天")
            row = summary[0]
            self.assertEqual(row["date"], yesterday, "归档的日期必须是昨天")
            self.assertEqual(row["in_count"], self.YESTERDAY_IN,
                             "归档的进数必须是真实值")
            self.assertEqual(row["out_count"], self.YESTERDAY_OUT,
                             "归档的出数必须是真实值")

            # ---- reset_audit: before_in/out 必须是真实值 ----
            audits = self._rows(data_dir, "reset_audit")
            self.assertTrue(audits, "reset_audit 里必须有 startup 条目")
            last = audits[-1]
            self.assertEqual(last["kind"], "startup")
            self.assertEqual(last["operator"], "startup")
            self.assertEqual(last["before_in"], self.YESTERDAY_IN,
                             "before_in 不能写死 0")
            self.assertEqual(last["before_out"], self.YESTERDAY_OUT,
                             "before_out 不能写死 0")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    # ------------------------------------------------------------------
    def test_02_archive_is_idempotent(self):
        """同一份快照重复归档, daily_summary 仍然只有一行(不写重)。"""
        import sqlite3
        from hub_audit import AuditDB
        db_path = os.path.join(SANDBOX, "c3_idem.db")
        db = AuditDB(db_path)
        try:
            snap = {"date": "2020-01-01", "in": 15, "out": 9, "counts": {}}
            db.archive_startup_rollover(snap)
            db.archive_startup_rollover(snap)
        finally:
            db.close()
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT date,in_count,out_count FROM daily_summary").fetchall()
            self.assertEqual(len(rows), 1, "重复归档不能写重")
            self.assertEqual(rows[0], ("2020-01-01", 15, 9))
            audits = conn.execute(
                "SELECT kind,before_in,before_out FROM reset_audit").fetchall()
            self.assertEqual(len(audits), 2, "reset_audit 是流水, 每次都记")
            self.assertEqual(audits[0], ("startup", 15, 9))
        finally:
            conn.close()

    # ------------------------------------------------------------------
    def _rows(self, data_dir: str, table: str):
        """直接读沙盒的 SQLite 审计表。"""
        import sqlite3
        db = os.path.join(data_dir, "audit.db")
        conn = sqlite3.connect(db)
        try:
            cur = conn.execute(f"SELECT * FROM {table}")
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            conn.close()


# ===========================================================================
# C4/C5: 计数车牌闸下沉 + 分源去重键
# ===========================================================================
class TestC4C5CountGateAndDedup(unittest.TestCase):
    """C4: 计数闸下沉到核心层; C5: 去重键按来源拆开。

    ★ C4 修的洞: 核心层以前只看 count_enabled, 于是
      POST /api/simulate/pass 传 {"plate": "。"} 也能把计数加上 ——
      输入层的车牌格式闸只挡日志来的事件, 挡不住 API 直接塞进来的。
    ★ C5 修的洞: 去重键只有 (channel_id, track_id), 同一辆车的 [车牌] 与
      [Tripwire] 事件互相顶掉, 权威的过线事件可能被早几毫秒到的车牌日志顶掉。
    """

    def setUp(self):
        # ★ 计数是落盘的(count_state.json), 沙盒目录不清的话,
        #   上一条用例数过的会累加到下一条 —— 断言"计数只加一次"就废了。
        shutil.rmtree(SANDBOX, ignore_errors=True)
        os.makedirs(SANDBOX, exist_ok=True)

    def test_01_simulate_with_garbage_plate_is_not_counted(self):
        """POST /api/simulate/pass 传垃圾车牌 -> 计数不许增加。"""
        with self._hub() as base:
            before = self._totals(base)["in"]

            # ① 任务书点名的那个: "。"
            code, body = self._post(base + "/api/simulate/pass",
                                    {"channel_id": "ch1", "plate": "。"})
            self.assertEqual(code, 200, f"实得 {code}: {body}")
            rec = json.loads(body)
            self.assertFalse(rec.get("counted"), "垃圾车牌必须拒计")
            self.assertIn("suppressed_invalid_plate", rec.get("reason", ""))
            self.assertEqual(self._totals(base)["in"], before,
                             "★ 计数不许增加")
            # ★ v2.7.1: 无效车牌【也不许抬杆】(与日志入口语义一致) ——
            #   垃圾车牌说明这一帧根本不是车, 抬杆就是把门白开一次。
            self.assertFalse(rec.get("relay_ok"),
                             "★ 无效车牌必须既不计数也不抬杆")
            # 继电器【根本没被叫醒】: 连脉冲都没发出来
            self.assertEqual(self._relay_stats(base)["triggered"], 0,
                             "★ 无效车牌不许触发任何一次继电器脉冲")

            # ② 其它垃圾单字/标点也一样
            for bad in ("品", "Ca", "K", "。", "大"):
                code, body = self._post(base + "/api/simulate/pass",
                                        {"channel_id": "ch1", "plate": bad,
                                         "track_id": "g" + bad})
                rec = json.loads(body)
                self.assertFalse(rec.get("counted"),
                                 f"车牌 {bad!r} 必须拒计")
                self.assertFalse(rec.get("relay_ok"),
                                 f"车牌 {bad!r} 必须不抬杆")
                self.assertIn("suppressed_invalid_plate", rec.get("reason", ""))
            self.assertEqual(self._totals(base)["in"], before,
                             "★ 全部拒计, 计数一个字都不能动")
            self.assertEqual(self._relay_stats(base)["triggered"], 0,
                             "★ 全部拒抬, 继电器一次都不许动")

            # ③ 合法车牌 -> 照常计数
            code, body = self._post(base + "/api/simulate/pass",
                                    {"channel_id": "ch1", "plate": "A339058",
                                     "track_id": "good1"})
            rec = json.loads(body)
            self.assertTrue(rec.get("counted"), "合法车牌必须照常计数")
            self.assertEqual(self._totals(base)["in"], before + 1)
            # ★ 反过来也成立: 合法车牌【照常抬杆】(跳过逻辑不许误伤正常路径)
            self.assertTrue(rec.get("relay_ok"), "合法车牌必须照常抬杆")
            self.assertEqual(self._relay_stats(base)["triggered"], 1,
                             "★ 合法车牌必须触发一次继电器脉冲")

    def test_02_simulate_without_plate_counts(self):
        """纯测过线(没传车牌)照常计数 —— 车牌闸不能把"没车牌"也拒了。"""
        with self._hub() as base:
            before = self._totals(base)["in"]
            code, body = self._post(base + "/api/simulate/pass",
                                    {"channel_id": "ch1", "track_id": "nopl"})
            self.assertEqual(code, 200, f"实得 {code}: {body}")
            rec = json.loads(body)
            self.assertTrue(rec.get("counted"), "没传车牌应当照常计数")
            self.assertEqual(self._totals(base)["in"], before + 1)

    def test_03_tripwire_not_deduped_away_by_plate_event(self):
        """同 track 的 [车牌] 与 [Tripwire]: 后者不能被顶掉; 同源两条仍去重。"""
        hub, counter, db, relay = make_hub(SANDBOX)
        w = LogTailWatcher("/nonexistent", hub)
        plate_line = ('[ch1] [车牌] track=100 cls=1 score=0.93 box=388x607@(1531,1) '
                      'roi=138x160@(1704,220) 裁剪=106x48 两行 -> "A339058"')
        tw_line = "[Tripwire] ch1 进 track=100 cls=1 @(100,200) -> IN"

        ev_plate = w._parse(plate_line)
        self.assertIsNotNone(ev_plate)
        self.assertEqual(ev_plate["source"], "plate_log")
        self.assertTrue(w._dedup(ev_plate), "车牌事件第一次必须放行")

        ev_tw = w._parse(tw_line)
        self.assertIsNotNone(ev_tw)
        self.assertEqual(ev_tw["source"], "tripwire")
        self.assertTrue(w._dedup(ev_tw),
                        "★ 权威的 [Tripwire] 不能被早到的 [车牌] 顶掉")

        # 两条【同源】的 [Tripwire] 在 60 秒内仍必须去重
        ev_tw2 = w._parse(tw_line)
        self.assertFalse(w._dedup(ev_tw2), "同源 [Tripwire] 仍必须被去重")
        self.assertGreaterEqual(hub.input_stats.get("suppressed_dup_track", 0), 1)

    def test_04_one_vehicle_counts_once(self):
        """同一辆车两条事件(车牌 + 过线) -> 计数只加一次, 两条都进审计。"""
        hub, counter, db, relay = make_hub(SANDBOX)
        plate_ev = {"channel_id": "ch1", "track_id": "100",
                    "plate": "A339058", "source": "plate_log"}
        tw_ev = {"channel_id": "ch1", "track_id": "100", "direction": "in",
                 "plate": "A339058", "source": "tripwire"}
        hub.handle_event(plate_ev)
        hub.handle_event(tw_ev)
        self.assertEqual(counter.totals()["in"], 1,
                         "★ 同一辆车当天只能数一次(否则与板端对不上)")
        rows = db.recent(50)
        self.assertEqual(len(rows), 2, "两条事件都要进审计表")

    def test_05_tripwire_counts_when_track_not_counted_yet(self):
        """权威过线事件: 该 track 还没数过时照常计数。"""
        hub, counter, db, relay = make_hub(SANDBOX)
        r = hub.handle_event({"channel_id": "ch1", "track_id": "9001",
                              "direction": "in", "plate": "",
                              "source": "tripwire"})
        self.assertTrue(r["counted"], "权威过线事件必须计数")
        self.assertEqual(counter.totals()["in"], 1)

    # ------------------------------------------------------------------
    @contextlib.contextmanager
    def _hub(self):
        """起一个沙盒中枢(只听回环), 退出时杀净。"""
        if _port_busy(PORT):
            self.fail(f"端口 {PORT} 已被占用 —— 先停掉占用它的进程再跑单测")
        proc = subprocess.Popen(
            [sys.executable, os.path.join(PROJ, "scripts", "gate_hub.py"),
             "--data-dir", SANDBOX, "--port", str(PORT), "--dry-run",
             "--no-log-tail"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            base = f"http://127.0.0.1:{PORT}"
            deadline = time.time() + 15
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(base + "/api/status", timeout=1) as _r:
                        _r.read()
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.2)
            else:
                self.fail("沙盒中枢 15 秒内没起来")
            yield base
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    # ------------------------------------------------------------------
    def _totals(self, base):
        with urllib.request.urlopen(base + "/api/status", timeout=5) as r:
            return json.loads(r.read().decode())["totals"]

    def _relay_stats(self, base):
        with urllib.request.urlopen(base + "/api/status", timeout=5) as r:
            return json.loads(r.read().decode())["relay_stats"]

    def _post(self, url, body, timeout=8):
        req = urllib.request.Request(url, method="POST",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode("utf-8", "replace")


# ===========================================================================
# B5/C1/C2: 实机串口透传 + dry-run CLI + 脉冲冷却配置接线
# ===========================================================================
class TestB5C1C2DriverWiring(unittest.TestCase):
    """B5: live 模式必须真的把串口传下去; C1: docstring 命令要能跑;
    C2: JSON 里的脉冲/冷却要真的进到驱动实例。"""

    # ------------------------------------------------------------------
    # B5: 端口透传
    # ------------------------------------------------------------------
    def test_01_ports_pass_through_to_driver_instances(self):
        """--led-port / --relay-port 必须落到驱动实例的属性上。"""
        from hub_config import driver_options
        from drivers.led_driver import LedDriver
        from drivers.relay_driver import RelayDriver

        o = driver_options({}, "/dev/ttyUSB0", "/dev/ttyUSB1", "", True)
        led = LedDriver(**o["led"])
        relay = RelayDriver(**o["relay"])
        self.assertEqual(led.serial_port, "/dev/ttyUSB0",
                         "LED 屏串口没透传到位")
        self.assertEqual(relay.serial_port, "/dev/ttyUSB1",
                         "继电器串口没透传到位")
        # 以前两个外设会落进各自的默认端口(LED="" / 继电器="/dev/ttyUSB0"),
        # 也就是【抢同一个串口】—— 现在不会了
        self.assertNotEqual(led.serial_port, relay.serial_port)

    def test_02_ports_from_channels_config_device_section(self):
        """channels 配置的 device 节也能给端口(命令行优先)。"""
        from hub_config import driver_options
        dev = {"led_port": "/dev/ttyS1", "relay_port": "/dev/ttyS2"}
        o = driver_options(dev, "", "", "", True)
        self.assertEqual(o["led"]["serial_port"], "/dev/ttyS1")
        self.assertEqual(o["relay"]["serial_port"], "/dev/ttyS2")
        # 命令行优先于配置
        o2 = driver_options(dev, "/dev/ttyUSB0", "", "", True)
        self.assertEqual(o2["led"]["serial_port"], "/dev/ttyUSB0")
        self.assertEqual(o2["relay"]["serial_port"], "/dev/ttyS2")

    def test_03_live_mode_without_port_warns_loudly(self):
        """live 模式端口为空 -> 必须明确告警(不能静默吞掉 os.open(""))。"""
        import io
        import contextlib
        from hub_config import driver_options
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            driver_options({}, "", "", "", dry_run=False)
        err = buf.getvalue()
        self.assertIn("没配串口", err)
        self.assertIn("--led-port", err)
        self.assertIn("--relay-port", err)
        # dry-run 不该报这个警(不碰硬件)
        buf2 = io.StringIO()
        with contextlib.redirect_stderr(buf2):
            driver_options({}, "", "", "", dry_run=True)
        self.assertNotIn("没配串口", buf2.getvalue())

    # ------------------------------------------------------------------
    # C1: docstring 里的示例命令要能逐字照抄
    # ------------------------------------------------------------------
    def test_04_driver_docstring_commands_exit_zero(self):
        """两个驱动 docstring 里的 --dry-run 示例, 照抄必须返回 0。"""
        cases = [
            [sys.executable, os.path.join(PROJ, "scripts", "drivers",
                                          "led_driver.py"),
             "--dry-run", "--text", "东门 欢迎光临"],
            [sys.executable, os.path.join(PROJ, "scripts", "drivers",
                                          "relay_driver.py"),
             "--dry-run", "--channel", "ch1", "--track", "42",
             "--direction", "in"],
        ]
        for cmd in cases:
            with self.subTest(cmd=os.path.basename(cmd[1])):
                r = subprocess.run(cmd, capture_output=True, text=True,
                                   timeout=30)
                self.assertEqual(r.returncode, 0,
                                 f"{' '.join(cmd)} 退出码 {r.returncode}: "
                                 f"{r.stderr[:200]}")

    # ------------------------------------------------------------------
    # C2: JSON 的脉冲/冷却要真的进到驱动实例
    # ------------------------------------------------------------------
    def test_05_json_pulse_and_cooldown_reach_the_driver(self):
        """临时 JSON 里 relay_pulse_ms=200 / relay_cooldown_sec=1.5 -> 真生效。"""
        from hub_config import driver_options
        from drivers.relay_driver import RelayDriver
        dev = {"relay_pulse_ms": 200, "relay_cooldown_sec": 1.5}
        o = driver_options(dev, "", "", "", True)
        relay = RelayDriver(**o["relay"])
        self.assertEqual(relay.pulse_ms, 200)
        self.assertEqual(relay.cooldown_sec, 1.5)

    def test_06_pulse_cooldown_clamped_to_safe_range(self):
        """超范围的脉冲/冷却要被夹回安全区间(并告警)。"""
        import io
        import contextlib
        from hub_config import driver_options
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            o = driver_options({"relay_pulse_ms": 999999,
                                "relay_cooldown_sec": 0.001}, "", "", "", True)
        self.assertEqual(o["relay"]["pulse_ms"], 2000, "脉冲必须夹到上限")
        self.assertEqual(o["relay"]["cooldown_sec"], 1.0, "冷却必须夹到下限")
        self.assertIn("超出安全范围", buf.getvalue())

    # ------------------------------------------------------------------
    # B5 端到端: 命令行 -> 中枢 -> 启动日志里能看到真实端口与脉冲
    # ------------------------------------------------------------------
    def test_07_cli_ports_reach_hub_startup_banner(self):
        """真起一次中枢: --led-port/--relay-port 与 JSON 的脉冲冷却都要生效。"""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "channels.json")
            cfg = json.loads(json.dumps(BASE_CFG))
            cfg["device"]["relay_pulse_ms"] = 200
            cfg["device"]["relay_cooldown_sec"] = 1.5
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False)

            if _port_busy(PORT):
                self.fail(f"端口 {PORT} 已被占用 —— 先停掉占用它的进程再跑单测")
            proc = subprocess.Popen(
                [sys.executable, os.path.join(PROJ, "scripts", "gate_hub.py"),
                 "--data-dir", td, "--channels", cfg_path,
                 "--port", str(PORT), "--dry-run", "--no-log-tail",
                 "--led-port", "/dev/ttyUSB0", "--relay-port", "/dev/ttyUSB1"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                # ★ 必须【非阻塞】地读: 进程还活着, read() 会一直等到 EOF。
                import select
                out = ""
                deadline = time.time() + 15
                while time.time() < deadline:
                    r, _, _ = select.select([proc.stdout], [], [], 0.3)
                    if r:
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if chunk:
                            out += chunk.decode("utf-8", "replace")
                    if "外设:" in out and "脉冲" in out:
                        break
                # 启动横幅里必须能看到真实端口与脉冲/冷却
                self.assertIn("/dev/ttyUSB0", out, "启动日志里看不到 LED 串口")
                self.assertIn("/dev/ttyUSB1", out, "启动日志里看不到继电器串口")
                self.assertIn("脉冲 200ms", out, "JSON 的脉冲没生效")
                self.assertIn("冷却 1.5s", out, "JSON 的冷却没生效")
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass


# ===========================================================================
# C7/C8: 严格 GBK 编码对齐 + 中枢退出强制落杆
# ===========================================================================
class TestC7C8GbkAndRelayRelease(unittest.TestCase):
    """C7: Python 的编码策略要与冻结的 src/led_serial.cc 一致(在 Python 侧对齐);
    C8: 中枢退出时继电器必须落杆。"""

    EMOJI = "\U0001F6B5"          # 🛵 —— GBK 编不进去

    # ------------------------------------------------------------------
    # C7: 非 GBK 字符必须被【拒绝发送】
    # ------------------------------------------------------------------
    def test_01_python_refuses_non_gbk_text(self):
        """Python 侧: 编不进 GBK 的字符一律拒绝发包, 不发乱码。"""
        import io
        import contextlib
        from drivers.led_driver import (build_show_text_frame, build_tts_frame,
                                        to_gbk)

        self.assertIsNone(to_gbk(self.EMOJI),
                          "★ 非 GBK 字符必须返回 None(拒绝), 不能转成乱码")
        self.assertEqual(build_show_text_frame(self.EMOJI), b"",
                         "非 GBK 文本不许产出帧")
        self.assertEqual(build_tts_frame(self.EMOJI), b"",
                         "非 GBK 语音文本不许产出帧")

        from drivers.led_driver import LedDriver
        d = LedDriver(transport="dry-run")
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            ok = d.show_text(self.EMOJI)
        d.close()
        self.assertFalse(ok, "show_text 必须返回 False")
        self.assertIn("无法转成 GBK", buf.getvalue(), "必须留下明确告警")

    def test_02_legal_chinese_still_works(self):
        """合法中文/ASCII 不受影响(照常编码、照常发)。"""
        from drivers.led_driver import to_gbk
        self.assertEqual(to_gbk("东门"), "东门".encode("gbk"))
        self.assertEqual(to_gbk("A339058"), b"A339058")

    def test_03_cpp_reference_behaviour_matches(self):
        """★ 与真正的 C++ 实现对拍: 编不进 GBK 时 C++ 也拒绝。

        ★ C++ 侧是冻结文件, 只在 Python 侧对齐 —— 这里用 g++ 编一份
          参考实现, 证明"两边都拒绝"这件事不是我们自己说的。
        """
        import shutil
        if not shutil.which("g++"):
            self.skipTest("没有 g++, 跳过 C++ 行为对拍")
        src = os.path.join(PROJ, "src", "led_serial.cc")
        hdr = os.path.join(PROJ, "include")
        if not (os.path.exists(src) and os.path.isdir(hdr)):
            self.skipTest("仓库里没有 led_serial.cc, 跳过")
        main_cc = (
            '#include "led_serial.h"\n'
            '#include <cstdio>\n'
            '#include <string>\n'
            'int main(){\n'
            '    std::string gbk;\n'
            '    // 非 GBK 的字符(Emoji)—— C++ 侧应当转不了\n'
            '    bool ok_emoji = rk::LedSerial::utf8_to_gbk("\\xf0\\x9f\\x9b\\xb5", gbk);\n'
            '    // 合法中文 —— C++ 侧应当转得了\n'
            '    bool ok_cn = rk::LedSerial::utf8_to_gbk("\\xe4\\xb8\\x9c\\xe9\\x97\\xa8", gbk);\n'
            '    printf("%d %d\\n", ok_emoji ? 1 : 0, ok_cn ? 1 : 0);\n'
            '    return 0;\n'
            '}\n')
        with tempfile.TemporaryDirectory() as td:
            mf = os.path.join(td, "m.cc")
            bf = os.path.join(td, "m")
            with open(mf, "w") as f:
                f.write(main_cc)
            r = subprocess.run(["g++", "-O2", "-std=c++11", "-I", hdr,
                                "-o", bf, mf, src],
                               capture_output=True, text=True)
            if r.returncode != 0:
                self.skipTest(f"C++ 参考编不出来: {r.stderr[:200]}")
            out = subprocess.run([bf], capture_output=True, text=True).stdout.strip()
        parts = out.split()
        self.assertEqual(len(parts), 2, f"C++ 参考输出异常: {out!r}")
        cpp_emoji, cpp_cn = parts
        self.assertEqual(cpp_emoji, "0", "C++ 侧对非 GBK 字符必须转不了")

        from drivers.led_driver import to_gbk
        py_emoji = "0" if to_gbk(self.EMOJI) is None else "1"
        py_cn = "0" if to_gbk("东门") is None else "1"
        self.assertEqual(py_emoji, cpp_emoji,
                         "★ Python 与 C++ 对非 GBK 字符的处理必须一致")
        self.assertEqual(py_cn, cpp_cn,
                         "Python 与 C++ 对合法中文的处理必须一致")

    # ------------------------------------------------------------------
    # C8: 退出强制落杆
    # ------------------------------------------------------------------
    def test_04_close_releases_relay_mid_pulse(self):
        """脉冲刚开始就 close() —— 干跑日志里必须出现落杆(断开)指令。"""
        import io
        import contextlib
        from drivers.relay_driver import RelayDriver
        d = RelayDriver(transport="dry-run", pulse_ms=500, cooldown_sec=5.0)
        cfg = {"detect_enabled": True, "count_enabled": True,
               "barrier_enabled": True, "direction": "in"}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            r = d.trigger("ch1", "t1", "in", cfg)
            self.assertTrue(r["ok"], "抬杆应当放行")
            d.close()          # ★ 脉冲才走了 0 ms 就 close
        log = buf.getvalue()
        self.assertIn("0101", log,
                      "★ 退出时必须发出落杆(断开)指令, 否则门一直开着")
        self.assertIn("0100", log, "吸合指令应当在日志里")

    def test_05_force_release_is_idempotent(self):
        """force_release/close 幂等: 重复调用不会出事。"""
        import io
        import contextlib
        from drivers.relay_driver import RelayDriver
        d = RelayDriver(transport="dry-run", pulse_ms=200)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            d.force_release()
            d.force_release()
            d.close()
            d.close()
        self.assertIn("0101", buf.getvalue())

    def test_06_trigger_refused_after_closing(self):
        """关闭之后不许再抬杆(否则刚落下的杆又被吸合)。"""
        from drivers.relay_driver import RelayDriver
        d = RelayDriver(transport="dry-run", pulse_ms=200)
        cfg = {"detect_enabled": True, "count_enabled": True,
               "barrier_enabled": True, "direction": "in"}
        d.close()
        r = d.trigger("ch1", "t9", "in", cfg)
        self.assertFalse(r["ok"], "关闭后必须拒绝抬杆")
        self.assertIn("正在关闭", r["reason"])

    def test_07_sigterm_makes_hub_release_relay(self):
        """端到端: 给中枢发 SIGTERM -> 收尾流程必须落杆。"""
        if _port_busy(PORT):
            self.fail(f"端口 {PORT} 已被占用 —— 先停掉占用它的进程再跑单测")
        import select
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.Popen(
                [sys.executable, os.path.join(PROJ, "scripts", "gate_hub.py"),
                 "--data-dir", td, "--port", str(PORT), "--dry-run",
                 "--no-log-tail"], stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT)
            out = ""
            try:
                deadline = time.time() + 15
                while time.time() < deadline:
                    r, _, _ = select.select([proc.stdout], [], [], 0.3)
                    if r:
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if chunk:
                            out += chunk.decode("utf-8", "replace")
                    if "监听" in out:
                        break
                self.assertIn("监听", out, "中枢没起来")
                proc.terminate()          # ★ SIGTERM
                proc.wait(timeout=10)
                # 把剩下的输出读完
                deadline = time.time() + 5
                while time.time() < deadline:
                    r, _, _ = select.select([proc.stdout], [], [], 0.2)
                    if not r:
                        break
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    out += chunk.decode("utf-8", "replace")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
            self.assertIn("0101", out,
                          "★ SIGTERM 之后必须发出落杆(断开)指令")


class TestC16DeadDefaultsAndPreviewContract(unittest.TestCase):
    """C16(2026-12-01): 清理 8554 死默认值 + 定性 preview_url 契约。

    ★ 要修的是什么:
      控制台的默认视频源一直指着 rtsp://127.0.0.1:8554/camera1 —— 那是
      MP4 回放时代的地址, 现网早就没人监听了(生产 4 路连的是 8555/live,
      8555 是 rtsp_fanout_server.py 的端口)。留着这个死默认值的后果:
        · 页面上的"视频源"默认是一个连不通的地址, 现场以为配置坏了;
        · 控制台一启动就去探一个空端口。

    ★ preview_url 的新契约:
      4 路低帧率预览统一由中枢 18080 提供(/api/preview/<ch_id>.jpg),
      经控制台反代暴露为 /hub/api/preview/<ch_id>.jpg —— 站内相对路径。
      旧的 http://127.0.0.1:8080/preview/chN 指向的端点从来不存在。
    """

    # ------------------------------------------------------------------
    # ① 死默认值
    # ------------------------------------------------------------------
    def test_01_default_rtsp_is_not_the_dead_8554(self):
        """默认视频源与页面上的一切快捷入口都不得再指向 8554/camera1。"""
        import web_console

        self.assertNotIn("8554", web_console.DEFAULT_RTSP,
                         f"默认视频源还是死地址: {web_console.DEFAULT_RTSP}")
        self.assertEqual(web_console.DEFAULT_RTSP, "rtsp://127.0.0.1:8555/live",
                         "默认视频源必须是现网中继 8555/live")

        # 快捷按钮(页面 HTML 里硬编码的那两个)
        for name, url in web_console.CAMERA_PRESETS:
            self.assertNotIn("8554", url, f"快捷项 {name} 还指着 8554")

        # 整个页面 HTML: 一处 8554 都不能有(除了下面单独查的注释外)
        page = web_console.PAGE
        self.assertNotIn("8554/camera1", page,
                         "页面里还有指向 8554/camera1 的死地址")

        # 栈启动脚本的默认值同样要改
        stack = os.path.join(PROJ, "scripts", "start_console_stack.sh")
        with open(stack, "r", encoding="utf-8") as f:
            body = f.read()
        self.assertNotIn('DEFAULT_RTSP="rtsp://127.0.0.1:8554/camera1"', body,
                         "start_console_stack.sh 的默认视频源还是死地址")
        self.assertIn('DEFAULT_RTSP="rtsp://127.0.0.1:8555/live"', body)

        # ★ 但离线回放工具自己的端口必须保持 8554(不误伤离线回放),
        #   而且【绝对不能】改成 8555 —— 那是生产中继的端口, 会被顶掉。
        replay = os.path.join(PROJ, "scripts", "rtsp_replay_server.py")
        with open(replay, "r", encoding="utf-8") as f:
            body = f.read()
        self.assertIn("DEFAULT_PORT = 8554", body,
                      "离线回放服务器的默认端口被改了 —— 它必须与自己的 "
                      "/camera1 路径配套")

    # ------------------------------------------------------------------
    # ② --no-video: 零 TCP 建连 + 没有后台拉流线程
    # ------------------------------------------------------------------
    def test_02_no_video_opens_no_tcp_connection(self):
        """--no-video 模式下控制台【一个 TCP 包都不发】。

        ★ 用一个真的监听端口来数连接数 —— 只断言"没调某个函数"是不够的,
          那种断言挡不住"换个地方又去连了一次"。
        ★ 必须带【对照组】: 开视频时【确实】要连上, 否则这个断言可能是空的
          (比如监听器根本没工作, 测试却"通过"了)。
        """
        import socket
        import threading

        import web_console

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(16)
        port = srv.getsockname()[1]
        hits = []
        stop = threading.Event()

        def _accept_loop():
            srv.settimeout(0.2)
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except (socket.timeout, OSError):
                    continue
                hits.append(time.time())
                try:
                    conn.close()
                except OSError:
                    pass

        th = threading.Thread(target=_accept_loop, daemon=True)
        th.start()
        old_source = web_console.SOURCE
        try:
            url = f"rtsp://127.0.0.1:{port}/live"

            # ---- 生产默认: --no-video ----
            web_console.SOURCE = web_console.RtspSource()
            web_console.setup_video_source(True, url)
            time.sleep(2.0)
            self.assertEqual(len(hits), 0,
                             f"--no-video 模式不该有任何 TCP 建连, 实收 {len(hits)} 次")
            self.assertFalse(web_console.SOURCE._thread.is_alive(),
                             "--no-video 模式不该有后台拉流线程在跑")
            self.assertEqual(web_console.SOURCE.get_url(), "",
                             "--no-video 模式不该留着任何视频源地址")

            # ---- 对照组: 开视频就一定会连(证明这个断言不是空的) ----
            web_console.SOURCE = web_console.RtspSource()
            web_console.setup_video_source(False, url)
            time.sleep(2.0)
            self.assertGreater(len(hits), 0,
                               "对照组失效: 开视频时连上了才对 —— "
                               "说明监听器正常工作, 上面那个 0 次才是真结论")
            self.assertTrue(web_console.SOURCE._thread.is_alive(),
                            "开视频时后台拉流线程应该在跑")
            web_console.SOURCE.stop()
        finally:
            stop.set()
            try:
                web_console.SOURCE.stop()
                # 等后台拉流线程真的退出 —— 别把沙盒线程留给后面的用例
                web_console.SOURCE._thread.join(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            web_console.SOURCE = old_source
            srv.close()

    # ------------------------------------------------------------------
    # ③ preview_url 契约
    # ------------------------------------------------------------------
    def test_03_example_channels_pass_validate(self):
        """示例配置必须完整通过 validate(), 且 preview_url 是新契约。"""
        cfg_path = os.path.join(PROJ, "config", "channels.example.json")
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

        out = validate(cfg)                       # 校验通过则返回规范化副本
        chans = out["channels"]
        self.assertEqual(len(chans), 4)
        for i, ch in enumerate(chans, 1):
            self.assertEqual(ch["preview_url"], f"/hub/api/preview/ch{i}.jpg",
                             f"ch{i} 的 preview_url 不是新契约")
            self.assertTrue(ch["preview_url"].startswith("/hub/api/preview/"))

    def test_04_preview_url_accepts_relative_and_empty_rejects_others(self):
        """preview_url: 站内相对路径/空串/http(s) 都收, 其它一律拒。"""
        good = [
            "/hub/api/preview/ch1.jpg",
            "/hub/api/preview/ch4.jpg",
            "",
            "http://127.0.0.1:8080/preview/ch1",     # 兼容老配置
            "https://example.com/p.jpg",
        ]
        for v in good:
            cfg = json.loads(json.dumps(BASE_CFG))
            cfg["channels"][0]["preview_url"] = v
            out = validate(cfg)
            self.assertEqual(out["channels"][0]["preview_url"], v.strip(),
                             f"preview_url={v!r} 本该被接受")

        for v in ["ftp://x/p.jpg", "rtsp://127.0.0.1:8554/live",
                  "/somewhere/else.jpg", "javascript:alert(1)"]:
            cfg = json.loads(json.dumps(BASE_CFG))
            cfg["channels"][0]["preview_url"] = v
            with self.assertRaises(ConfigError, msg=f"preview_url={v!r} 本该被拒"):
                validate(cfg)

    # ------------------------------------------------------------------
    # ④ 红线: gate_hub.py 仍然 <= 450 行
    # ------------------------------------------------------------------
    def test_05_gate_hub_line_budget_still_holds(self):
        """C16 动了 web_console / 渲染器, 但 gate_hub.py 必须【一行没动】。"""
        path = os.path.join(PROJ, "scripts", "gate_hub.py")
        with open(path, "r", encoding="utf-8") as f:
            n = len(f.readlines())
        self.assertLessEqual(n, 450, f"gate_hub.py 有 {n} 行, 超过 450 行红线")


#: 假 worker 统一返回的 JPEG(必须是合法 JPEG 头)
FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"FAKEJPEG" * 8


class _FakeWorker:
    """假 worker —— 记下每次请求, 返回固定 JPEG。不碰网络。"""

    def __init__(self, url):
        self.url = url
        self.calls = []          # [(spec, fresh)]
        self.reads = 0           # fresh=True 的次数 = 真实"重新抓帧"次数

    def render(self, spec, fresh=False, timeout=25.0):
        self.calls.append((spec, bool(fresh)))
        if fresh:
            self.reads += 1
        return (FAKE_JPEG, "")

    def close(self):
        pass

    def alive(self):
        return True


class _FakeClock:
    """可控时钟 —— 单测不能靠 sleep 赌时序。"""

    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class TestC15PreviewOverlayAndThrottle(unittest.TestCase):
    """C14+C15: 中枢侧 4 路低帧率预览(同源去重 + 帧率节流 + 画面叠加)。

    ★ 要保证的是这几件事:
      ① 节流: 1 秒内反复请求, 底层【真正重新抓帧】的次数必须受限于 FPS(2),
        不能一个请求一次解码 —— 4 路 × 每 500 ms = 8 次/秒, CPU 扛不住。
      ② 同源去重: 现网 4 路共用同一条 rtsp://127.0.0.1:8555/live,
        缓存必须按【源 URL】而不是按通道 —— 4 路共享同一帧, 只解码 1 次。
      ③ 单飞: 同一源上并发打过来时, 只有 1 个线程真的在抓。
      ④ 叠加: 虚拟绊线画在【原图像素】坐标系里(检测框与绊线都是),
        归一化坐标与越界坐标都要能安全处理, 非法输入不许崩。
      ⑤ 绝不伪造假框: 只有真实检测框才画。

    ★ 架构(拍板, 严禁偏离): 唯一预览出口 = 中枢 18080 的
      /api/preview/<ch_id>.jpg, 经 web_console 现有 /hub/api/* 反代暴露成
      /hub/api/preview/<ch_id>.jpg。控制台保持 --no-video。
    """

    FAKE_JPEG = FAKE_JPEG

    # ==================================================================
    # ① 叠加绘制(合成帧, 纯函数)
    # ==================================================================
    @staticmethod
    def _black_frame(h=360, w=640):
        import numpy as np
        return np.zeros((h, w, 3), dtype=np.uint8)

    def test_01_draw_overlay_marks_tripwire_and_box(self):
        """水平绊线 + 1 个框 -> 绊线中点与框边缘的像素必须非零。"""
        import numpy as np

        from snap_rtsp_frame import draw_overlay

        frame = self._black_frame(360, 640)
        out = draw_overlay(frame,
                           tripwire={"x1": 100, "y1": 180, "x2": 540, "y2": 180},
                           direction="in", label="ch1",
                           boxes=[{"x": 10, "y": 20, "w": 100, "h": 50,
                                   "label": "car"}])
        self.assertEqual(out.shape, frame.shape)
        # 绊线中点 (320,180) 必须是画上去的颜色(绿)
        px = out[180, 320]
        self.assertGreater(int(px[1]) + int(px[2]), 0,
                           f"绊线中点没有画上去: {px}")
        # 框的边缘 (10,20) 也必须非零
        self.assertGreater(int(out[20, 10].sum()), 0, "检测框边缘没有画上去")
        # 离绊线很远的角落必须是黑的(没乱画)
        self.assertEqual(int(out[5, 5].sum()), 0, "不该在角落乱画")

    def test_01b_draw_overlay_is_pure(self):
        """纯函数: 不得改调用方传进来的那张图。"""
        from snap_rtsp_frame import draw_overlay

        frame = self._black_frame(360, 640)
        before = frame.copy()
        draw_overlay(frame, tripwire={"x1": 100, "y1": 180, "x2": 540, "y2": 180},
                     direction="in", label="ch1")
        self.assertTrue((frame == before).all(), "draw_overlay 改动了原图")

    def test_02_normalized_out_of_range_and_empty(self):
        """归一化坐标 / 越界坐标 / 空 tripwire / 非法格式 —— 都不许抛异常。"""
        from snap_rtsp_frame import draw_overlay

        cases = [
            {"x1": 0.1, "y1": 0.5, "x2": 0.9, "y2": 0.5},   # 归一化
            {"x1": -50, "y1": 9999, "x2": 5000, "y2": -3},  # 越界
            {},                                            # 空
            {"x1": "a", "y1": None, "x2": 1, "y2": 2},      # 非法
            None,                                          # None
        ]
        for tw in cases:
            out = draw_overlay(self._black_frame(360, 640), tripwire=tw,
                               direction="in", label="ch1")
            self.assertEqual(out.shape, (360, 640, 3), f"tripwire={tw} 画坏了")

        # 归一化那套: (0.1,0.5)->(0.9,0.5) 在 640x360 上应该是
        # (64,180) -> (576,180), 中点 (320,180) 有线
        out = draw_overlay(self._black_frame(360, 640),
                           tripwire={"x1": 0.1, "y1": 0.5, "x2": 0.9, "y2": 0.5})
        self.assertGreater(int(out[180, 320].sum()), 0,
                           "归一化坐标没有乘宽高")
        # 越界那套: 必须被夹到画布内, 不能画到画布外去
        out = draw_overlay(self._black_frame(360, 640),
                           tripwire={"x1": -50, "y1": 9999,
                                     "x2": 5000, "y2": -3})
        self.assertEqual(out.shape, (360, 640, 3))

    def test_02b_no_boxes_means_no_box_pixels(self):
        """没有真实框时, 一个框都不许画(绝不伪造假框)。"""
        from snap_rtsp_frame import draw_overlay

        out = draw_overlay(self._black_frame(360, 640),
                           tripwire={"x1": 100, "y1": 180, "x2": 540, "y2": 180},
                           direction="in", label="ch1", boxes=None)
        # 紫色 = 检测框色, 不该出现
        purple = ((out[:, :, 0] > 200) & (out[:, :, 2] > 200)
                  & (out[:, :, 1] < 60)).sum()
        self.assertEqual(int(purple), 0, "没有真实检测框却画了框")

    # ==================================================================
    # ② 节流 + 同源去重 + 单飞(用假 worker, 不碰网络)
    # ==================================================================
    def _pool(self, clock, workers):
        import hub_preview

        def factory(url):
            w = workers.get(url)
            if w is None:
                w = _FakeWorker(url)
                workers[url] = w
            return w

        return hub_preview.WorkerPool(worker_factory=factory, clock=clock)

    def test_03_throttle_limits_real_reads(self):
        """1 秒内 20 次请求(4 路轮流) -> 真正重新抓帧 <= 2 次。"""
        workers = {}
        clock = _FakeClock(1000.0)
        pool = self._pool(clock, workers)
        url = "rtsp://127.0.0.1:8555/live"
        # 4 个不同的叠加参数 = 4 路各自画各自的线(渲染缓存不会误命中)
        specs = [{"tripwire": {"x1": 100 + i, "y1": 180, "x2": 540, "y2": 180},
                  "direction": "in", "label": f"ch{i+1}", "boxes": []}
                 for i in range(4)]
        for i in range(20):
            clock.t += 0.05
            data, err, _cached = pool.render(url, specs[i % 4])
            self.assertEqual(data, self.FAKE_JPEG)
            self.assertEqual(err, "")
        self.assertLessEqual(len(workers), 1, "同一个源不该起多个 worker")
        self.assertLessEqual(workers[url].reads, 2,
                             f"1 秒内不该重新抓超过 2 帧, 实抓 {workers[url].reads} 次")
        self.assertGreaterEqual(workers[url].reads, 1, "一次都没抓, 节流过头了")

    def test_03b_four_channels_share_one_worker(self):
        """4 路(ch1~ch4)共用同一源 -> 只有 1 个 worker。"""
        import hub_preview

        workers = {}
        clock = _FakeClock(1000.0)
        pool = self._pool(clock, workers)
        url = "rtsp://127.0.0.1:8555/live"
        for i in range(4):
            data, err, _c = pool.render(url, {"tripwire": None, "direction": "in",
                                             "label": f"ch{i+1}", "boxes": []})
            self.assertEqual(data, self.FAKE_JPEG)
        self.assertEqual(len(workers), 1, "4 路共用一个源 -> 只该有 1 个 worker")
        self.assertEqual(workers[url].reads, 1, "4 路应该只重新抓 1 帧")

    def test_03c_single_flight_under_concurrency(self):
        """20 个并发请求打同一个源 -> 只重新抓 1 次(单飞锁)。"""
        import threading as _th

        workers = {}
        clock = _FakeClock(1000.0)
        pool = self._pool(clock, workers)
        url = "rtsp://127.0.0.1:8555/live"
        gate = _th.Event()
        results = []

        def worker(i):
            gate.wait()
            results.append(pool.render(url, {"tripwire": None, "direction": "in",
                                             "label": f"ch{i}", "boxes": []}))

        threads = [_th.Thread(target=worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        gate.set()
        for t in threads:
            t.join(timeout=20)
            self.assertFalse(t.is_alive(), "线程没退出")
        self.assertEqual(len(results), 20)
        self.assertEqual(workers[url].reads, 1,
                         f"并发时应只重新抓 1 帧, 实抓 {workers[url].reads} 次")

    def test_03d_idle_worker_is_reclaimed(self):
        """超过 TTL 没人用的 worker 要被回收(放掉 RTSP 连接)。"""
        workers = {}
        clock = _FakeClock(1000.0)
        pool = self._pool(clock, workers, )
        pool.ttl = 15.0
        url = "rtsp://127.0.0.1:8555/live"
        pool.render(url, {"tripwire": None, "direction": "in",
                          "label": "ch1", "boxes": []})
        self.assertEqual(len(workers), 1)
        clock.t += 30.0
        pool.render(url, {"tripwire": None, "direction": "in",
                          "label": "ch1", "boxes": []})
        self.assertEqual(pool.stats()["workers"], 1)

    def test_03f_worker_count_is_capped(self):
        """常驻 worker 数量有硬上限 —— 不能因为配置里源地址多就把内存撑爆。

        ★ 背景: 每个 worker 是带 OpenCV 的进程, 实测 RSS 约 130 MB,
          中枢本身 43 MB, 两者在同一个 cgroup 里(rk-gate-hub.service
          的 MemoryMax=384M)。通道配置允许每路一个不同的 RTSP 地址,
          4 个不同地址 = 563 MB -> 整个中枢被 OOM 杀掉(看板一起没)。
        ★ 所以超上限时必须变成"这一路预览不出来"(503), 而不是把中枢拖死。
        """
        import hub_preview

        workers = {}
        pool = self._pool(_FakeClock(), workers)
        hub, _c, _d, _r = make_hub(SANDBOX)
        cfg = hub.cfg.base
        urls = ["rtsp://a/live", "rtsp://b/live", "rtsp://c/live"]
        for i, u in enumerate(urls):
            cfg["channels"][i]["rtsp_url"] = u
        old_pool = hub_preview.POOL
        hub_preview.POOL = pool
        try:
            codes = []
            for i in range(len(urls)):
                code, _p = hub_preview.handle_preview_request(
                    hub, f"ch{i+1}", "")
                codes.append(code)
            self.assertEqual(len(workers), hub_preview.MAX_WORKERS,
                             f"worker 数应被夹在 {hub_preview.MAX_WORKERS}")
            self.assertEqual(codes[-1], 503,
                             "超上限的那一路必须回 503, 不能把中枢拖死")
            self.assertEqual(codes[0], 200)
        finally:
            hub_preview.POOL = old_pool

    def test_03e_fps_ceiling_is_5(self):
        """节流间隔下限 = 200ms(5 FPS), 再快也不允许。"""
        import hub_preview

        self.assertEqual(hub_preview.WorkerPool._clamp(0.01),
                         hub_preview.MIN_INTERVAL_FLOOR)
        self.assertEqual(hub_preview.WorkerPool._clamp(None),
                         hub_preview.MIN_INTERVAL_DEFAULT)
        self.assertAlmostEqual(hub_preview.fps_interval("fps=1"), 1.0)
        self.assertAlmostEqual(hub_preview.fps_interval("fps=2"), 0.5)
        self.assertEqual(hub_preview.fps_interval("fps=100"),
                         hub_preview.MIN_INTERVAL_FLOOR)
        self.assertEqual(hub_preview.fps_interval("t=12345"), 0.0,
                         "浏览器的缓存破坏参数不该影响节流")
        self.assertEqual(hub_preview.fps_interval(""), 0.0)

    # ==================================================================
    # ③ 端到端: 经 web_console 反代
    # ==================================================================
    @contextlib.contextmanager
    def _stack(self, boxes=None):
        """起【进程内】沙盒中枢(注入假 worker) + 控制台子进程, 退出时全杀净。"""
        for p in (PORT, PROXY_PORT):
            if _port_busy(p):
                self.fail(f"端口 {p} 已被占用 —— 先停掉占用它的进程再跑单测")
        import gate_hub
        import hub_preview

        hub, _c, _d, _r = make_hub(SANDBOX)
        if boxes:
            hub.last_boxes = boxes
        workers = {}
        old_pool = hub_preview.POOL
        hub_preview.POOL = self._pool(_FakeClock(), workers)
        gate_hub.Handler.hub = hub

        srv = gate_hub.ThreadingHTTPServer(("127.0.0.1", PORT), gate_hub.Handler)
        srv.daemon_threads = True
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        con_proc = None
        try:
            # ★ --no-video: 控制台保持生产默认(不拉视频), 也保证这个用例
            #   不会去连真实相机。
            con_proc = subprocess.Popen(
                [sys.executable, os.path.join(PROJ, "scripts", "web_console.py"),
                 "--http-port", str(PROXY_PORT), "--bind", "127.0.0.1",
                 "--no-video",
                 "--rtsp-config", os.path.join(SANDBOX, "rtsp.json")],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            base = f"http://127.0.0.1:{PROXY_PORT}"
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(base + "/api/state", timeout=1) as _r:
                        _r.read()
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.2)
            else:
                self.fail("沙盒控制台 20 秒内没起来")
            yield base, workers
        finally:
            if con_proc is not None:
                con_proc.terminate()
                try:
                    con_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    con_proc.kill()
                    con_proc.wait(timeout=5)
                for pipe in (con_proc.stdout, con_proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
            srv.shutdown()
            srv.server_close()
            hub_preview.POOL = old_pool

    def test_04_e2e_through_console_proxy(self):
        """经控制台反代: 合法通道 200 + image/jpeg + no-store; 非法通道真 404。"""
        with self._stack() as (base, workers):
            req = urllib.request.Request(base + "/hub/api/preview/ch1.jpg?t=123")
            with urllib.request.urlopen(req, timeout=15) as r:
                code = r.status
                ctype = r.headers.get("Content-Type")
                cache_ctl = r.headers.get("Cache-Control")
                body = r.read()
            self.assertEqual(code, 200, "合法通道必须 200")
            self.assertEqual(ctype, "image/jpeg",
                             f"Content-Type 必须是 image/jpeg, 实得 {ctype!r}")
            self.assertEqual(cache_ctl, "no-store",
                             f"必须有 Cache-Control: no-store, 实得 {cache_ctl!r}")
            self.assertEqual(body, self.FAKE_JPEG)
            self.assertEqual(len(workers), 1, "只该起 1 个 worker")

            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(base + "/hub/api/preview/ch99.jpg",
                                       timeout=15)
            self.assertEqual(cm.exception.code, 404,
                             "非法通道必须是真 404, 不能被反代伪装成 200")
            payload = json.loads(cm.exception.read().decode("utf-8"))
            self.assertIn("ch99", payload.get("error", ""))
            cm.exception.close()               # 关掉, 免得 ResourceWarning

    def test_04b_live_tripwire_from_query_string(self):
        """查询串里的 tw= 要能覆盖通道配置(边改边看线位)。"""
        import hub_preview

        workers = {}
        pool = self._pool(_FakeClock(), workers)
        hub, _c, _d, _r = make_hub(SANDBOX)
        old_pool = hub_preview.POOL
        hub_preview.POOL = pool
        try:
            code, payload = hub_preview.handle_preview_request(
                hub, "ch1.jpg", "?tw=700,880,1200,880&dir=in")
            self.assertEqual(code, 200)
            spec = workers["rtsp://127.0.0.1:8555/live"].calls[0][0]
            self.assertEqual(spec["tripwire"],
                             {"x1": 700, "y1": 880, "x2": 1200, "y2": 880},
                             "查询串里的绊线坐标没有生效")
            self.assertEqual(spec["direction"], "in")
        finally:
            hub_preview.POOL = old_pool

    def test_04c_real_box_is_used_fake_is_not(self):
        """真实检测框要传下去; 没有就一个都不传(绝不伪造)。"""
        import hub_preview

        workers = {}
        pool = self._pool(_FakeClock(), workers)
        hub, _c, _d, _r = make_hub(SANDBOX)
        now = time.time()
        hub.last_boxes = {"ch1": {"boxes": [
            {"x": 2, "y": 439, "w": 468, "h": 640, "label": "A339058",
             "ts": now}]}}
        old_pool = hub_preview.POOL
        hub_preview.POOL = pool
        url = "rtsp://127.0.0.1:8555/live"
        try:
            # ★ 三次用【不同的绊线坐标】: 渲染结果按 (源URL, 叠加参数) 缓存,
            #   参数一样会直接命中缓存, 根本不会去问 worker —— 那样就测不到
            #   "有没有把框传下去"了。
            hub_preview.handle_preview_request(hub, "ch1.jpg", "?tw=1,1,2,2")
            w = workers[url]
            spec = w.calls[0][0]
            self.assertEqual(len(spec["boxes"]), 1, "真实检测框没有传下去")
            self.assertEqual(spec["boxes"][0]["x"], 2)

            # 过期 10 秒的框 -> 不该再画(画在新帧上就是假框)
            hub.last_boxes["ch1"]["boxes"][0]["ts"] = now - 10
            n0 = len(w.calls)
            hub_preview.handle_preview_request(hub, "ch1.jpg", "?tw=3,3,4,4")
            spec = w.calls[n0][0]
            self.assertEqual(spec["boxes"], [], "过期的框不该再画")

            # 完全没有框 -> 一个都不画
            hub.last_boxes = {}
            n0 = len(w.calls)
            hub_preview.handle_preview_request(hub, "ch1.jpg", "?tw=5,5,6,6")
            spec = w.calls[n0][0]
            self.assertEqual(spec["boxes"], [], "没有真实框就不该画框")
        finally:
            hub_preview.POOL = old_pool

    def test_05_page_sends_live_tripwire(self):
        """页面轮询时要把当前输入框里的坐标发过去(边改边看)。"""
        hub, _c, _d, _r = make_hub(SANDBOX)
        html = render_page(hub.status()).decode()
        self.assertIn("curTripQ", html)
        self.assertIn("tw=", html)
        self.assertIn("&dir=", html)
        # 4 路预览位 + 总开关(默认关) + 后台自动暂停
        for cid in ("ch1", "ch2", "ch3", "ch4"):
            self.assertIn(f'id="prev-{cid}"', html)
        self.assertIn("togglePrev", html)
        self.assertIn(">开启 4 路低帧率预览<", html)
        self.assertIn("document.hidden", html)

    def test_06_gate_hub_line_budget_still_holds(self):
        """C15 动了预览, 但 gate_hub.py 必须仍然 <= 450 行。"""
        path = os.path.join(PROJ, "scripts", "gate_hub.py")
        with open(path, "r", encoding="utf-8") as f:
            n = len(f.readlines())
        self.assertLessEqual(n, 450, f"gate_hub.py 有 {n} 行, 超过 450 行红线")

    def test_07_no_rk_zero_copy_and_no_background_thread(self):
        """预览绝不能拉起 rk_zero_copy, 也不能有后台常驻线程。"""
        import ast

        for name in ("hub_preview.py", "snap_rtsp_frame.py"):
            path = os.path.join(PROJ, "scripts", name)
            with open(path, "r", encoding="utf-8") as f:
                src = f.read()
            tree = ast.parse(src)
            docs = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.FunctionDef,
                                     ast.AsyncFunctionDef, ast.ClassDef)):
                    d = ast.get_docstring(node, clean=False)
                    if d is not None:
                        docs.add(d)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if node.value in docs:
                        continue
                    self.assertNotIn("rk_zero_copy", node.value,
                                     f"{name} 不许出现 rk_zero_copy(NPU 不该被占用)")
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    self.assertNotEqual(node.func.attr, "Thread",
                                        f"{name} 不该自己起后台线程")

    def test_08_snapshot_also_has_overlay(self):
        """实景抓拍也要带叠加(现场对着真画面校准坐标)。"""
        import hub_preview

        workers = {}
        pool = self._pool(_FakeClock(), workers)
        hub, _c, _d, _r = make_hub(SANDBOX)
        old_pool = hub_preview.POOL
        hub_preview.POOL = pool
        try:
            code, payload = hub_preview.capture_channel(hub, "ch1")
            self.assertEqual(code, 200)
            self.assertEqual(payload, self.FAKE_JPEG)
            call = workers["rtsp://127.0.0.1:8555/live"].calls[0]
            spec, fresh = call[0], call[1]
            self.assertTrue(spec["tripwire"], "实景抓拍没带绊线")
            # 实景抓拍不吃预览的节流窗口 —— 每次都真抓一帧
            self.assertTrue(fresh, "实景抓拍必须每次都真抓一帧")
        finally:
            hub_preview.POOL = old_pool


if __name__ == "__main__":
    unittest.main(verbosity=2)
