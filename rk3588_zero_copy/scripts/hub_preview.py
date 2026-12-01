#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hub_preview.py —— C14: 中枢侧的 4 路低帧率预览(同源去重 + 帧率节流)

★ 为什么单独一个文件:
  gate_hub.py 的行数预算(450 行)已经【零余量】, 而"抓帧 + 缓存 + 节流"
  属于外围关注点 —— 与视图(hub_view.py)、输入适配器(hub_inputs.py)同族。
  核心那边只留一行调用: handle_preview_request(hub, ch_id, query)。

★ 架构(2026-12-01 拍板, 严禁偏离):
  唯一预览出口 = 中枢 127.0.0.1:18080 的 GET /api/preview/<ch_id>.jpg,
  经 web_console.py 【现有】的 /hub/api/* 反代暴露成
  GET /hub/api/preview/<ch_id>.jpg。
  控制台【保持 --no-video】(rk-web-console.service 的 GATE_CONSOLE_NO_VIDEO=1
  不变), 不在 web_console.py 里另起一套 OpenCV 后台拉流。

★ 三个关键性质:
  ① 同源去重: 现网 4 路共用同一条 rtsp://127.0.0.1:8555/live, 所以缓存按
     【源 URL】而不是按通道 —— 4 路共享同一帧, 只解码一次。
  ② 帧率节流: 两次抓帧之间至少 MIN_INTERVAL(默认 500ms = 2 FPS), 窗口内的
     重复请求直接命中内存里的 JPEG, 【不再抓帧】。
  ③ 单飞: 同一源 URL 上同时来 4 个请求, 只有 1 个真的去抓, 其余 3 个
     等它抓完共享结果(每-URL 一把锁实现)。

★ 零 NPU: 只跑 scripts/snap_rtsp_frame.py(OpenCV 解 1 帧),
  绝不拉起 rk_zero_copy; 没人访问时【一次都不抓】。

★ 凭据不进命令行: RTSP 地址可能带账号密码, 一律走 stdin。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import urllib.parse

_HERE = os.path.dirname(os.path.abspath(__file__))

MIN_INTERVAL_DEFAULT = 0.5      # 默认 2 FPS
MIN_INTERVAL_FLOOR = 0.2        # 上限 5 FPS —— 再快也不允许
TTL_SECONDS = 15.0              # 超过这么久没人要的缓存条目清掉
SNAP_TIMEOUT = 20.0             # 单次抓帧的上限(秒)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def query_param(path: str, name: str) -> str:
    """从 '路径?查询串' 或 纯查询串 里取一个参数(已 unquote)。"""
    qs = path.split("?", 1)[1] if "?" in path else path
    for kv in qs.split("&"):
        if kv.startswith(name + "="):
            return urllib.parse.unquote(kv[len(name) + 1:])
    return ""


def find_channel(hub, cid: str):
    """按 id 找通道。用 hub.channels() 的合并结果(热生效 + 草稿), 与实景抓拍一致。"""
    for c in hub.channels():
        if c.get("id") == cid:
            return c
    return None


# ---------------------------------------------------------------------------
# 抓帧
# ---------------------------------------------------------------------------
def capture_jpeg(url: str, timeout: float = SNAP_TIMEOUT):
    """抓 1 帧 JPEG。返回 (status, payload): 200 -> JPEG 字节; 否则是 JSON dict。

    ★ 走【子进程】而不是在进程里 import cv2 —— 中枢是纯标准库的,
      解码器留给 scripts/snap_rtsp_frame.py。
    ★ 地址走 stdin 传, 不进命令行 —— RTSP 地址里可能带账号密码,
      进命令行会被 ps 看到。
    """
    try:
        p = subprocess.run(
            [sys.executable, os.path.join(_HERE, "snap_rtsp_frame.py"),
             "--url", "-"], input=url.encode(), capture_output=True,
            timeout=timeout)
    except subprocess.TimeoutExpired:
        return 504, {"error": "抓拍超时(相机/中继不可达)"}
    except OSError as e:
        return 500, {"error": f"抓拍失败: {e}"}
    if p.returncode != 0 or not p.stdout:
        err = (p.stderr or b"").decode("utf-8", "replace").strip()
        return 502, {"error": f"抓拍失败: {err or '无画面'}"}
    return 200, p.stdout


def capture_frame(url: str):
    """抓帧的薄封装, 给缓存用。返回 (jpeg 字节, 错误串)。"""
    code, payload = capture_jpeg(url)
    if code == 200:
        return payload, ""
    return b"", (payload.get("error", "") if isinstance(payload, dict)
                 else str(payload))


# ---------------------------------------------------------------------------
# 同源去重 + 节流 + 单飞 的帧缓存
# ---------------------------------------------------------------------------
class PreviewCache:
    """按【源 URL】去重的帧缓存: 节流 + 单飞 + 过期清理。

    ★ 没有后台常驻线程 —— 过期清理靠每次请求顺带做(见 _purge)。
      无人访问时既不抓帧也不占线程。
    """

    def __init__(self, min_interval: float = MIN_INTERVAL_DEFAULT,
                 ttl: float = TTL_SECONDS, capture=None, clock=None):
        self.min_interval = self._clamp(min_interval)
        self.ttl = ttl
        self.capture = capture or capture_frame
        self.clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._entries = {}

    @staticmethod
    def _clamp(interval: float) -> float:
        """节流间隔的下限 = 200ms(5 FPS)。再快也不允许。"""
        try:
            v = float(interval)
        except (TypeError, ValueError):
            v = MIN_INTERVAL_DEFAULT
        return max(v, MIN_INTERVAL_FLOOR)

    def _entry(self, url: str) -> dict:
        """取(没有就建)这个源 URL 的条目, 并顺手标记"刚被用过"。"""
        with self._lock:
            e = self._entries.get(url)
            if e is None:
                e = {"jpeg": b"", "err": "", "ts": 0.0, "used": 0.0,
                     "lock": threading.Lock()}
                self._entries[url] = e
            e["used"] = self.clock()
            return e

    def _purge(self, now: float) -> None:
        """清掉超过 TTL 没人要的条目(正在抓的不动)。"""
        with self._lock:
            for url in list(self._entries.keys()):
                e = self._entries[url]
                if e["lock"].locked():
                    continue
                if now - e["used"] > self.ttl:
                    del self._entries[url]

    def get(self, url: str, interval: float = None):
        """取一帧。返回 (jpeg 字节, 错误串, 是否命中缓存)。

        ★ 节流窗口内 -> 直接返回缓存, 【不抓帧】。
        ★ 窗口外 -> 走单飞锁: 同一源 URL 同时只有一个线程在抓,
          等锁期间别人已经抓好就直接用它的结果。
        """
        win = self.min_interval if interval is None else self._clamp(interval)
        now = self.clock()
        self._purge(now)
        e = self._entry(url)
        if e["ts"] and (now - e["ts"]) < win:
            return e["jpeg"], e["err"], True
        with e["lock"]:
            now = self.clock()
            if e["ts"] and (now - e["ts"]) < win:
                return e["jpeg"], e["err"], True
            jpeg, err = self.capture(url)
            # ★ 抓帧函数必须返回 (jpeg 字节, 错误串)。返回值不对就在这里
            #   兜住 —— 否则 int 之类的脏数据会被当成 JPEG 送进 HTTP 层,
            #   处理器当场崩掉, 客户端只看到"连接被断开"而不是一个能看懂的
            #   状态码(现场排查时极难定位)。
            if not isinstance(jpeg, (bytes, bytearray)):
                jpeg, err = b"", "抓帧返回了非法结果"
            e["jpeg"], e["err"] = jpeg, err
            e["ts"] = self.clock()
            e["used"] = e["ts"]
            return jpeg, err, False

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._entries),
                    "urls": sorted(self._entries.keys())}


#: 全局单例 —— 中枢进程内共用一份缓存(4 路共用同一个源 URL 才是去重的意义)
CACHE = PreviewCache()


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def capture_channel(hub, cid: str):
    """实景抓拍(每次都真抓一帧, 【不查】预览缓存)。返回 (status, payload)。"""
    cid = (cid or "").strip()
    ch = find_channel(hub, cid)
    if ch is None:
        return 404, {"error": f"未知通道 {cid}"}
    url = (ch.get("rtsp_url") or "").strip()
    if not url:
        return 404, {"error": "该通道没有配置 RTSP 地址"}
    return capture_jpeg(url)


def fps_interval(query: str) -> float:
    """从查询串取 fps 覆盖节流间隔; 再快也只到 5 FPS。返回 0 表示"不覆盖"。"""
    raw = query_param(query, "fps")
    if not raw:
        return 0.0
    try:
        fps = float(raw)
    except ValueError:
        return 0.0
    if fps <= 0:
        return 0.0
    return max(1.0 / fps, MIN_INTERVAL_FLOOR)


def handle_preview_request(hub, ch_id: str, query: str = ""):
    """C14 的统一入口。返回 (status, payload)。

    · 200 -> payload 是 JPEG 字节
    · 404 -> 非法通道 / 该路没配 RTSP 地址
    · 503 -> 抓拍失败(相机或中继不可达)

    ★ ch_id 允许带 .jpg 后缀(浏览器直接拿 URL 当文件名用)。
    ★ 查询串里的 t=... 是浏览器端的缓存破坏参数, 【必须忽略】——
      缓存的 key 是【源 RTSP URL】, 不是请求路径, 所以 t 不会绕过节流。
      查询串里只有 fps= 有意义(见 fps_interval)。
    """
    cid = (ch_id or "").strip()
    if cid.endswith(".jpg"):
        cid = cid[:-4]
    cid = urllib.parse.unquote(cid)
    ch = find_channel(hub, cid)
    if ch is None:
        return 404, {"error": f"未知通道 {cid}"}
    url = (ch.get("rtsp_url") or "").strip()
    if not url:
        return 404, {"error": "该通道没有配置 RTSP 地址"}
    jpeg, err, _cached = CACHE.get(url, interval=fps_interval(query))
    if not jpeg:
        return 503, {"error": err or "抓拍失败(相机/中继不可达)"}
    return 200, jpeg
