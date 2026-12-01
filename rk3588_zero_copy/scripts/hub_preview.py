#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hub_preview.py —— C14/C15: 中枢侧的 4 路低帧率预览(同源去重 + 帧率节流 + 叠加)

★ 为什么单独一个文件:
  gate_hub.py 的行数预算(450 行)已经【零余量】, 而"抓帧 + 缓存 + 节流 +
  叠加"属于外围关注点 —— 与视图(hub_view.py)、输入适配器(hub_inputs.py)同族。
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
  ② 帧率节流: 两次【重新抓帧】之间至少 MIN_INTERVAL(默认 500ms = 2 FPS),
     窗口内的请求直接用【同一帧】, 只是各自画各自的绊线。
  ③ 单飞: 同一源 URL 上同时来 4 个请求, 只有 1 个真的重新抓帧,
     其余 3 个等它抓完共享结果(每-URL 一把锁)。

★★★ C15: 叠加与"常驻 worker" ★★★
  · 叠加(虚拟绊线/方向/通道标识/真实检测框)在 scripts/snap_rtsp_frame.py 的
    draw_overlay() 里做 —— 那里才有 cv2。中枢进程本身仍然是【纯标准库】。
  · 每条通道的绊线坐标不同(ch1~ch3 是 700/880, ch4 是 900/1000), 所以
    【同源共享的是"原始帧", 叠加结果各画各的】。
  · 常驻 worker: 一次"新建 VideoCapture + 打开 RTSP + 抓一帧"要 1.86 s 墙钟
    / 约 2 CPU-秒(2026-12-01 本板实测), 而连接【已打开】时读一帧只要 2~6 ms
    —— 差 370 倍。所以 worker 把 RTSP 连接一直开着, 之后每帧只花几毫秒。
    没有它的话, 2 FPS 就是每秒 4 个 CPU-核, 根本没法用。

★ 零 NPU: 只跑 scripts/snap_rtsp_frame.py(OpenCV 解 1 帧),
  绝不拉起 rk_zero_copy; 无人访问时【一次都不抓】。

★ 凭据不进命令行: RTSP 地址可能带账号密码, 一律走 worker 的 stdin。
"""
from __future__ import annotations

import atexit
import json
import os
import select
import subprocess
import sys
import threading
import time
import urllib.parse

_HERE = os.path.dirname(os.path.abspath(__file__))
_SNAP = os.path.join(_HERE, "snap_rtsp_frame.py")

MIN_INTERVAL_DEFAULT = 0.5      # 默认 2 FPS
MIN_INTERVAL_FLOOR = 0.2        # 上限 5 FPS —— 再快也不允许
TTL_SECONDS = 15.0              # 超过这么久没人要 -> 回收 worker(放掉 RTSP 连接)
WORKER_IDLE_SECONDS = 20.0     # worker 空闲多久自己退出(放掉 RTSP 连接)
BOX_MAX_AGE = 2.0              # 检测框最多算"新"几秒(超了就不画, 免得画个假的)
SNAP_TIMEOUT = 25.0             # 单次请求的上限(秒)

# ★ 同时存在的常驻 worker 数量上限。
#   为什么要有: 每个 worker 都是一个带 OpenCV/FFmpeg 的进程, 实测 RSS 约
#   130 MB(解 1080p H.264)。中枢本身 43 MB, 两者都在【同一个 cgroup】里
#   (rk-gate-hub.service 的 MemoryMax=384M)。
#   现网 4 路共用同一个源地址 -> 只有 1 个 worker -> 174 MB, 很宽裕。
#   但通道配置允许每路一个不同的 RTSP 地址(界面里每路都能改地址),
#   4 个不同地址就是 4 个 worker = 43 + 4*130 = 563 MB -> 超过 MemoryMax,
#   【整个中枢会被 OOM 杀掉】(看板和配置界面一起没了)。
#   所以这里给 worker 数量设硬上限: 超了就返回 503 + 一句人话,
#   预览这一路不显示, 但中枢活得好好的 —— 预览是锦上添花, 不能反过来
#   把中枢拖死。
MAX_WORKERS = 2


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


def parse_tripwire_qs(query: str):
    """从查询串取实时绊线坐标: tw=x1,y1,x2,y2。

    ★ 有了它, 页面可以【边改 x1/y1/x2/y2 边看线位】—— 改完立刻发一次请求,
      服务端用查询串里的值画线, 不用先存草稿。
    """
    raw = query_param(query, "tw")
    if not raw:
        return None
    parts = raw.split(",")
    if len(parts) != 4:
        return None
    try:
        x1, y1, x2, y2 = (float(p) for p in parts)
    except ValueError:
        return None
    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2}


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


# ---------------------------------------------------------------------------
# 常驻 worker —— 一个源 URL 一个进程, 把 RTSP 连接一直开着
# ---------------------------------------------------------------------------
class FrameWorker:
    """抓帧 worker 进程(一个源 URL 一个)。

    ★ 协议(请求一行 JSON, 响应一行 JSON 头 + 紧跟 len 字节二进制):
        请求 {"op":"render","url":"rtsp://...","fresh":true,
               "tripwire":{...},"direction":"in","label":"ch1","boxes":[...]}
        响应 {"ok":true,"len":12345} + JPEG 字节
    """

    def __init__(self, url: str):
        self.url = url
        self.proc = None
        self.lock = threading.Lock()
        self._buf = b""

    # ---- 进程生命周期 ----
    def _spawn(self) -> None:
        self.close()
        self.proc = subprocess.Popen(
            [sys.executable, _SNAP, "--worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0)
        self._buf = b""

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def close(self) -> None:
        proc, self.proc = self.proc, None
        self._buf = b""
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    # ---- 底层 IO ----
    def _read_line(self, deadline: float):
        """读一行(带超时)。返回 str 或 None。"""
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("worker 读超时")
            r, _, _ = select.select([self.proc.stdout], [], [], remaining)
            if not r:
                raise TimeoutError("worker 读超时")
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                raise IOError("worker 提前退出")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line.decode("utf-8", "replace")

    def _read_exact(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("worker 读超时")
            r, _, _ = select.select([self.proc.stdout], [], [], remaining)
            if not r:
                raise TimeoutError("worker 读超时")
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                raise IOError("worker 提前退出")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    # ---- 对外 ----
    def render(self, spec: dict, fresh: bool = False,
               timeout: float = SNAP_TIMEOUT):
        """渲染一帧。返回 (jpeg 字节, 错误串)。"""
        with self.lock:
            if not self.alive():
                self._spawn()
            req = dict(spec)
            req["op"] = "render"
            req["url"] = self.url
            req["fresh"] = bool(fresh)
            payload = (json.dumps(req, ensure_ascii=False) + "\n").encode()
            deadline = time.monotonic() + timeout
            try:
                pos = 0
                while pos < len(payload):
                    pos += self.proc.stdin.write(payload[pos:])
            except (BrokenPipeError, OSError) as e:
                self.close()
                return b"", f"worker 写入失败: {e}"
            try:
                head = self._read_line(deadline)
                info = json.loads(head)
                if not info.get("ok"):
                    return b"", info.get("error") or "抓拍失败"
                data = self._read_exact(int(info.get("len") or 0), deadline)
            except Exception as e:  # noqa: BLE001
                self.close()
                return b"", f"{type(e).__name__}: {e}"
            return data, ""


# ---------------------------------------------------------------------------
# worker 池 —— 按源 URL 去重 + 节流 + 单飞
# ---------------------------------------------------------------------------
class WorkerPool:
    """按【源 RTSP URL】复用 worker; 叠加结果按 (URL, 叠加参数) 缓存。

    ★ 没有后台常驻线程:
        · 空闲 worker 由它【自己】退出(snap_rtsp_frame.py --worker 空闲 20 s
          就退出并放掉 RTSP 连接), 池这边下次用到时重新拉起来;
        · 渲染结果的过期清理靠请求顺带做。
    """

    def __init__(self, worker_factory=None, ttl: float = TTL_SECONDS, clock=None):
        self.ttl = ttl
        self.clock = clock or time.monotonic
        self.worker_factory = worker_factory or (lambda url: FrameWorker(url))
        self._lock = threading.Lock()
        self._states = {}      # url -> {"worker":..., "lock":..., "last_read":..., "used":...}
        self._rendered = {}    # (url, 签名) -> {"jpeg":..., "ts":...}

    # ---- 内部 ----
    def _state(self, url: str):
        """取这个源的 worker 状态; 新建时受 MAX_WORKERS 限制。

        返回 None = 已经到上限了, 不给再开新的(见 MAX_WORKERS 的说明)。
        """
        with self._lock:
            st = self._states.get(url)
            if st is None:
                if len(self._states) >= MAX_WORKERS:
                    return None
                st = {"worker": self.worker_factory(url), "lock": threading.Lock(),
                      "last_read": 0.0, "used": self.clock()}
                self._states[url] = st
            return st

    def _purge(self, now: float) -> None:
        """回收空闲太久的 worker 与渲染结果。"""
        with self._lock:
            for url in list(self._states.keys()):
                st = self._states[url]
                if now - st["used"] > self.ttl:
                    del self._states[url]
                    st["worker"].close()
            for key in list(self._rendered.keys()):
                ent = self._rendered[key]
                if now - ent["ts"] > self.ttl:
                    del self._rendered[key]

    @staticmethod
    def _signature(spec: dict) -> str:
        return json.dumps({k: spec.get(k) for k in
                           ("tripwire", "direction", "label", "boxes", "quality")},
                          sort_keys=True, ensure_ascii=False)

    # ---- 对外 ----
    def render(self, url: str, spec: dict, min_interval: float = None,
               timeout: float = SNAP_TIMEOUT):
        """渲染一帧。返回 (jpeg 字节, 错误串, 是否命中缓存)。"""
        win = self._clamp(min_interval)
        now = self.clock()
        self._purge(now)
        key = (url, self._signature(spec))

        with self._lock:
            ent = self._rendered.get(key)
            if ent is not None and (now - ent["ts"]) < win:
                return ent["jpeg"], "", True

        st = self._state(url)
        if st is None:
            return b"", (f"常驻抓帧 worker 已达上限({MAX_WORKERS} 个) —— "
                         f"请让多路共用同一个源地址"), False
        with st["lock"]:
            # 单飞: 同一源上同时来的请求, 只有第一个会真的重新抓帧
            now = self.clock()
            fresh = (now - st["last_read"]) >= win
            data, err = st["worker"].render(spec, fresh=fresh, timeout=timeout)
            now = self.clock()
            st["used"] = now
            if fresh and not err:
                st["last_read"] = now
            if not err and data:
                with self._lock:
                    self._rendered[key] = {"jpeg": data, "ts": now}
            return data, err, False

    @staticmethod
    def _clamp(interval) -> float:
        """节流间隔下限 = 200ms(5 FPS)。再快也不允许。"""
        if interval is None:
            return MIN_INTERVAL_DEFAULT
        try:
            v = float(interval)
        except (TypeError, ValueError):
            v = MIN_INTERVAL_DEFAULT
        return max(v, MIN_INTERVAL_FLOOR)

    def close(self) -> None:
        with self._lock:
            for st in self._states.values():
                st["worker"].close()
            self._states.clear()
            self._rendered.clear()

    def stats(self) -> dict:
        with self._lock:
            return {"workers": len(self._states),
                    "rendered": len(self._rendered),
                    "urls": sorted(self._states.keys())}


#: 全局单例 —— 中枢进程内共用一份(4 路共用同一个源 URL 才是去重的意义)
POOL = WorkerPool()


def _shutdown_pool() -> None:
    try:
        POOL.close()
    except Exception:  # noqa: BLE001
        pass


atexit.register(_shutdown_pool)


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def _channel_boxes(hub, cid: str):
    """取这一路【真实且新鲜】的检测框。

    ★ 绝不伪造: 只用 hub_inputs.py 从生产日志里真读出来的框, 而且只认
      BOX_MAX_AGE 秒内的 —— 过期的框画在新帧上就是"假框"。
    """
    boxes = getattr(hub, "last_boxes", None) or {}
    ent = boxes.get(cid)
    if not isinstance(ent, dict):
        return []
    now = time.time()
    out = []
    for b in ent.get("boxes") or []:
        if not isinstance(b, dict):
            continue
        try:
            age = now - float(b.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if age > BOX_MAX_AGE:
            continue
        out.append(b)
    return out


def _overlay_spec(hub, ch: dict, cid: str, query: str) -> dict:
    """组装这一路的叠加参数(绊线/方向/标识/检测框)。"""
    tw = parse_tripwire_qs(query)
    if tw is None:
        tw = ch.get("tripwire") or {}
    direction = query_param(query, "dir") or ch.get("direction") or ""
    label = cid
    loc = ch.get("location") or ""
    if loc:
        label = f"{cid} {loc}"
    return {"tripwire": tw, "direction": direction, "label": label,
            "boxes": _channel_boxes(hub, cid), "quality": 80}


def handle_preview_request(hub, ch_id: str, query: str = ""):
    """C14/C15 的统一入口。返回 (status, payload)。

    · 200 -> payload 是 JPEG 字节
    · 404 -> 非法通道 / 该路没配 RTSP 地址
    · 503 -> 抓拍失败(相机或中继不可达)

    ★ ch_id 允许带 .jpg 后缀(浏览器直接拿 URL 当文件名用)。
    ★ 查询串里的 t=... 是浏览器端的缓存破坏参数, 【必须忽略】——
      缓存的 key 是【源 RTSP URL】+ 叠加参数, 所以 t 绕不过服务端的节流。
      查询串里 tw= (实时绊线) 与 fps= (帧率上限) 有意义。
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
    spec = _overlay_spec(hub, ch, cid, query)
    data, err, _cached = POOL.render(url, spec,
                                     min_interval=fps_interval(query))
    if not data:
        return 503, {"error": err or "抓拍失败(相机/中继不可达)"}
    return 200, data


def capture_channel(hub, cid: str):
    """实景抓拍(每次都真抓一帧, 不查预览缓存)。返回 (status, payload)。

    ★ 同样带叠加: 现场对着真画面一次校准确认绊线坐标 —— 这是 C15 的目的。
    """
    cid = (cid or "").strip()
    ch = find_channel(hub, cid)
    if ch is None:
        return 404, {"error": f"未知通道 {cid}"}
    url = (ch.get("rtsp_url") or "").strip()
    if not url:
        return 404, {"error": "该通道没有配置 RTSP 地址"}
    spec = _overlay_spec(hub, ch, cid, "")
    # min_interval=0 -> 每次都重新抓帧(实景抓拍要的就是最新一帧)
    data, err, _cached = POOL.render(url, spec, min_interval=0.0)
    if not data:
        return 503, {"error": err or "抓拍失败(相机/中继不可达)"}
    return 200, data
