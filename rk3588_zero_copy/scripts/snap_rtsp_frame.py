#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""snap_rtsp_frame.py —— 从 RTSP 地址抓【一帧】JPEG(按需, 不常驻拉流)

★ 为什么单独一个脚本:
    业务中枢(gate_hub.py)是【纯 Python 标准库】的, 不引第三方依赖。
    但抓 RTSP 单帧需要解码器 —— 板上已经有 OpenCV(web_console.py 在用),
    所以把"抓帧"做成一个【子进程】:
        中枢 --subprocess--> 本脚本 --cv2--> RTSP
    中枢这边只用 subprocess(标准库), 抓帧脚本用不到时直接报错退出,
    不会让中枢起不来。

★ 只抓 1 帧就断开:
    现场那条链路是 rtsp://127.0.0.1:8555/live(本地零转码中继),
    中继只做 RTP 转发不解码, 所以多开一个客户端的代价 ≈ 0;
    真正的解码只有这一帧, 对 NPU 增幅 0%, 对 CPU 增幅 < 1%。

★ 凭据不经过命令行:
    RTSP 地址里可能带账号密码, 写进命令行会被 ps 看到。
    所以 --url "-" 表示"从 stdin 读一行"。

★★★ 2026-12-01(C15) 三处扩展 ★★★
  ① 叠加绘制: draw_overlay() —— 虚拟绊线 + 端点 + 方向 + 通道标识 + 检测框。
     坐标语义与画布尺寸无关(归一化 / 像素两套, 见 draw_overlay 的说明)。
  ② stdin 可以传 JSON(不只是纯 URL 文本):
        {"url":"rtsp://...","tripwire":{"x1":..,"y1":..,"x2":..,"y2":..},
         "direction":"in","label":"ch1","boxes":[{"x":..,"y":..,"w":..,"h":..}]}
     传纯 URL 文本时行为与以前【完全一致】(不叠加, 直接出原图 JPEG)。
  ③ --worker 常驻模式: 保持 RTSP 连接【打开】, 按请求抓帧/叠加/编码。
     ★ 为什么需要它(2026-12-01 实测, 这条是性能的关键):
         一次"新建 VideoCapture + 打开 RTSP + 抓 1 帧"要【1.86 s 墙钟 /
         约 2 CPU-秒】(2026-12-01 在本板实测: open=1.86 s, user=1.83 s);
         而连接【已经打开】时再读一帧只要【2~6 ms】—— 差 370 倍。
         所以"每抓一帧就新开一次连接"在 2 FPS 下要吃掉 4 个 CPU-核,
         根本没法用。常驻 worker 把"开连接"的一次性代价摊掉,
         之后每帧只要几毫秒。
     协议(请求一行 JSON, 响应一行 JSON 头 + 可选二进制):
         请求 {"op":"render","url":"rtsp://...","fresh":true,
                "tripwire":{...},"direction":"in","label":"ch1","boxes":[...]}
         响应 {"ok":true,"len":12345,"cached":false} + 紧跟 len 字节的 JPEG

用法:
    echo 'rtsp://...' | python3 scripts/snap_rtsp_frame.py --url - > out.jpg
    python3 scripts/snap_rtsp_frame.py --worker < worker.in > worker.out
"""
from __future__ import annotations

import argparse
import json
import os
import select
import sys
import time

# 抓一帧的上限(秒) —— 超时就放弃, 绝不让页面一直转圈
OPEN_TIMEOUT_MS = 4000
READ_TIMEOUT_MS = 4000

# ★ 叠加绘制的配色(BGR)
C_LINE = (0, 255, 0)        # 虚拟绊线: 亮绿
C_LINE_EDGE = (0, 0, 0)     # 描边: 黑(保证任何背景下都看得见)
C_ENDPOINT = (0, 255, 255)  # 端点: 黄
C_BOX = (255, 0, 255)       # 检测框: 紫
C_TEXT = (255, 255, 255)    # 文字: 白


# ===========================================================================
# 叠加绘制(C15) —— 纯函数, 单测可以直接传一张合成帧进来验像素
# ===========================================================================
def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _ascii_safe(s) -> str:
    """只留可打印 ASCII。

    ★ cv2.putText 用的是 Hershey 字体, 【画不了中文】—— 硬塞会画成一串
      问号, 比不画还难看。所以中文地点/车牌在画面上不显示, 只画能画的部分。
    """
    if s is None:
        return ""
    return "".join(ch for ch in str(s) if 32 <= ord(ch) < 127).strip()


def resolve_tripwire(tripwire, w: int, h: int):
    """把 tripwire 解析成画布内的像素坐标。解析不出来就返回 None。

    ★ 坐标语义(与画布尺寸无关, 两套并存):
      · 4 个数【全部】落在 [0,1]  -> 归一化坐标, 乘宽高;
      · 否则                        -> 像素坐标, 越界自动夹到 [0,W-1]/[0,H-1]。
      这么判是因为归一化那套(0.1/0.5/0.9)在像素画布上看起来也很合理,
      单看数值分不出来 —— 只能整体判定, 见单测 test_03。
    """
    if not isinstance(tripwire, dict):
        return None
    try:
        x1 = float(tripwire.get("x1"))
        y1 = float(tripwire.get("y1"))
        x2 = float(tripwire.get("x2"))
        y2 = float(tripwire.get("y2"))
    except (TypeError, ValueError):
        return None
    vals = (x1, y1, x2, y2)
    if any(v != v for v in vals):        # NaN
        return None
    if all(0.0 <= v <= 1.0 for v in vals):
        return (x1 * w, y1 * h, x2 * w, y2 * h)
    return (_clamp(x1, 0, w - 1), _clamp(y1, 0, h - 1),
            _clamp(x2, 0, w - 1), _clamp(y2, 0, h - 1))


def _put_text(img, text, org, scale, color):
    """带黑描边的文字 —— 保证任何背景下都读得清。"""
    import cv2

    if not text:
        return
    th = max(1, int(round(scale * 2)))
    cv2.putText(img, text, (org[0] + th, org[1] + th),
                cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), th + 2, cv2.LINE_AA)
    cv2.putText(img, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, color, th, cv2.LINE_AA)


def draw_overlay(frame, tripwire=None, direction="", label="", boxes=None):
    """在 frame 上叠加虚拟绊线/方向/通道标识/检测框, 返回【新图】(不改原图)。

    ★ 纯函数: 不碰全局状态、不读文件、不开网络 —— 单测可以拿一张合成帧
      直接调, 然后验像素。
    ★ 绝不伪造框: boxes 里有什么就画什么, 没有就一个框都不画。
      (调用方负责只喂【真实】检测框 —— 见 hub_inputs.py 的 box 提取。)
    ★ 格式非法/为空 -> 退化成"只画通道标识", 不崩、不画线。
    """
    import cv2

    if frame is None:
        return frame
    out = frame.copy()
    try:
        h, w = out.shape[:2]
    except (AttributeError, ValueError):
        return out
    if w <= 0 or h <= 0:
        return out

    scale = max(1.0, min(w, h) / 480.0)
    th = max(1, int(3 * scale))
    font = max(0.35, 0.5 * scale)

    # ---- ① 虚拟绊线 ----
    pts = resolve_tripwire(tripwire, w, h)
    if pts:
        p1 = (int(round(pts[0])), int(round(pts[1])))
        p2 = (int(round(pts[2])), int(round(pts[3])))
        cv2.line(out, p1, p2, C_LINE_EDGE, th * 2 + 2, cv2.LINE_AA)
        cv2.line(out, p1, p2, C_LINE, th, cv2.LINE_AA)
        r = max(3, int(7 * scale))
        for p in (p1, p2):
            cv2.circle(out, p, r, C_LINE_EDGE, -1, cv2.LINE_AA)
            cv2.circle(out, p, max(1, r - 2), C_ENDPOINT, -1, cv2.LINE_AA)
        mid = ((p1[0] + p2[0]) // 2, (p1[1] + p2[1]) // 2)
        _put_text(out, _ascii_safe(direction).upper(),
                  (mid[0] + 6, mid[1] - 6), font, C_ENDPOINT)

    # ---- ② 通道标识(左上角) ----
    tag = _ascii_safe(label)
    if tag:
        _put_text(out, tag, (max(2, int(8 * scale)), max(2, int(18 * scale))),
                  font, C_TEXT)

    # ---- ③ 真实检测框(调用方给什么画什么, 绝不编造) ----
    for b in (boxes or []):
        if not isinstance(b, dict):
            continue
        try:
            bx = int(round(float(b.get("x", 0))))
            by = int(round(float(b.get("y", 0))))
            bw = int(round(float(b.get("w", 0))))
            bh = int(round(float(b.get("h", 0))))
        except (TypeError, ValueError):
            continue
        if bw <= 0 or bh <= 0:
            continue
        x1 = _clamp(bx, 0, w - 1)
        y1 = _clamp(by, 0, h - 1)
        x2 = _clamp(bx + bw, 0, w - 1)
        y2 = _clamp(by + bh, 0, h - 1)
        cv2.rectangle(out, (x1, y1), (x2, y2), C_LINE_EDGE, th * 2 + 2, cv2.LINE_AA)
        cv2.rectangle(out, (x1, y1), (x2, y2), C_BOX, th, cv2.LINE_AA)
        blbl = _ascii_safe(b.get("label") or "")
        if blbl:
            _put_text(out, blbl, (x1, max(10, y1 - 4)), font * 0.9, C_BOX)
    return out


# ===========================================================================
# 抓帧
# ===========================================================================
def grab_frame(url: str):
    """抓一帧, 返回原始 BGR 帧; 失败返回 None。"""
    try:
        import cv2
    except ImportError:
        print("[snap] 没有 OpenCV(cv2), 抓不了帧", file=sys.stderr)
        return None
    cap = None
    try:
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        try:
            cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, OPEN_TIMEOUT_MS)
            cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, READ_TIMEOUT_MS)
        except Exception:  # noqa: BLE001  —— 老版本 OpenCV 没有这两个属性
            pass
        if not cap.isOpened():
            print(f"[snap] 打不开: {url}", file=sys.stderr)
            return None
        ok, frame = cap.read()
        if not ok or frame is None:
            print("[snap] 没读到帧", file=sys.stderr)
            return None
        return frame
    except Exception as e:  # noqa: BLE001
        print(f"[snap] 抓帧异常: {e}", file=sys.stderr)
        return None
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass


def grab(url: str, timeout: float = 8.0):
    """抓一帧, 返回 JPEG 字节; 失败返回 None(老接口, 行为不变)。"""
    frame = grab_frame(url)
    if frame is None:
        return None
    import cv2
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    if not ok:
        return None
    return buf.tobytes()


# ===========================================================================
# stdin 规格解析(C15: 纯 URL 文本 或 JSON)
# ===========================================================================
def read_spec(url_arg: str) -> dict:
    """读出抓帧规格。

    · --url 给的是普通地址 -> 直接用它(不叠加)。
    · --url "-" -> 从 stdin 读:
        - 第一行是 "{" 开头 -> 当 JSON 规格读(可多行);
        - 否则 -> 老行为: 第一行就是 URL(纯文本, 不叠加)。
    """
    if url_arg and url_arg != "-":
        return {"url": url_arg}
    data = sys.stdin.read()
    text = (data or "").strip()
    if not text:
        return {"url": ""}
    if text.startswith("{"):
        try:
            spec = json.loads(text)
        except ValueError:
            return {"url": ""}
        if not isinstance(spec, dict):
            return {"url": ""}
        return spec
    # 老行为: 第一行就是 URL(后面可能还有别的行, 忽略)
    return {"url": text.splitlines()[0].strip()}


def encode_jpeg(frame, quality: int = 80) -> bytes:
    import cv2
    ok, buf = cv2.imencode(".jpg", frame,
                            [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        return b""
    return buf.tobytes()


# ===========================================================================
# 常驻 worker(C15) —— 保持 RTSP 连接打开, 按请求抓帧/叠加/编码
# ===========================================================================
def _reply(obj: dict) -> None:
    """回一行 JSON 头(worker 的 stdout 上只走二进制协议, 别混 printf)。"""
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
    sys.stdout.buffer.flush()


def _worker_render(req: dict, state: dict, cv2) -> None:
    url = (req.get("url") or "").strip()
    if not url:
        _reply({"ok": False, "error": "缺 url"})
        return
    st = state.get(url)
    if st is None:
        st = {"cap": None, "frame": None, "ts": 0.0}
        state[url] = st

    fresh = bool(req.get("fresh"))
    if fresh or st["frame"] is None:
        frame, err = _worker_read(st, url, cv2)
        if frame is None:
            _reply({"ok": False, "error": err})
            return
        st["frame"] = frame
        st["ts"] = time.monotonic()

    out = draw_overlay(st["frame"],
                       tripwire=req.get("tripwire"),
                       direction=req.get("direction") or "",
                       label=req.get("label") or "",
                       boxes=req.get("boxes"))
    data = encode_jpeg(out, int(req.get("quality") or 80))
    if not data:
        _reply({"ok": False, "error": "JPEG 编码失败"})
        return
    _reply({"ok": True, "len": len(data),
            "w": int(out.shape[1]), "h": int(out.shape[0])})
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def _worker_read(st: dict, url: str, cv2):
    """从【已经打开】的连接读一帧; 断了就重连一次。"""
    cap = st.get("cap")
    if cap is None:
        cap = _worker_open(url, cv2)
        if cap is None:
            return None, "打不开 RTSP 地址"
        st["cap"] = cap
    ok, frame = cap.read()
    if not ok or frame is None:
        # 流断了: 丢掉旧连接, 重开一次再试
        try:
            cap.release()
        except Exception:  # noqa: BLE001
            pass
        cap = _worker_open(url, cv2)
        if cap is None:
            st["cap"] = None
            return None, "重连失败"
        st["cap"] = cap
        ok, frame = cap.read()
        if not ok or frame is None:
            return None, "没读到帧"
    return frame, ""


def _worker_open(url: str, cv2):
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    try:
        cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, OPEN_TIMEOUT_MS)
        cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, READ_TIMEOUT_MS)
    except Exception:  # noqa: BLE001
        pass
    if not cap.isOpened():
        try:
            cap.release()
        except Exception:  # noqa: BLE001
            pass
        return None
    return cap


def worker_main(idle_seconds: float = 20.0) -> int:
    """常驻 worker 主循环(协议见文件头)。

    ★ 空闲 idle_seconds 秒没有请求就自己退出 —— 这样 RTSP 连接会被放掉,
      预览关掉以后不会一直占着中继的一个客户端连接(也不会一直占着内存)。
      池那边下次用到时重新拉起来, 首帧的"开连接"代价只付一次。
    ★ 用 os.read + select 自己读行, 不用 sys.stdin.readline():
      带缓冲的 readline 会在缓冲里还有数据时【不】让 select 报可读,
      空闲超时就会被误判。
    """
    try:
        import cv2
    except ImportError:
        print("[snap] 没有 OpenCV(cv2), worker 起不来", file=sys.stderr)
        return 2
    state = {}
    buf = b""
    fd = sys.stdin.fileno()
    while True:
        if b"\n" not in buf:
            r, _, _ = select.select([fd], [], [], idle_seconds)
            if not r:
                break                       # 空闲超时 -> 自己退出
            chunk = os.read(fd, 65536)
            if not chunk:
                break                       # 对端关了
            buf += chunk
        line, _, buf = buf.partition(b"\n")
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            _reply({"ok": False, "error": "请求不是合法 JSON"})
            continue
        if not isinstance(req, dict):
            _reply({"ok": False, "error": "请求必须是 JSON 对象"})
            continue
        try:
            _worker_render(req, state, cv2)
        except Exception as e:  # noqa: BLE001
            _reply({"ok": False, "error": f"{type(e).__name__}: {e}"})
    # 退出前把 RTSP 连接放掉
    for st in state.values():
        cap = st.get("cap")
        if cap is not None:
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass
    return 0


# ===========================================================================
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="", help="RTSP 地址; '-' 表示从 stdin 读")
    ap.add_argument("--out", default="", help="输出文件; 不给就写 stdout")
    ap.add_argument("--worker", action="store_true",
                    help="常驻 worker 模式(保持 RTSP 连接打开, 按请求出帧)")
    args = ap.parse_args()

    if args.worker:
        return worker_main()

    spec = read_spec(args.url)
    url = (spec.get("url") or "").strip()
    if not url:
        print("[snap] 没有地址", file=sys.stderr)
        return 2

    frame = grab_frame(url)
    if frame is None:
        return 1
    # ★ 只有规格里【带了】叠加参数才画 —— 纯 URL 的老用法逐字节不变
    if (spec.get("tripwire") or spec.get("boxes")
            or spec.get("direction") or spec.get("label")):
        frame = draw_overlay(frame,
                             tripwire=spec.get("tripwire"),
                             direction=spec.get("direction") or "",
                             label=spec.get("label") or "",
                             boxes=spec.get("boxes"))
    data = encode_jpeg(frame, int(spec.get("quality") or 80))
    if not data:
        return 1
    if args.out:
        with open(args.out, "wb") as f:
            f.write(data)
    else:
        sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
