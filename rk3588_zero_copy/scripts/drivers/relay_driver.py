#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""relay_driver.py —— 抬杆继电器驱动 + 四重安全联锁(纯标准库)

★ 联锁是本文件的核心: 【任何一条不满足就不抬杆】, 宁可不放行也不能误抬。

  ① 通道三开关全开    detect_enabled && count_enabled && barrier_enabled
  ② 有效过线方向匹配  事件方向必须等于该通道配置的方向(in/out)
  ③ 防砸车冷却锁      同一 (channel_id, track_id) 在冷却窗口(默认 5.0 秒)内
                      【只放行一次】—— 同一辆车压线多次不会反复抬杆
  ④ 固定脉冲后强制断开  闭合 500ms 后【无条件断开】, 任何异常路径都保证落杆

★ 传输方式:
    dry-run —— 只打日志, 不发任何字节(单测与无硬件环境用)
    rs485  —— 串口(/dev/ttyUSB0 之类), 裸模式 8N1
    usb    —— 与 rs485 同路径(USB 转串口继电器板)

★ 继电器协议:
    本仓库里【没有】既有的继电器实现(grep 过: src/、scripts/ 都没有),
    所以这里定义一个【最小且可配置】的字节协议:
        发出 1 字节:  通道号(1..4) + 0x00 = 闭合(抬杆) / 0x01 = 断开(落杆)
    ★ 这一处字节约定【必须按实际继电器板核对】—— 命令字映射在
      `command_map` 参数里暴露出来, 换板子只改配置不改代码。

用法:
    python3 scripts/drivers/relay_driver.py --dry-run --channel ch1 \\
        --track 42 --direction in
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time

# 继电器命令字: 0x00 = 闭合(抬杆), 0x01 = 断开(落杆)
CMD_CLOSE = 0x00
CMD_OPEN = 0x01

DEFAULT_PULSE_MS = 500
DEFAULT_COOLDOWN_SEC = 5.0


class _SerialTransport:
    """串口(裸模式 8N1), 与 led_driver._Rs485Transport 同样的设置。"""

    def __init__(self, port: str, baud: int = 9600):
        self.port, self.baud = port, baud
        self.fd = -1

    def open(self) -> bool:
        if self.fd >= 0:
            return True
        try:
            import termios
        except ImportError:
            return False
        try:
            self.fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
        except OSError:
            self.fd = -1
            return False
        try:
            tio = termios.tcgetattr(self.fd)
            tio[0] = 0
            tio[1] = 0
            tio[2] |= termios.CLOCAL | termios.CREAD
            tio[2] &= ~termios.CSTOPB
            tio[2] &= ~termios.PARENB
            tio[2] &= ~termios.CSIZE
            tio[2] |= termios.CS8
            speed = {9600: termios.B9600, 19200: termios.B19200,
                     38400: termios.B38400, 57600: termios.B57600,
                     115200: termios.B115200}.get(self.baud, termios.B9600)
            tio[4] = speed
            tio[5] = speed
            tio[6][termios.VMIN] = 0
            tio[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, tio)
            termios.tcflush(self.fd, termios.TCIOFLUSH)
            return True
        except Exception:
            self.close()
            return False

    def write(self, data: bytes) -> bool:
        if self.fd < 0 and not self.open():
            return False
        try:
            n = 0
            while n < len(data):
                n += os.write(self.fd, data[n:])
            return True
        except OSError:
            self.close()
            return False

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1


class _DryRunTransport:
    def __init__(self, **kwargs):
        self.frames = []

    def open(self) -> bool:
        return True

    def write(self, data: bytes) -> bool:
        self.frames.append(data)
        print(f"[relay:dry-run] 发出 {len(data)} 字节: {data.hex()}", flush=True)
        return True

    def close(self) -> None:
        pass


class RelayDriver:
    """抬杆继电器驱动(带四重安全联锁)。

    联锁状态是线程安全的: 冷却锁用一把锁保护, 避免同一辆车并发事件
    同时通过冷却检查(那会把"只抬一次"变成"抬两次")。
    """

    def __init__(self, transport: str = "dry-run", serial_port: str = "",
                 baud: int = 9600, pulse_ms: int = DEFAULT_PULSE_MS,
                 cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
                 command_map=None):
        self.transport_name = transport
        # ★ B5: 把端口【留成属性】—— 以前只有 transport_name, 现场想确认
        #   "到底传进来的是哪个串口"都没地方看。
        self.serial_port = serial_port
        self.pulse_ms = int(pulse_ms)
        self.cooldown_sec = float(cooldown_sec)
        # command_map: {"ch1": {"close": b"\\x01\\x00", "open": b"\\x01\\x01"}, ...}
        self.command_map = command_map or {}
        if transport == "dry-run":
            self.t = _DryRunTransport()
        else:
            self.t = _SerialTransport(serial_port, baud)
        self._lock = threading.Lock()
        # ★ C8: 关闭标志与在途脉冲线程 —— 退出时要先落杆, 且不能有新的脉冲
        #   在"落杆之后"又把杆吸合上去。
        self._closing = False
        self._pulse_threads = []
        self._last_fire = {}          # (channel_id, track_id) -> 时间戳
        self._pulses = []             # (闭合时刻, 断开时刻) —— 实测脉冲时长用
        self._stats = {"triggered": 0, "refused": 0,
                       "refused_by": {}}

    # -- 联锁判定(不抬杆时返回原因) --
    def _check_interlock(self, channel_id: str, track_id, direction: str,
                         channel_cfg: dict) -> str:
        """返回空串表示放行; 否则返回拒绝原因。"""
        if not channel_cfg.get("detect_enabled", True):
            return "detect_enabled=false"
        if not channel_cfg.get("count_enabled", True):
            return "count_enabled=false"
        if not channel_cfg.get("barrier_enabled", True):
            return "barrier_enabled=false"
        want = channel_cfg.get("direction")
        if want and direction and direction != want:
            return f"方向不匹配(事件={direction} 通道={want})"
        key = (channel_id, str(track_id))
        now = time.monotonic()
        with self._lock:
            last = self._last_fire.get(key)
            if last is not None and (now - last) < self.cooldown_sec:
                return (f"冷却锁: 同 (channel_id={channel_id}, track_id={track_id}) "
                        f"{self.cooldown_sec - (now - last):.2f}s 内已抬过")
        return ""

    def _mark_fired(self, channel_id: str, track_id) -> None:
        with self._lock:
            self._last_fire[(channel_id, str(track_id))] = time.monotonic()

    # -- 底层命令 --
    def _bytes_for(self, channel_id: str, action: str) -> bytes:
        entry = self.command_map.get(channel_id)
        if entry:
            return entry[action]
        idx = channel_id[2:] if channel_id.startswith("ch") else channel_id
        try:
            n = int(idx)
        except ValueError:
            n = 1
        return bytes([n, CMD_CLOSE if action == "close" else CMD_OPEN])

    def _write(self, channel_id: str, action: str) -> bool:
        return self.t.write(self._bytes_for(channel_id, action))

    # -- 上层 --
    def trigger(self, channel_id: str, track_id, direction: str,
                channel_cfg: dict) -> dict:
        """尝试抬杆。

        返回: {"ok": bool, "reason": str, "pulse_ms": int}
        ★ 联锁判定与冷却占位【同步】做完(必须), 脉冲本身【异步】执行 ——
          脉冲要占用 500 ms, 放在调用线程里会把 HTTP 响应拖到 500 ms
          (实测踩到: /api/simulate/pass 响应 507ms, 违反"单次响应 < 100ms")。
        ★ ④ 固定脉冲后【强制断开】: 脉冲线程的 finally 里一定落杆。
        """
        reason = self._check_interlock(channel_id, track_id, direction, channel_cfg)
        if reason:
            self._stats["refused"] += 1
            key = reason.split("(")[0].strip()
            self._stats["refused_by"][key] = self._stats["refused_by"].get(key, 0) + 1
            return {"ok": False, "reason": reason, "pulse_ms": 0}

        # 先占冷却锁: 并发的同车事件在脉冲还没结束时就得被挡住
        self._mark_fired(channel_id, track_id)
        self._stats["triggered"] += 1
        th = threading.Thread(target=self._pulse, args=(channel_id,), daemon=True)
        with self._lock:
            if self._closing:
                # ★ C8: 正在关闭就不许再抬杆了 —— 否则刚落下的杆又会被吸合
                return {"ok": False, "reason": "正在关闭, 不再抬杆", "pulse_ms": 0}
            self._pulse_threads.append(th)
        th.start()
        return {"ok": True, "reason": "", "pulse_ms": self.pulse_ms}

    def _pulse(self, channel_id: str) -> None:
        """闭合 -> 固定脉冲 -> 强制断开。"""
        t0 = time.monotonic()
        try:
            self._write(channel_id, "close")
            time.sleep(self.pulse_ms / 1000.0)
        finally:
            # ④ 强制落杆(即使上面抛异常)
            try:
                self._write(channel_id, "open")
            except Exception:  # noqa: BLE001
                pass
            self._pulses.append((t0, time.monotonic()))
            with self._lock:
                me = threading.current_thread()
                if me in self._pulse_threads:
                    self._pulse_threads.remove(me)

    def stats(self) -> dict:
        return dict(self._stats)

    def force_release(self) -> bool:
        """强制落杆(幂等): 等在途脉冲收尾, 再给 4 个通道各发一帧断开。

        ★ C8(2026-11-30): 退出时若正处在 500 ms 脉冲的【吸合】态,
          光 close() 串口是不够的 —— 吸合的继电器会被留在"闭合"状态,
          门就一直开着; 而 _pulse 线程的 finally 想补发断开帧时串口已关,
          那一帧写不出去, 于是永远落不下来。
        ★ 为什么要【等在途脉冲】: 不等的话, 在途脉冲可能在我们的"落杆"之后
          才写"吸合", 门就又留在开着的状态。所以先 join, 再落杆。
        ★ 幂等: 重复调用安全。
        """
        with self._lock:
            self._closing = True
            threads = list(self._pulse_threads)
        deadline = time.monotonic() + (self.pulse_ms / 1000.0) + 0.5
        for th in threads:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            th.join(timeout=left)
        ok = True
        for i in (1, 2, 3, 4):
            try:
                self._write(f"ch{i}", "open")
            except Exception:  # noqa: BLE001
                ok = False
        return ok

    def close(self) -> None:
        """关串口前【先强制落杆】(幂等)—— 顺序不能反。"""
        try:
            self.force_release()
        except Exception:  # noqa: BLE001
            pass
        self.t.close()


def install_exit_handler() -> None:
    """让 SIGTERM 也走【正常的收尾流程】(也就是调用方的 finally)。

    ★ C8(2026-11-30): 默认 SIGTERM 会直接杀掉进程, 什么都不跑 ——
      于是正在吸合的继电器被留在"闭合"状态, 门一直开着, 而在途脉冲
      线程的 finally 想补发断开帧时串口已经关了, 那一帧永远写不出去。
      装上这个处理器后, SIGTERM 会抛 SystemExit, 调用方的 finally 就会
      跑起来 -> relay.close() -> force_release() -> 落杆。
    ★ 放在本模块: "退出时必须落杆"本来就是继电器安全的一部分。
    """
    import signal
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--transport", choices=("dry-run", "rs485", "usb"),
                    default="dry-run")
    ap.add_argument("--serial-port", default="/dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=9600)
    ap.add_argument("--channel", default="ch1")
    ap.add_argument("--track", default="42")
    ap.add_argument("--direction", default="in")
    ap.add_argument("--pulse-ms", type=int, default=DEFAULT_PULSE_MS)
    ap.add_argument("--cooldown-sec", type=float, default=DEFAULT_COOLDOWN_SEC)
    # ★ C1: --dry-run 是 --transport dry-run 的别名 —— 本文件头部的用法示例
    #   写的就是 --dry-run, 以前照抄会直接 exit 2(unrecognized arguments)。
    ap.add_argument("--dry-run", action="store_true",
                    help="等价 --transport dry-run(只打日志, 不发字节)")
    args = ap.parse_args()
    if args.dry_run:
        args.transport = "dry-run"

    d = RelayDriver(transport=args.transport, serial_port=args.serial_port,
                    baud=args.baud, pulse_ms=args.pulse_ms,
                    cooldown_sec=args.cooldown_sec)
    cfg = {"detect_enabled": True, "count_enabled": True,
           "barrier_enabled": True, "direction": args.direction}
    r = d.trigger(args.channel, args.track, args.direction, cfg)
    print(r)
    d.close()
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
