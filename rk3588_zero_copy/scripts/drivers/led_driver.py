#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""led_driver.py —— 门禁 LED 屏驱动(纯标准库)

★ 协议【完全对齐】仓库里既有的 C++ 实现 src/led_serial.cc + include/rk/led_serial.h
  (头文件里写明: "协议移植自 Python 侧 led_controller.py(同项目内)",
   那个 Python 文件现在不在仓库里, 所以以 C++ 版为准, 帧格式逐字节一致)。

  [通用指令帧]
    AA 55 | 流水号(2) | 地址(0x64) | 保留(2) | 命令字 | 长度(2,高在前)
          | 数据 | CRC16(2,高在前) | AF
    CRC16 = 标准 Modbus(poly 0xA001, init 0xFFFF), 计算范围是
    [流水号 .. 数据末尾 + 2 字节校验占位], 高字节在前。

  [临显指令 0x27 的数据区]
    控制字1=行号 | 控制字2=时长(秒, 0=长期) | 控制字3=颜色 | 控制字4=0
    | GBK 文本(协议上限 60 字节 / 30 个汉字)

  [语音合成帧 0xFD]
    FD | 数据区长度(2,高在前) | 0x01=语音合成 | 0x01=GBK编码 | GBK 文本
    (这类帧不需要 AA55 包头, 不需要 CRC 和 AF)

★ 两种传输方式:
    tcp    —— LED 控制卡走网络(默认只听/连 127.0.0.1)
    rs485  —— 走串口(/dev/ttyUSB0 之类), 裸模式 8N1
    dry-run—— 只打日志, 不发任何字节(单测与无硬件环境用)

★ 超时: TCP 连接与收发一律 <= 300 ms —— 外设永远不能拖住主流程。

用法:
    python3 scripts/drivers/led_driver.py --dry-run --text "东门 欢迎光临"
"""
from __future__ import annotations

import argparse
import socket
import sys
import time

# ---- 协议常量(与 led_serial.h 一一对应) ----
PACKET_HEAD = b"\xAA\x55"
PACKET_TAIL = b"\xAF"
DEVICE_ADDR = 0x64
TTS_HEAD = 0xFD
TTS_CMD_SPEAK = 0x01
TTS_ENC_GBK = 0x01

CMD_SHOW_TEXT = 0x27
CMD_CANCEL_TEMP = 0x21
CMD_PLAY_VOICE = 0x22
CMD_SET_VOLUME = 0xF0

COLOR_RED = 1
COLOR_GREEN = 2
COLOR_YELLOW = 3

ROW_FIRST = 1
TEXT_MAX_BYTES = 60          # 协议上限 60 字节(30 个汉字)
TTS_MAX_FRAME = 255

DEFAULT_TIMEOUT = 0.3        # ★ 300 ms —— 外设不许拖住主流程


def crc16(data: bytes, init: int = 0xFFFF) -> int:
    """标准 Modbus CRC16(poly 0xA001)。与 led_serial.cc 的 crc16() 逐位等价。"""
    crc = init & 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def to_gbk(text: str) -> bytes:
    """UTF-8 文本 -> GBK。GBK 不支持的字符用 GB18030 兜底(仍是中文控制卡能显示的)。"""
    try:
        return text.encode("gbk")
    except UnicodeEncodeError:
        return text.encode("gb18030", errors="replace")


def build_packet(cmd: int, data: bytes, seq: int = 0) -> bytes:
    """组一帧通用指令(与 LedSerial::build_packet 逐字节一致)。"""
    body = bytearray()
    body += bytes([(seq >> 8) & 0xFF, seq & 0xFF])
    body += bytes([DEVICE_ADDR, 0x00, 0x00])
    body += bytes([cmd & 0xFF])
    body += bytes([(len(data) >> 8) & 0xFF, len(data) & 0xFF])
    body += data
    body += b"\x00\x00"                      # CRC 占位
    crc = crc16(bytes(body))
    body[-2] = (crc >> 8) & 0xFF            # 高字节在前
    body[-1] = crc & 0xFF
    return PACKET_HEAD + bytes(body) + PACKET_TAIL


def build_show_text_frame(text: str, duration_sec: int = 10, row: int = ROW_FIRST,
                          color: int = COLOR_RED, seq: int = 0) -> bytes:
    """临显一行的帧。"""
    gbk = to_gbk(text)
    if len(gbk) > TEXT_MAX_BYTES:
        gbk = gbk[:TEXT_MAX_BYTES]           # 协议上限, 超出部分截断
    data = bytes([row & 0xFF, duration_sec & 0xFF, color & 0xFF, 0x00]) + gbk
    return build_packet(CMD_SHOW_TEXT, data, seq)


def build_tts_frame(text: str) -> bytes:
    """语音合成帧(0xFD 开头)。"""
    gbk = to_gbk(text)
    data_area = bytes([TTS_CMD_SPEAK, TTS_ENC_GBK]) + gbk
    frame = bytearray([TTS_HEAD])
    frame += bytes([(len(data_area) >> 8) & 0xFF, len(data_area) & 0xFF])
    frame += data_area
    if len(frame) > TTS_MAX_FRAME:
        return b""                            # 交给调用方报错
    return bytes(frame)


# ---------------------------------------------------------------------------
# 传输层
# ---------------------------------------------------------------------------
class _TcpTransport:
    def __init__(self, host: str, port: int, timeout: float = DEFAULT_TIMEOUT):
        self.host, self.port, self.timeout = host, port, timeout
        self.sock = None

    def open(self) -> bool:
        try:
            self.sock = socket.create_connection((self.host, self.port),
                                                timeout=self.timeout)
            self.sock.settimeout(self.timeout)
            return True
        except OSError:
            self.sock = None
            return False

    def write(self, data: bytes) -> bool:
        if self.sock is None and not self.open():
            return False
        try:
            self.sock.sendall(data)
            return True
        except OSError:
            self.close()
            return False

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


class _Rs485Transport:
    """串口(裸模式 8N1)。与 led_serial.cc 的 open() 同样的设置。"""

    def __init__(self, port: str, baud: int = 9600, timeout: float = DEFAULT_TIMEOUT):
        self.port, self.baud, self.timeout = port, baud, timeout
        self.fd = -1

    def open(self) -> bool:
        if self.fd >= 0:
            return True
        try:
            import fcntl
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
            tio[0] = 0                            # iflag: 裸模式
            tio[1] = 0                            # oflag
            tio[2] = tio[2] | termios.CLOCAL | termios.CREAD
            tio[2] &= ~termios.CSTOPB
            tio[2] &= ~termios.PARENB
            tio[2] &= ~termios.CSIZE
            tio[2] |= termios.CS8                 # 8 位
            speed = {9600: termios.B9600, 19200: termios.B19200,
                     38400: termios.B38400, 57600: termios.B57600,
                     115200: termios.B115200}.get(self.baud, termios.B9600)
            tio[4] = speed                       # ispeed
            tio[5] = speed                       # ospeed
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
        print(f"[led:dry-run] 发出 {len(data)} 字节: {data.hex()}", flush=True)
        return True

    def close(self) -> None:
        pass


import os  # noqa: E402  (放最后是为了上面 _Rs485Transport 里能用)


# ---------------------------------------------------------------------------
# 车牌补全 + 4 行上屏模板
# ---------------------------------------------------------------------------
def _is_cjk(ch: str) -> bool:
    return "一" <= ch <= "鿿"


def complete_plate(plate: str, default_prefix: str = "苏N") -> str:
    """残缺车牌自动补前缀。

    ★ 现场的检测器经常只报出【省简称缺失】的车牌(例如 "A339058",
      正常应该是 "苏N" 打头)。规则:
        · 第一个字符是汉字 -> 认为省份简称在, 原样保留(去掉多余的 "·")
        · 第一个字符不是汉字 -> 补上默认前缀, 中间用 "·" 分隔
    """
    p = (plate or "").strip().replace("·", "").replace(" ", "")
    if not p:
        return default_prefix
    if _is_cjk(p[0]):
        return p
    return f"{default_prefix}·{p}"


def build_display(location: str, plate: str, direction: str, counts: dict,
                  default_prefix: str = "苏N") -> list:
    """4 行上屏模板: 地点 / 车牌 / 通行提示 / 今日进出计数。"""
    full = complete_plate(plate, default_prefix)
    if direction == "in":
        tip = "欢迎光临"
    elif direction == "out":
        tip = "一路平安"
    else:
        tip = "请通行"
    total_in = int(counts.get("in", 0))
    total_out = int(counts.get("out", 0))
    return [
        f"地点: {location}",
        f"车牌: {full}",
        f"提示: {tip}",
        f"今日 进{total_in} 出{total_out}",
    ]


# ---------------------------------------------------------------------------
class LedDriver:
    """门禁 LED 屏驱动。

    用法:
        d = LedDriver(transport="dry-run")
        d.send_lines(*build_display("东门", "A339058", "in", {"in": 3, "out": 1}))
    """

    def __init__(self, transport: str = "dry-run", host: str = "127.0.0.1",
                 port: int = 0, serial_port: str = "", baud: int = 9600,
                 timeout: float = DEFAULT_TIMEOUT):
        self.transport_name = transport
        self.seq = 0
        if transport == "tcp":
            self.t = _TcpTransport(host, port, timeout)
        elif transport == "rs485":
            self.t = _Rs485Transport(serial_port, baud, timeout)
        else:
            self.t = _DryRunTransport()

    # -- 底层 --
    def _send(self, frame: bytes) -> bool:
        if not frame:
            return False
        ok = self.t.write(frame)
        self.seq = (self.seq + 1) & 0xFFFF
        return ok

    def show_text(self, text: str, duration_sec: int = 10, row: int = ROW_FIRST,
                  color: int = COLOR_RED) -> bool:
        """屏幕临显一行。"""
        return self._send(build_show_text_frame(text, duration_sec, row, color, self.seq))

    def speak(self, text: str) -> bool:
        """语音播报一句。"""
        frame = build_tts_frame(text)
        if not frame:
            print("[led] TTS 帧超长, 已丢弃", file=sys.stderr)
            return False
        time.sleep(0.06)              # 与 C++ 版一致: 指令之间至少留 60ms
        return self.t.write(frame)

    # -- 上层 --
    def send_lines(self, l1: str, l2: str, l3: str, l4: str,
                   duration_sec: int = 10) -> bool:
        """一次性上屏 4 行(地点/车牌/提示/计数)。

        ★ 行号从 ROW_FIRST 起, 按行递增; 颜色按行区分:
          地点=红, 车牌=黄, 提示=绿, 计数=绿。
        """
        rows = [(l1, COLOR_RED), (l2, COLOR_YELLOW),
                (l3, COLOR_GREEN), (l4, COLOR_GREEN)]
        ok = True
        for i, (text, color) in enumerate(rows):
            ok = self.show_text(text, duration_sec, ROW_FIRST + i, color) and ok
        return ok

    def close(self) -> None:
        self.t.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--transport", choices=("dry-run", "tcp", "rs485"),
                    default="dry-run")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--serial-port", default="")
    ap.add_argument("--baud", type=int, default=9600)
    ap.add_argument("--text", default="测试文本")
    ap.add_argument("--rows", type=int, default=1, help="上屏几行(文本按行切分)")
    ap.add_argument("--speak", action="store_true", help="同时发一条语音")
    args = ap.parse_args()

    d = LedDriver(transport=args.transport, host=args.host, port=args.port,
                  serial_port=args.serial_port, baud=args.baud)
    parts = args.text.split("\\n") if "\\n" in args.text else [args.text]
    lines = (parts + ["", "", "", ""])[:4]
    ok = d.send_lines(*lines)
    if args.speak:
        d.speak(args.text)
    d.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
