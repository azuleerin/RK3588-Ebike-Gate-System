#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gate_hub.py —— Phase 2 最小化业务中枢(纯 Python 标准库)

职责(就这四件事, 别的一概不做):
  ① 4 路运行时配置管理(热生效: location / direction / count_enabled / barrier_enabled)
  ② 实时消费过线与车牌事件 -> 计数 + LED 上屏 + 抬杆联锁 + 审计
  ③ 计数原子持久化(count_state.json.tmp -> os.replace) + 每日零点清零 + 人工一键清零
  ④ Web 中控台: 4 路配置视图 + 手动清零 + 模拟过线

★ 事件来源三条(都在 hub_inputs.py 里):
  · /api/simulate/pass   —— 模拟过线(没有真实电动车画面时的闭环测试入口)
  · 日志尾部             —— rk_gate 的 rk-gate-error.log 里的 "[chN] [车牌] ..." 行
  · MQTT                 —— device/<sn>/message/up/tripwire 的计数快照(只对账)

★ 计数口径:
  进出方向由【通道配置的 direction】决定(in=进/out=出), 事件本身不带方向。
  板端 C++ 的计数快照只用来【对账与告警】, 默认不覆盖中枢自己的计数 ——
  覆盖会让"中枢可独立统计"这个前提失效。

★ 行数预算: 本文件 <= 450 行。视图在 hub_view.py, 外部输入适配器在 hub_inputs.py,
  外设在 drivers/ 下 —— 核心逻辑不跟外围关注点挤在一起。

用法:
    python3 scripts/gate_hub.py --data-dir /tmp/gate_hub_test --port 18080 --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(_HERE, "drivers"))

from drivers.led_driver import LedDriver, build_display, complete_plate  # noqa: E402
from drivers.relay_driver import RelayDriver  # noqa: E402
from hub_audit import AuditDB  # noqa: E402
from hub_inputs import LogTailWatcher, MqttWatcher  # noqa: E402
from hub_view import render_page  # noqa: E402

DEFAULT_DATA_DIR = "/home/seeed/rk-gate-hub"
DEFAULT_PORT = 18080
HOT_FIELDS = ("location", "direction", "count_enabled", "barrier_enabled")


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


# ===========================================================================
# 运行时配置
# ===========================================================================
class RuntimeConfig:
    """4 路运行时配置。

    ★ 热生效字段只有 HOT_FIELDS 这四个 —— location/direction/count_enabled/
      barrier_enabled。其余(rtsp_url/mode/detect_enabled/tripwire)属于
      "要重启 rk_gate 才生效"的字段, 界面上只读展示, 不提供修改。
    ★ 运行时修改落在 runtime_state.json, 覆盖 channels.json 的对应字段。
    """

    def __init__(self, base: dict, state_path: str):
        self.base = base
        self.state_path = state_path
        self.lock = threading.RLock()
        self.overrides = {}
        if os.path.exists(state_path):
            try:
                with open(state_path, "r", encoding="utf-8") as f:
                    self.overrides = json.load(f)
            except (OSError, ValueError):
                self.overrides = {}

    def channels(self) -> list:
        with self.lock:
            out = []
            for ch in self.base.get("channels", []):
                c = dict(ch)
                for k, v in self.overrides.get(c["id"], {}).items():
                    if k in HOT_FIELDS:
                        c[k] = v
                out.append(c)
            return out

    def get(self, cid: str):
        for c in self.channels():
            if c["id"] == cid:
                return c
        return None

    def device(self) -> dict:
        return self.base.get("device", {})

    def update(self, cid: str, fields: dict) -> tuple:
        """热更新。返回 (是否成功, 说明)。"""
        bad = [k for k in fields if k not in HOT_FIELDS]
        if bad:
            return False, f"不支持热修改的字段: {','.join(bad)}"
        if "direction" in fields and fields["direction"] not in ("in", "out"):
            return False, "direction 只能是 in/out"
        for k in ("count_enabled", "barrier_enabled"):
            if k in fields and not isinstance(fields[k], bool):
                return False, f"{k} 必须是 true/false"
        if "location" in fields:
            loc = fields["location"]
            if not isinstance(loc, str) or not loc.strip() or len(loc) > 32:
                return False, "location 必须是 1~32 字的非空字符串"
            if any(c in loc for c in "\n\r\"'\\"):
                return False, "location 含非法字符"
        with self.lock:
            self.overrides.setdefault(cid, {}).update(fields)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.overrides, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_path)
        return True, "ok"


# ===========================================================================
# 计数(原子持久化)
# ===========================================================================
class Counter:
    """今日进出计数。持久化: count_state.json.tmp -> os.replace -> count_state.json。

    ★ 为什么用 tmp + os.replace: os.replace 在同一文件系统内是【原子】的,
      崩溃/断电时要么是旧文件要么是新文件, 不会出现"写了一半的 JSON"。
    """

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        self.date = today()
        self.counts = {f"ch{i}": {"in": 0, "out": 0} for i in (1, 2, 3, 4)}
        # ★ 首次 load 的结果要留着给调用方: 跨天时 load() 会把计数归零并返回
        #   "rolled", 而【再调一次】就只会返回 "loaded" —— 那样"跨天启动"的
        #   reset_audit 条目就永远写不进去了(自查时发现的真 bug)。
        self.loaded_state = self.load()

    def load(self) -> str:
        """读回计数。返回 "loaded" / "fresh" / "rolled"(跨天已归零)。"""
        with self.lock:
            raw = {}
            if os.path.exists(self.path):
                try:
                    with open(self.path, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                except (OSError, ValueError):
                    raw = {}
            self.date = raw.get("date") or today()
            for cid in self.counts:
                c = raw.get("counts", {}).get(cid, {})
                self.counts[cid] = {"in": int(c.get("in", 0)), "out": int(c.get("out", 0))}
            if self.date != today():
                self.date = today()
                self.counts = {f"ch{i}": {"in": 0, "out": 0} for i in (1, 2, 3, 4)}
                self.save()
                return "rolled"
            return "loaded" if raw else "fresh"

    def save(self) -> None:
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"date": self.date, "counts": self.counts}, f,
                          ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())          # ★ 真落盘, 不只交给页缓存
            os.replace(tmp, self.path)

    def inc(self, cid: str, direction: str) -> int:
        """方向只认 in/out。

        ★ 为什么要卡: direction 可能来自【外部输入】(/api/simulate/pass 的 body)。
          放任未知值会往计数里写一个垃圾键, totals() 又看不到它 —— 计数就"丢了"。
        """
        if direction not in ("in", "out"):
            raise ValueError(f"未知方向: {direction!r}(只允许 in/out)")
        with self.lock:
            c = self.counts.setdefault(cid, {"in": 0, "out": 0})
            c[direction] = c.get(direction, 0) + 1
            self.save()
            return c[direction]

    def reset(self) -> None:
        with self.lock:
            self.date = today()
            self.counts = {f"ch{i}": {"in": 0, "out": 0} for i in (1, 2, 3, 4)}
            self.save()

    def snapshot(self) -> dict:
        with self.lock:
            return {"date": self.date, "counts": json.loads(json.dumps(self.counts))}

    def totals(self) -> dict:
        with self.lock:
            return {"in": sum(c["in"] for c in self.counts.values()),
                    "out": sum(c["out"] for c in self.counts.values())}


# ===========================================================================
class Hub:
    def __init__(self, cfg: RuntimeConfig, counter: Counter, db: AuditDB,
                 led: LedDriver, relay: RelayDriver):
        self.cfg = cfg
        self.counter = counter
        self.db = db
        self.led = led
        self.relay = relay
        self.lock = threading.RLock()
        self.last_led = ["", "", "", ""]
        self.last_relay = {"ts": "", "channel_id": "", "ok": False, "reason": ""}
        self.device_count = {"in": 0, "out": 0, "ts": ""}

    def handle_event(self, ev: dict) -> dict:
        """处理一个过线事件: 计数 -> LED 上屏 -> 抬杆联锁 -> 审计。"""
        cid = ev.get("channel_id", "")
        ch = self.cfg.get(cid)
        if ch is None:
            return {"ok": False, "reason": f"未知通道 {cid}"}
        # ★ 两个方向不是一个东西:
        #   ev_direction  —— 事件【声称】的方向, 只用于抬杆联锁的方向匹配判定;
        #   count_dir     —— 【通道配置】的方向, 计数用它。通道配置才是
        #                    "这个门是进还是出"的权威来源, 事件不能改写它。
        ev_direction = ev.get("direction") or ch.get("direction", "in")
        count_dir = ch.get("direction", "in")
        if count_dir not in ("in", "out"):
            count_dir = "in"
        track_id = ev.get("track_id", "")
        prefix = self.cfg.device().get("default_plate_prefix", "苏N")
        plate = complete_plate(ev.get("plate", ""), prefix)
        counted = False
        reason = ""
        if ch.get("count_enabled", True):
            self.counter.inc(cid, count_dir)
            counted = True
        else:
            reason = "count_enabled=false"

        lines = build_display(ch.get("location", cid), plate, count_dir,
                              self.counter.totals(), prefix)
        with self.lock:
            self.last_led = lines
        try:
            self.led.send_lines(*lines)
        except Exception as e:  # noqa: BLE001
            print(f"[hub] LED 上屏失败: {e}", file=sys.stderr)

        r = self.relay.trigger(cid, track_id, ev_direction, ch)
        with self.lock:
            self.last_relay = {"ts": now_iso(), "channel_id": cid,
                               "ok": r["ok"], "reason": r["reason"]}
        rec = {"ts": now_iso(), "channel_id": cid, "track_id": track_id,
               "direction": count_dir, "event_direction": ev_direction,
               "plate": plate,
               "location": ch.get("location", ""), "counted": counted,
               "relay_ok": r["ok"], "reason": r["reason"] or reason}
        self.db.add_pass(rec)
        return rec

    def reset_counts(self, reason: str, operator: str = "web") -> dict:
        """人工一键清零。必须带备注, 备注进 reset_audit。"""
        if not reason or not reason.strip():
            return {"ok": False, "reason": "必须带清零备注"}
        tot = self.counter.totals()
        self.db.add_reset("manual", reason.strip(), operator, tot["in"], tot["out"])
        self.counter.reset()
        return {"ok": True, "reason": "", "reset_at": now_iso()}

    def daily_rollover(self) -> bool:
        """跨天检查。返回是否发生了清零。"""
        with self.counter.lock:
            if self.counter.date == today():
                return False
            old_date = self.counter.date
            tot = self.counter.totals()
        self.db.archive_day(old_date, tot["in"], tot["out"])
        self.db.add_reset("daily", "每日零点自动清零", "scheduler",
                          tot["in"], tot["out"])
        self.counter.reset()
        print(f"[hub] 跨天清零: {old_date} -> {today()}", flush=True)
        return True

    def status(self) -> dict:
        return {"date": self.counter.snapshot()["date"],
                "counts": self.counter.snapshot()["counts"],
                "totals": self.counter.totals(),
                "device_count": dict(self.device_count),
                "last_led": list(self.last_led),
                "last_relay": dict(self.last_relay),
                "relay_stats": self.relay.stats(),
                "channels": self.cfg.channels(),
                "device": self.cfg.device()}


# ===========================================================================
# HTTP
# ===========================================================================
class Handler(BaseHTTPRequestHandler):
    hub = None          # 由 main() 注入

    def log_message(self, fmt, *a):        # 静音默认的 stderr 日志
        pass

    def _send(self, code: int, body: bytes, ctype="application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode())

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def do_GET(self):  # noqa: N802
        if self.path in ("/", "/index.html"):
            return self._send(200, render_page(self.hub.status()), "text/html")
        if self.path == "/api/status":
            return self._json(200, self.hub.status())
        if self.path == "/api/channels":
            return self._json(200, {"channels": self.hub.cfg.channels()})
        if self.path == "/api/events":
            return self._json(200, {"events": self.hub.db.recent(50)})
        return self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if self.path.startswith("/api/channels/"):
            cid = self.path.rsplit("/", 1)[-1]
            ok, msg = self.hub.cfg.update(cid, self._body())
            return self._json(200 if ok else 400, {"ok": ok, "reason": msg})
        if self.path == "/api/simulate/pass":
            ev = self._body()
            if not ev.get("channel_id"):
                return self._json(400, {"ok": False, "reason": "缺 channel_id"})
            return self._json(200, self.hub.handle_event(ev))
        if self.path == "/api/count/reset":
            b = self._body()
            r = self.hub.reset_counts(b.get("reason", ""), b.get("operator", "web"))
            return self._json(200 if r["ok"] else 400, r)
        return self._json(404, {"error": "not found"})


# ===========================================================================
def daily_scheduler(hub: Hub) -> None:
    """每日零点清零 + 跨天核对(每 20 秒看一次日期)。"""
    while True:
        time.sleep(20)
        try:
            hub.daily_rollover()
        except Exception as e:  # noqa: BLE001
            print(f"[hub] 定时清零异常: {e}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ap.add_argument("--channels", default="")
    ap.add_argument("--log", default="/var/log.hdd/rk-gate-error.log")
    ap.add_argument("--mqtt-host", default="")
    ap.add_argument("--mqtt-port", type=int, default=1883)
    ap.add_argument("--dry-run", action="store_true",
                    help="外设只打日志不发字节")
    ap.add_argument("--no-log-tail", action="store_true", help="不消费日志尾部")
    args = ap.parse_args()

    os.makedirs(args.data_dir, exist_ok=True)
    ch_path = args.channels or os.path.join(os.path.dirname(_HERE),
                                             "config", "channels.example.json")
    try:
        with open(ch_path, "r", encoding="utf-8") as f:
            base = json.load(f)
    except (OSError, ValueError) as e:
        print(f"[hub] 读不到通道配置 {ch_path}: {e}", file=sys.stderr)
        return 2

    cfg = RuntimeConfig(base, os.path.join(args.data_dir, "runtime_state.json"))
    counter = Counter(os.path.join(args.data_dir, "count_state.json"))
    db = AuditDB(os.path.join(args.data_dir, "audit.db"))
    if counter.loaded_state == "rolled":
        # 跨天启动: 计数已在 Counter.load() 里归零, 这里补一条审计
        db.add_reset("startup", "跨天启动, 计数归零", "startup", 0, 0)

    led = LedDriver(transport="dry-run" if args.dry_run else "rs485")
    relay = RelayDriver(transport="dry-run" if args.dry_run else "rs485")
    hub = Hub(cfg, counter, db, led, relay)
    Handler.hub = hub

    threading.Thread(target=daily_scheduler, args=(hub,), daemon=True).start()
    if not args.no_log_tail:
        LogTailWatcher(args.log, hub).start()
    if args.mqtt_host:
        sn = cfg.device().get("sn", "RK3588-GATE-01")
        MqttWatcher(args.mqtt_host, args.mqtt_port,
                    f"device/{sn}/message/up/tripwire", hub).start()

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.daemon_threads = True
    print(f"[hub] 监听 http://127.0.0.1:{args.port}/  数据目录 {args.data_dir} "
          f"外设={'dry-run' if args.dry_run else 'live'}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        led.close()
        relay.close()
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
