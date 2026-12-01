#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hub_inputs.py —— 业务中枢的外部事件输入适配器

★ 从 gate_hub.py 拆出来, 理由同 hub_view.py: 让中枢核心守住 450 行以内。
  这里放的是"从外部世界拿事件"的两条通道, 与计数/审计核心无关。

两条通道:
  ① LogTailWatcher —— 消费 rk_gate 的 rk-gate-error.log 里的两类行
     a) 过线事件 "[Tripwire] ch1 进 track=12 cls=1 @(x,y) -> IN"
        (格式见 src/rk_base/tripwire.cc:324)
     b) 车牌事件 "[ch1] [车牌] track=12 cls=1 score=0.00 ... -> "A339058""
        (格式见 src/gate_main.cc:1363)
  ② MqttWatcher    —— 订阅 device/<sn>/message/up/tripwire, 收板端计数快照
     (载荷格式见 src/rk_base/tripwire.cc:431 的 build_json)
     ★ 只做【对账与告警】, 不覆盖中枢自己的计数。

★★★ 计数口径(2026-11-27 现场实测打出来的硬规矩) ★★★
  rk_gate 的 [车牌] 行是【每帧都可能打】的, 绝大多数是背景噪声被 OCR
  认成了字。2026-11-27 在生产日志里实测到 168 条 [车牌] 行, 长这样:
      [ch1] [车牌] track=1288 ... score=0.00 ... -> "。"
      [ch3] [车牌] track=1222 ... score=0.34 ... -> "大"
      [ch1] [车牌] track=1296 ... score=0.00 ... -> "aaar"
  老逻辑"见到非空就当一次过线" -> 今日计数被噪声顶到几百, 屏幕上还会冒出
  "苏N。" 这种内容。
  ⇒ 所以【日志尾部这一路】只有满足下面之一才算一次真事件:
      ① 是 [Tripwire] 过线行(板端真的判定了过线); 或
      ② 是 [车牌] 行【且】OCR 分 >= PLATE_MIN_SCORE【且】车牌格式合法
         (格式规则见 drivers/led_driver.py 的 is_valid_plate)
  其余一律【吞掉并计数】, 不计数、不上屏。
  ★ 另加【同 track_id 去重】: 同一辆车在视野里会连打几十行同 track_id 的
    [车牌] 行, 不去重的话一辆车能被记几十次。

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

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "drivers"))
from drivers.led_driver import clean_plate, is_valid_plate  # noqa: E402

# ★ [车牌] 行: [ch1] [车牌] track=1288 cls=1 score=0.00 box=... -> "."
PLATE_RE = re.compile(
    r"\[(ch[0-9])\]\s*\[车牌\]\s*track=(\d+)\s+cls=(\d+)\s+score=([0-9.]+)"
    r".*?->\s*\"([^\"]*)\"")
# ★ [Tripwire] 行: [Tripwire] ch1 进 track=1288 cls=1 @(0,100) -> IN
TRIPWIRE_RE = re.compile(
    r"\[Tripwire\]\s*(ch[0-9])\s+(进|出)\s+track=(\d+)\s+cls=(\d+)")
# ★ C15: [车牌] 行里的【检测框】(原图像素), 供预览叠加用。
#   实测格式: box=468x640@(2,439)  ->  宽x高@(左上角x,y)
#   ★ 坐标就是 rk_gate 检测用的原图像素坐标(src/gate_main.cc 里 dt.img_w =
#     nv.width), 所以画在 RTSP 原帧上是对得上的。
BOX_RE = re.compile(r"box=(\d+)x(\d+)@\((\d+),(\d+)\)")
# ★ 每路最多留这么多个框(多的丢掉, 免得无限涨)
BOX_MAX_KEEP = 8

# ★ OCR 置信度阈值。
#   依据(现场实测, 不臆造): 生产日志里 168 条 [车牌] 行的 score 分布是
#     157 条 score=0.00, 11 条在 0.14~0.37 之间 —— 最高 0.37, 且【全部】
#     是噪声(。/ 大 / K / aaar)。所以 0.50 能挡住全部已观测噪声。
#   ★ 注意: 真正的第一道闸是【车牌格式校验】(is_valid_plate), 那 168 条
#     噪声本来就一条都过不了; 分数阈值只是第二道保险, 且可通过环境变量调。
PLATE_MIN_SCORE = float(os.environ.get("HUB_PLATE_MIN_SCORE", "0.50"))

# ★ 同 track_id 去重窗口(秒): 同一辆车在视野里的几十行只算一次
TRACK_DEDUP_SEC = float(os.environ.get("HUB_TRACK_DEDUP_SEC", "60"))

# ===========================================================================
# C4/C5: 事件来源 —— 决定计数规则与去重键
# ===========================================================================
# ★ 为什么事件要带 source:
#   同一辆车会先后产生两种事件:
#     · [车牌] 日志行 —— 车还在视野里就被 OCR 认出了牌(可能还没过线)
#     · [Tripwire] 日志行 —— 车真的压过虚拟线了(权威物理过线)
#   以前这两种事件共用一个去重键, 谁先到谁算数 —— 权威的过线事件反而
#   可能被早几毫秒到的车牌日志顶掉。现在来源分开, 各自去重。
SOURCE_TRIPWIRE = "tripwire"      # 权威物理过线(来自 [Tripwire] 日志行)
SOURCE_PLATE_LOG = "plate_log"    # 来自 [车牌] 日志行
SOURCE_SIMULATE = "simulate"      # 来自 /api/simulate/pass

# ★ 拒计原因常量 —— gate_hub.py 据此决定要不要【连继电器一起跳过】。
#   写成常量而不是裸字符串: 核心层与输入层必须用同一个值, 两边各写一份
#   字面量早晚会漂移(而且漂移了还是静默的 —— 只是联锁失效而已)。
REASON_INVALID_PLATE = "suppressed_invalid_plate"
REASON_COUNT_DISABLED = "count_enabled=false"


def count_gate(ch: dict, ev: dict) -> tuple:
    """这个事件该不该计数。返回 (是否计数, 原因)。

    ★ C4 统一规则(以前只在输入层挡车牌格式, 核心层只看 count_enabled,
      于是 /api/simulate/pass 传 {"plate": "。"} 也能把计数加上):
        ① tripwire —— 权威物理过线事件, 只要通道 count_enabled=true 就计数。
           它附带的车牌仍要过 complete_plate() 清洗, 不合法就上屏"未识别",
           绝不拼成 "苏N。"。
        ② plate_log / simulate —— 调用方显式传了非空车牌时, 该车牌必须通过
           is_valid_plate 校验; 垃圾单字/标点(如 "。")直接【拒计】,
           原因 suppressed_invalid_plate。
           没传车牌(纯测过线)或传了合法车牌(如 A339058)则正常放行。
        ③ 通道 count_enabled=false 永远优先。
    ★ 拒计不等于拒收: 事件照样进 pass_events 审计, 只是 count=false,
      这样"为什么没计数"在审计表里查得到。
    ★★ v2.7.1: 拒计(车牌不合法)还意味着【不抬杆】——
       垃圾车牌说明这一帧根本不是车, 抬杆就是把门白开一次。
       日志入口本来就不会为噪声抬杆(噪声连事件都产生不了),
       模拟入口以前却会 —— 现在两边语义一致(见 gate_hub.py 的 handle_event)。
    """
    if not ch.get("count_enabled", True):
        return False, REASON_COUNT_DISABLED
    source = ev.get("source") or SOURCE_SIMULATE
    plate = str(ev.get("plate") or "").strip()
    if source != SOURCE_TRIPWIRE and plate:
        if not is_valid_plate(clean_plate(plate)):
            return False, REASON_INVALID_PLATE
    return True, ""


class LogTailWatcher(threading.Thread):
    """日志尾部事件输入。"""

    def __init__(self, path: str, hub):
        super().__init__(daemon=True)
        self.path = path
        self.hub = hub
        self.stop_evt = threading.Event()
        self.pos = 0
        # track_id -> 最近一次【已放行】事件的时间戳(去重用)
        self._seen_tracks = {}
        # track_id -> 该轨迹最近一次【合法车牌】(给 [Tripwire] 行补车牌用)
        self._track_plate = {}
        self._lock = threading.Lock()

    def stop(self) -> None:
        self.stop_evt.set()

    # ------------------------------------------------------------------
    def _bump(self, key: str, n: int = 1) -> None:
        with self._lock:
            self.hub.input_stats[key] = self.hub.input_stats.get(key, 0) + n

    # ------------------------------------------------------------------
    def _parse(self, line: str):
        """一行日志 -> 事件 dict; 不算事件就返回 None。"""
        m = TRIPWIRE_RE.search(line)
        if m:
            cid, direc, track, _cls = m.group(1), m.group(2), m.group(3), m.group(4)
            # ★ 日志里的方向是【中文】"进"/"出"(src/rk_base/tripwire.cc:325),
            #   而通道配置与联锁判定用的是【英文】in/out —— 必须在这里换算,
            #   否则联锁会永远判"方向不匹配", 抬杆一次都不触发。
            direction = "in" if direc == "进" else "out"
            with self._lock:
                plate = self._track_plate.get((cid, track), "")
            return {"channel_id": cid, "track_id": track, "direction": direction,
                    "plate": plate, "source": SOURCE_TRIPWIRE}

        m = PLATE_RE.search(line)
        if not m:
            return None
        cid, track, _cls, score_s, raw = (m.group(1), m.group(2), m.group(3),
                                          m.group(4), m.group(5))
        try:
            score = float(score_s)
        except ValueError:
            score = 0.0
        # ---- 第一道闸: OCR 分数 ----
        if score < PLATE_MIN_SCORE:
            self._bump("suppressed_low_score")
            return None
        # ---- 第二道闸: 车牌格式 ----
        if not is_valid_plate(clean_plate(raw)):
            self._bump("suppressed_bad_plate")
            return None
        with self._lock:
            self._track_plate[(cid, track)] = raw
        # ★ C15: 记下这一帧的【真实】检测框, 供预览叠加用。
        #   只记过了上面两道闸的行(score 达标 + 车牌格式合法)——
        #   生产日志里绝大多数 [车牌] 行是背景噪声被 OCR 认成了字
        #   (score=0.00, plate="."), 把它们全画上去只会糊一片。
        #   ★ 绝不编造: 这里记的每一个框都来自生产日志里真实的一行。
        mb = BOX_RE.search(line)
        if mb:
            bw, bh, bx, by = (int(mb.group(i)) for i in (1, 2, 3, 4))
            with self._lock:
                lst = self.hub.last_boxes.setdefault(cid, {"boxes": []})
                lst["boxes"].append({"x": bx, "y": by, "w": bw, "h": bh,
                                     "label": raw, "ts": time.time()})
                if len(lst["boxes"]) > BOX_MAX_KEEP:
                    del lst["boxes"][:-BOX_MAX_KEEP]
        return {"channel_id": cid, "track_id": track, "plate": raw,
                "score": score, "source": SOURCE_PLATE_LOG}

    # ------------------------------------------------------------------
    def _dedup(self, ev: dict) -> bool:
        """同 (来源, 通道, track_id) 在窗口内只放行一次。返回 True = 放行。

        ★ C5: 键里加上 source —— 同一辆车的 [车牌] 与 [Tripwire] 事件
          各自独立去重, 权威的 [Tripwire] 绝不会被早几毫秒到的
          [车牌] 日志顶掉(以前两者共用 (通道, track) 一个键)。
          代价是同一辆车可能产生两条事件 —— 计数侧由 hub_counter 的
          "一辆车当天只数一次"兜住, 详见 Counter.inc()。
        """
        key = (ev.get("source", ""), ev.get("channel_id", ""),
               ev.get("track_id", ""))
        now = time.time()
        with self._lock:
            last = self._seen_tracks.get(key)
            if last is not None and (now - last) < TRACK_DEDUP_SEC:
                self.hub.input_stats["suppressed_dup_track"] = \
                    self.hub.input_stats.get("suppressed_dup_track", 0) + 1
                return False
            self._seen_tracks[key] = now
            # 顺手清掉过期的, 免得 dict 无限涨
            if len(self._seen_tracks) > 512:
                cut = now - TRACK_DEDUP_SEC
                for k in [k for k, v in self._seen_tracks.items() if v < cut]:
                    self._seen_tracks.pop(k, None)
        return True

    # ------------------------------------------------------------------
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
            ev = self._parse(line)
            if ev is None:
                continue
            if not self._dedup(ev):
                continue
            self._bump("accepted")
            self.hub.handle_event(ev)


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
