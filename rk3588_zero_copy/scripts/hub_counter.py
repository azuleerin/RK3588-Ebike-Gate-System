#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hub_counter.py —— 今日进出计数(原子持久化)

★ 从 gate_hub.py 拆出来, 理由同 hub_view.py / hub_inputs.py / hub_audit.py:
  让中枢核心守住 450 行以内。计数是"持久化关注点", 不该占核心的行数。

★ 落盘用 tmp + os.replace: os.replace 在同一文件系统内是【原子】的,
  崩溃/断电时要么是旧文件要么是新文件, 不会出现"写了一半的 JSON"。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime


def today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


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
        # ★ 跨天时 load() 会把计数归零, 归零【之前】的快照留在这里,
        #   好让调用方去写 daily_summary / reset_audit。
        #   没有它的话, 昨日的计数在 load() 里就没了 —— 归档表拿不到,
        #   审计表里"归零前是多少"也只能写死 0,0。
        self.rolled_snapshot = None
        # ★ 一辆车当天只数一次(C4/C5):
        #   同一辆车会先出一条 [车牌] 事件, 再出一条 [Tripwire] 事件(权威过线)。
        #   C5 把去重键按来源拆开之后, 两条事件都会到达计数层 —— 不加这道闸
        #   同一辆车会被数两遍, 而板端只数一遍, 中枢与板端的对账就永远对不上。
        #   (事件两条都进 pass_events 审计, 只是计数只加一次)
        self._counted_tracks = set()
        # ★ 首次 load 的结果要留着给调用方: 跨天时 load() 会把计数归零并返回
        #   "rolled", 而【再调一次】就只会返回 "loaded" —— 那样"跨天启动"的
        #   reset_audit 条目就永远写不进去了(自查时发现的真 bug)。
        self.loaded_state = self.load()

    def load(self) -> str:
        """读回计数。返回 "loaded" / "fresh" / "rolled"(跨天已归零)。

        ★ 跨天时: 先把【旧的一天】的计数完整快照到 self.rolled_snapshot,
          再把内存与磁盘原子重置为今日 0/0。快照里有旧日期、总进/总出与
          各通道明细, 供调用方补写 daily_summary 与 reset_audit。
        """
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
                # ★ 先取旧账, 再归零 —— 顺序反了昨日的数就永远丢了
                prev_date = self.date
                prev_counts = json.loads(json.dumps(self.counts))
                prev_in = sum(c["in"] for c in self.counts.values())
                prev_out = sum(c["out"] for c in self.counts.values())
                self.date = today()
                self.counts = {f"ch{i}": {"in": 0, "out": 0} for i in (1, 2, 3, 4)}
                self.save()
                self.rolled_snapshot = {"date": prev_date, "in": prev_in,
                                        "out": prev_out, "counts": prev_counts}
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

    def inc(self, cid: str, direction: str, track_id: str = "") -> int:
        """方向只认 in/out。track_id 给了就【一辆车当天只数一次】。

        ★ 为什么要卡方向: direction 可能来自【外部输入】(/api/simulate/pass 的 body)。
          放任未知值会往计数里写一个垃圾键, totals() 又看不到它 —— 计数就"丢了"。

        ★ 为什么要带 track_id(C4/C5): 同一辆车会先出一条 [车牌] 事件,
          再出一条 [Tripwire] 事件(权威过线)。C5 把去重键按来源拆开之后,
          两条事件都会到达这里 —— 不加这道闸, 同一辆车会被数两遍,
          而板端只数一遍, 中枢与板端的对账就永远对不上。
          ★ 返回值: 正常计数返回该方向的新总数; 因"这辆车今天已计过数"
            而被跳过时返回 0(调用方据此把 count 记成 false)。
        """
        if direction not in ("in", "out"):
            raise ValueError(f"未知方向: {direction!r}(只允许 in/out)")
        with self.lock:
            if track_id:
                key = (cid, str(track_id))
                if key in self._counted_tracks:
                    return 0
                self._counted_tracks.add(key)
            c = self.counts.setdefault(cid, {"in": 0, "out": 0})
            c[direction] = c.get(direction, 0) + 1
            self.save()
            return c[direction]

    def reset(self) -> None:
        with self.lock:
            self.date = today()
            self.counts = {f"ch{i}": {"in": 0, "out": 0} for i in (1, 2, 3, 4)}
            # ★ 人工清零后要把"今天已计过的车"也清掉 —— 否则清零之前数过的
            #   车, 今天再过一次线就不会被计数了。
            self._counted_tracks.clear()
            self.save()

    def snapshot(self) -> dict:
        with self.lock:
            return {"date": self.date, "counts": json.loads(json.dumps(self.counts))}

    def totals(self) -> dict:
        with self.lock:
            return {"in": sum(c["in"] for c in self.counts.values()),
                    "out": sum(c["out"] for c in self.counts.values())}
