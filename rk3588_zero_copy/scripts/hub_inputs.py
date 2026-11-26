#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hub_inputs.py —— 业务中枢的外部事件输入适配器

★ 从 gate_hub.py 拆出来, 理由同 hub_view.py: 让中枢核心守住 450 行以内。
  这里放的是"从外部世界拿事件"的两条通道, 与计数/审计核心无关。

两条通道:
  ① LogTailWatcher —— 消费 rk_gate 的 rk-gate-error.log 里的车牌行
     "[chN] [车牌] track=NN ... -> "车牌""
  ② MqttWatcher    —— 订阅 device/<sn>/message/up/tripwire, 收板端计数快照
     (载荷格式见 rk3588_zero_copy/src/rk_base/tripwire.cc:431 的 build_json)
     ★ 只做【对账与告警】, 不覆盖中枢自己的计数。

★ MQTT 用最原始的 MQTT 3.1.1 over TCP 实现(CONNECT/SUBSCRIBE/PUBLISH 解析),
  零第三方依赖 —— 板上不一定装了 paho。
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time

PLATE_RE = re.compile(r"\[(ch[0-9])\]\s*\[车牌\]\s*track=(\d+).*?->\s*\"([^\"]*)\"")


class LogTailWatcher(threading.Thread):
    """日志尾部事件输入。"""

    def __init__(self, path: str, hub):
        super().__init__(daemon=True)
        self.path = path
        self.hub = hub
        self.stop_evt = threading.Event()
        self.pos = 0

    def stop(self) -> None:
        self.stop_evt.set()

    def run(self):
        while not self.stop_evt.is_set():
            try:
                self._poll()
            except Exception as e:  # noqa: BLE001
                print(f"[hub] 日志监听异常: {e}", file=sys.stderr)
            time.sleep(1.0)

    def _poll(self) -> None:
        if not os.path.exists(self.path):
            time.sleep(2)
            return
        size = os.path.getsize(self.path)
        if size < self.pos:               # 被轮转/截断 -> 从头再来
            self.pos = 0
        if size <= self.pos:
            return
        with open(self.path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(self.pos)
            chunk = f.read()
            self.pos = f.tell()
        for line in chunk.splitlines():
            m = PLATE_RE.search(line)
            if m and m.group(3).strip():
                self.hub.handle_event({"channel_id": m.group(1),
                                       "track_id": m.group(2),
                                       "plate": m.group(3)})


class MqttWatcher(threading.Thread):
    """MQTT 计数快照订阅(只对账, 不改中枢计数)。"""

    def __init__(self, host: str, port: int, topic: str, hub):
        super().__init__(daemon=True)
        self.host, self.port, self.topic, self.hub = host, port, topic, hub
        self.stop_evt = threading.Event()

    def stop(self) -> None:
        self.stop_evt.set()

    def run(self):
        while not self.stop_evt.is_set():
            try:
                self._session()
            except Exception:  # noqa: BLE001
                time.sleep(5)

    def _session(self):
        s = socket.create_connection((self.host, self.port), timeout=5)
        s.settimeout(5)
        cid = f"gate-hub-{os.getpid()}"
        s.sendall((f"CONNECT {cid} MQTT_3.1.1 MQTT/3.1.1\x00"
                   "\x04\x02\x00<\x00\x04MQTT\x02\x00<\x00\x02\x00\x00").encode())
        s.recv(256)
        t = self.topic.encode()
        s.sendall(b"\x82" + (len(t) + 2).to_bytes(2, "big") + b"\x00\x01" + t)
        buf = b""
        while not self.stop_evt.is_set():
            try:
                chunk = s.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            buf += chunk
            while len(buf) >= 2:
                ln = int.from_bytes(buf[1:3], "big")
                if len(buf) < 2 + ln:
                    break
                pkt = buf[2:2 + ln]
                buf = buf[2 + ln:]
                if len(pkt) < 4 or (pkt[0] >> 4) != 3:      # 只认 PUBLISH
                    continue
                tl = int.from_bytes(pkt[2:4], "big")
                self._on_payload(pkt[4 + tl:].decode("utf-8", "replace"))
        s.close()

    def _on_payload(self, payload: str) -> None:
        try:
            d = json.loads(payload)
        except ValueError:
            return
        if d.get("type") != "tripwire":
            return
        self.hub.device_count = {"in": int(d.get("in", 0)),
                                 "out": int(d.get("out", 0)),
                                 "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
        tot = self.hub.counter.totals()
        if tot["in"] != self.hub.device_count["in"] or \
                tot["out"] != self.hub.device_count["out"]:
            print(f"[hub] 计数对账差异: 中枢 in={tot['in']} out={tot['out']} / "
                  f"板端 in={self.hub.device_count['in']} "
                  f"out={self.hub.device_count['out']}", file=sys.stderr, flush=True)
