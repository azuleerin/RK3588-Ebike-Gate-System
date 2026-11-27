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

用法:
    echo 'rtsp://...' | python3 scripts/snap_rtsp_frame.py --url - > out.jpg
"""
from __future__ import annotations

import argparse
import sys

# 抓一帧的上限(秒) —— 超时就放弃, 绝不让页面一直转圈
OPEN_TIMEOUT_MS = 4000
READ_TIMEOUT_MS = 4000


def grab(url: str, timeout: float = 8.0):
    """抓一帧, 返回 JPEG 字节; 失败返回 None。"""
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
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        if not ok:
            return None
        return buf.tobytes()
    except Exception as e:  # noqa: BLE001
        print(f"[snap] 抓帧异常: {e}", file=sys.stderr)
        return None
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True, help="RTSP 地址; '-' 表示从 stdin 读")
    ap.add_argument("--out", default="", help="输出文件; 不给就写 stdout")
    args = ap.parse_args()
    url = args.url
    if url == "-":
        url = sys.stdin.readline().strip()
    if not url:
        print("[snap] 没有地址", file=sys.stderr)
        return 2
    data = grab(url)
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
