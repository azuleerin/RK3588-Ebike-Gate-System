#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hub_audit.py —— 业务中枢的审计库(SQLite WAL)

★ 从 gate_hub.py 拆出来, 理由同 hub_view.py / hub_inputs.py:
  让中枢核心守住 450 行以内。审计库是"持久化关注点", 不该占核心的行数。

三张表:
  pass_events    —— 每条通行事件(含计数/抬杆结果/拒绝原因)
  daily_summary  —— 每日计数归档(跨天时写一行)
  reset_audit    —— 每次清零的审计(谁、为什么、清之前是多少)

★ WAL 模式: 读写不互斥 —— 计数线程写的同时, Web 查询不阻塞。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class AuditDB:
    """通行审计库。三张表: pass_events / daily_summary / reset_audit。"""

    SCHEMA = """
        CREATE TABLE IF NOT EXISTS pass_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL, channel_id TEXT, track_id TEXT,
            direction TEXT, plate TEXT, location TEXT,
            counted INTEGER, relay_ok INTEGER, reason TEXT);
        CREATE TABLE IF NOT EXISTS daily_summary (
            date TEXT PRIMARY KEY, in_count INTEGER, out_count INTEGER,
            archived_at TEXT);
        CREATE TABLE IF NOT EXISTS reset_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
            kind TEXT, reason TEXT, operator TEXT,
            before_in INTEGER, before_out INTEGER);
    """

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")     # ★ WAL: 读写不互斥
        self.conn.execute("PRAGMA synchronous=NORMAL")
        with self.lock:
            self.conn.executescript(self.SCHEMA)
            self.conn.commit()

    def add_pass(self, ev: dict) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO pass_events(ts,channel_id,track_id,direction,plate,"
                "location,counted,relay_ok,reason) VALUES (?,?,?,?,?,?,?,?,?)",
                (ev.get("ts", now_iso()), ev.get("channel_id", ""),
                 str(ev.get("track_id", "")), ev.get("direction", ""),
                 ev.get("plate", ""), ev.get("location", ""),
                 1 if ev.get("counted") else 0, 1 if ev.get("relay_ok") else 0,
                 ev.get("reason", "")))
            self.conn.commit()

    def archive_day(self, date: str, in_count: int, out_count: int) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO daily_summary(date,in_count,out_count,"
                "archived_at) VALUES (?,?,?,?)", (date, in_count, out_count, now_iso()))
            self.conn.commit()

    def add_reset(self, kind: str, reason: str, operator: str,
                  before_in: int, before_out: int) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO reset_audit(ts,kind,reason,operator,before_in,"
                "before_out) VALUES (?,?,?,?,?,?)",
                (now_iso(), kind, reason, operator, before_in, before_out))
            self.conn.commit()

    def recent(self, n: int = 50) -> list:
        """最近的通行事件(倒序)。★ location 一起取出来 ——
        页面要显示"地点"这一列, 不然前端只能自己拿通道号去猜。"""
        with self.lock:
            cur = self.conn.execute(
                "SELECT ts,channel_id,direction,plate,counted,relay_ok,reason,"
                "location FROM pass_events ORDER BY id DESC LIMIT ?", (n,))
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def close(self) -> None:
        with self.lock:
            self.conn.close()


# ===========================================================================
# 中枢
