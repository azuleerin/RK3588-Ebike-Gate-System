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

from drivers.led_driver import (LedDriver, PLATE_UNKNOWN, build_display,  # noqa: E402
                                complete_plate)
from drivers.relay_driver import RelayDriver, install_exit_handler  # noqa: E402
from hub_audit import AuditDB  # noqa: E402
from hub_config import (DraftConfig, add_driver_args, default_error_log,  # noqa: E402
                       driver_options, normalize_operator)
from hub_counter import Counter, today  # noqa: E402
from hub_inputs import (LogTailWatcher, MqttWatcher,  # noqa: E402
                        REASON_INVALID_PLATE, count_gate)
from hub_preview import (capture_channel, handle_preview_request,  # noqa: E402
                         query_param)
from hub_view import render_page  # noqa: E402

DEFAULT_DATA_DIR = "/home/seeed/rk-gate-hub"
DEFAULT_PORT = 18080
# rk_gate 的外挂配置文件(仓库外)。★ --dry-run 模式下【绝不】写它。
DEFAULT_ENV_OUT = "/home/seeed/.config/rk-gate/gate.env.local"
HOT_FIELDS = ("location", "direction", "count_enabled", "barrier_enabled")


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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
class Hub:
    def __init__(self, cfg: RuntimeConfig, counter: Counter, db: AuditDB,
                 led: LedDriver, relay: RelayDriver, draft=None):
        self.cfg = cfg
        self.counter = counter
        self.db = db
        self.led = led
        self.relay = relay
        self.draft = draft if draft is not None else DraftConfig(
            cfg.base, os.path.join(os.path.dirname(cfg.state_path),
                                   "channels.draft.json"))
        self.env_out = DEFAULT_ENV_OUT
        self.dry_run = False
        self.lock = threading.RLock()
        self.last_led = ["", "", "", ""]
        self.last_relay = {"ts": "", "channel_id": "", "ok": False, "reason": ""}
        self.device_count = {"in": 0, "out": 0, "ts": ""}
        # 日志尾部的过滤统计(证明噪声被挡住了): 由 LogTailWatcher 写
        self.input_stats = {}
        # ★ C15: 每一路【真实】的检测框(由 LogTailWatcher 从生产日志里提取)
        self.last_boxes = {}

    def channels(self) -> list:
        """4 路配置(热生效字段 + 草稿字段 合并)。给页面用。"""
        hot = {c["id"]: c for c in self.cfg.channels()}
        if self.draft is not None:
            for c in self.draft.channels():
                h = hot.get(c["id"])
                if not h:
                    continue
                for k in ("rtsp_url", "detect_enabled", "tripwire"):
                    if k in c:
                        h[k] = c[k]
                h["draft"] = bool(c.get("_draft"))
        return [hot[k] for k in sorted(hot)]

    def handle_event(self, ev: dict) -> dict:
        """处理一个过线事件: 计数 -> LED 上屏 -> 抬杆联锁 -> 审计。"""
        cid = ev.get("channel_id", "")
        ch = self.cfg.get(cid)
        if ch is None:
            return {"ok": False, "reason": f"未知通道 {cid}"}
        # ★ 两个方向不是一个东西: ev_direction 是事件【声称】的方向, 只用于抬杆
        #   联锁的方向匹配判定; count_dir 是【通道配置】的方向, 计数用它(权威来源)。
        ev_direction = ev.get("direction") or ch.get("direction", "in")
        count_dir = ch.get("direction", "in")
        if count_dir not in ("in", "out"):
            count_dir = "in"
        track_id = ev.get("track_id", "")
        prefix = self.cfg.device().get("default_plate_prefix", "苏N")
        # ★ 严格车牌: 合法才补前缀, 不合法就是"未识别"(绝不上屏 "苏N。")
        plate = complete_plate(ev.get("plate", ""), prefix)
        # ★ C4: 计数闸统一到 count_gate —— 通道开关 / 车牌合法性 / 事件来源一处判
        ok, reason = count_gate(ch, ev)
        counted = ok and self.counter.inc(cid, count_dir, str(track_id)) > 0
        if ok and not counted:
            reason = "该 track 今天已计过数"

        lines = build_display(ch.get("location", cid), plate, count_dir,
                              self.counter.totals(), prefix)
        with self.lock:
            self.last_led = lines
        try:
            self.led.send_lines(*lines)
        except Exception as e:  # noqa: BLE001
            print(f"[hub] LED 上屏失败: {e}", file=sys.stderr)

        # ★ v2.7.1: 无效车牌 -> 【既不计数也不抬杆】(与日志入口语义一致)。
        #   垃圾车牌("。" 这类)说明这一帧根本不是车, 抬杆就是把门白开一次;
        #   日志入口本来也不会为噪声抬杆(噪声连事件都产生不了), 模拟入口
        #   以前却会 —— 现在两边一致。
        if reason == REASON_INVALID_PLATE:
            r = {"ok": False, "reason": reason, "pulse_ms": 0}
        else:
            r = self.relay.trigger(cid, track_id, ev_direction, ch)
        with self.lock:
            self.last_relay = {"ts": now_iso(), "channel_id": cid,
                               "ok": r["ok"], "reason": r["reason"]}
        rec = {"ts": now_iso(), "channel_id": cid, "track_id": track_id,
               "direction": count_dir, "event_direction": ev_direction,
               "plate": plate or PLATE_UNKNOWN,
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
                "channels": self.channels(),
                "input_stats": dict(self.input_stats),
                "draft_pending": (self.draft.pending() if self.draft else []),
                "device": self.cfg.device()}


# ===========================================================================
# HTTP
# ===========================================================================
class Handler(BaseHTTPRequestHandler):
    hub = None          # 由 main() 注入

    def log_message(self, fmt, *a):        # 静音默认的 stderr 日志
        pass

    def _send(self, code: int, body: bytes, ctype="application/json",
              extra: tuple = ()) -> None:
        self.send_response(code)
        # ★ 图片不带 charset(JPEG 挂 charset 是不对的); 其余照旧
        self.send_header("Content-Type",
                         ctype if ctype.startswith("image/") else ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra:                  # ★ C14: Cache-Control 等附加头
            self.send_header(k, v)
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
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        if path in ("/", "/index.html"):
            return self._send(200, render_page(self.hub.status()), "text/html")
        if path == "/api/status":
            return self._json(200, self.hub.status())
        if path == "/api/channels":
            return self._json(200, {"channels": self.hub.channels()})
        if path in ("/api/records", "/api/events"):
            # ★ /api/records 是正名; /api/events 留作旧名兼容。
            #   页面之前请求的是 "/api/events"(绝对路径) -> 经控制台反代后
            #   打到控制台自己身上 -> 404 {"error": "not found"}。
            #   现在页面按 location.pathname 现算基址, 且这里两个名字都给。
            return self._json(200, {"records": self.hub.db.recent(50)})
        if path == "/api/snapshot.jpg":
            return self._snapshot()
        if path.startswith("/api/preview/"):
            return self._preview(path[len("/api/preview/"):])
        return self._json(404, {"error": "not found"})

    def _snapshot(self):
        """按需抓 1 帧实景 JPEG(只抓一帧, 不常驻拉流)。实现见 hub_preview.py。"""
        code, payload = capture_channel(self.hub, query_param(self.path, "ch"))
        if code == 200:
            return self._send(200, payload, "image/jpeg")
        return self._json(code, payload)

    def _preview(self, rest: str):
        """C14: 4 路低帧率预览(同源去重 + 帧率节流)。实现见 hub_preview.py。"""
        code, payload = handle_preview_request(self.hub, rest, self.path)
        if code == 200:
            return self._send(200, payload, "image/jpeg",
                              (("Cache-Control", "no-store"),))
        return self._json(code, payload)

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path.endswith("/draft") and path.startswith("/api/channels/"):
            cid = path[len("/api/channels/"):-len("/draft")]
            ok, msg = self.hub.draft.update(cid, self._body())
            return self._json(200 if ok else 400,
                              {"ok": ok, "reason": msg, "message": msg})
        if path.startswith("/api/channels/"):
            cid = path.rsplit("/", 1)[-1]
            ok, msg = self.hub.cfg.update(cid, self._body())
            return self._json(200 if ok else 400, {"ok": ok, "reason": msg})
        if path == "/api/config/apply":
            b = self._body()
            if not b.get("confirm"):
                return self._json(400, {"ok": False,
                                        "reason": "需要 confirm=true 才允许写生产配置"})
            ok, msg = self.hub.draft.apply(self.hub.env_out, self.hub.dry_run)
            return self._json(200 if ok else 400,
                              {"ok": ok, "reason": msg, "message": msg})
        if path == "/api/simulate/pass":
            ev = self._body()
            if not ev.get("channel_id"):
                return self._json(400, {"ok": False, "reason": "缺 channel_id"})
            return self._json(200, self.hub.handle_event(ev))
        if path == "/api/count/reset":
            b = self._body()
            op, oerr = normalize_operator(b.get("operator"))
            r = ({"ok": False, "reason": oerr} if oerr
                 else self.hub.reset_counts(b.get("reason", ""), op))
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
    ap.add_argument("--log", default="", help="日志尾部来源(默认 GATE_LOG_DIR/rk-gate-error.log)")
    ap.add_argument("--mqtt-host", default="")
    ap.add_argument("--mqtt-port", type=int, default=1883)
    ap.add_argument("--dry-run", action="store_true", help="外设只打日志不发字节")
    ap.add_argument("--no-log-tail", action="store_true", help="不消费日志尾部")
    ap.add_argument("--env-out", default=DEFAULT_ENV_OUT, help="apply 时写哪个外挂配置(仓库外)")
    # ★ B5: 外设端口 —— 命令行优先, 其次取 channels 配置 device 节
    add_driver_args(ap)
    args = ap.parse_args()

    os.makedirs(args.data_dir, exist_ok=True)
    ch_path = args.channels or os.path.join(os.path.dirname(_HERE), "config", "channels.example.json")
    try:
        with open(ch_path, "r", encoding="utf-8") as f:
            base = json.load(f)
    except (OSError, ValueError) as e:
        print(f"[hub] 读不到通道配置 {ch_path}: {e}", file=sys.stderr)
        return 2

    cfg = RuntimeConfig(base, os.path.join(args.data_dir, "runtime_state.json"))
    counter = Counter(os.path.join(args.data_dir, "count_state.json"))
    db = AuditDB(os.path.join(args.data_dir, "audit.db"))
    draft = DraftConfig(base, os.path.join(args.data_dir, "channels.draft.json"))
    if counter.loaded_state == "rolled":
        # 跨天启动: 补写 daily_summary(昨日那一行) 与 reset_audit —— 用归零前的真实计数
        db.archive_startup_rollover(counter.rolled_snapshot or {})

    # ★ B5/C2: 外设参数(串口/脉冲/冷却)由 hub_config 统一算好再注入
    dopts = driver_options(cfg.device(), args.led_port, args.relay_port, args.led_tcp, args.dry_run)
    led = LedDriver(**dopts["led"])
    relay = RelayDriver(**dopts["relay"])
    hub = Hub(cfg, counter, db, led, relay, draft)
    hub.env_out = args.env_out
    hub.dry_run = bool(args.dry_run)
    Handler.hub = hub

    threading.Thread(target=daily_scheduler, args=(hub,), daemon=True).start()
    if not args.no_log_tail:
        log_path = args.log or default_error_log(os.path.dirname(_HERE))
        LogTailWatcher(log_path, hub).start()
        print(f"[hub] 日志尾部来源: {log_path}", flush=True)
    if args.mqtt_host:
        sn = cfg.device().get("sn", "RK3588-GATE-01")
        MqttWatcher(args.mqtt_host, args.mqtt_port, f"device/{sn}/message/up/tripwire", hub).start()

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.daemon_threads = True
    print(f"[hub] 监听 http://127.0.0.1:{args.port}/  数据目录 {args.data_dir} "
          f"外设={'dry-run' if args.dry_run else 'live'}", flush=True)
    # ★ C8: SIGTERM 也要走 finally, 否则进程直接死掉, 吸合的继电器留在闭合态
    install_exit_handler()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        relay.close()          # ★ 先落杆(force_release), 再关屏
        led.close()
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
