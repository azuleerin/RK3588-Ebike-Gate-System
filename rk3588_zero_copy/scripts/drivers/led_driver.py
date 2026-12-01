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
import re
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


def to_gbk(text: str, strict: bool = True):
    """UTF-8 文本 -> GBK 字节。

    ★ C7(2026-11-30): 与 src/led_serial.cc 的 LedSerial::utf8_to_gbk 对齐。
      C++ 那边是 iconv 严格转 GBK, 转不了就【不发送】并返回 false;
      Python 以前却是 "gbk 失败 -> gb18030 + errors='replace'" —— 把编不进去的
      字符悄悄换成 "?" 发出去, 屏幕上出现乱码, 而驱动还报"发送成功"。
      现在默认严格(strict=True): 编不进去返回 None, 由调用方告警并拒绝发包。
      ★ strict=False 时才退回 gb18030(replace), 仅供"尽力显示"的场合。
      ★ C++ 侧是冻结文件, 只在 Python 侧对齐 —— 行为向 C++ 看齐, 不改 C++。
    """
    try:
        return text.encode("gbk")
    except UnicodeEncodeError:
        if strict:
            return None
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
    """临显一行的帧。★ 转不成 GBK 时返回空字节(= 拒绝发包)。"""
    gbk = to_gbk(text)
    if gbk is None:
        return b""
    if len(gbk) > TEXT_MAX_BYTES:
        gbk = gbk[:TEXT_MAX_BYTES]           # 协议上限, 超出部分截断
    data = bytes([row & 0xFF, duration_sec & 0xFF, color & 0xFF, 0x00]) + gbk
    return build_packet(CMD_SHOW_TEXT, data, seq)


def build_tts_frame(text: str) -> bytes:
    """语音合成帧(0xFD 开头)。★ 转不成 GBK 时返回空字节(= 拒绝发包)。"""
    gbk = to_gbk(text)
    if gbk is None:
        return b""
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
# 车牌清洗 / 校验 / 补全 + 4 行上屏模板
# ---------------------------------------------------------------------------
# ★★★ 为什么要有这一层严格校验(2026-11-27 现场实测打出来的):
#
#   rk_gate 的 [车牌] 日志行是【每帧都可能打】的, 里面绝大多数是
#   【背景噪声被 OCR 认成了字】。2026-11-27 现场实测 168 条 [车牌] 行,
#   识别结果长这样:
#       [ch1] [车牌] track=1288 ... score=0.00 ... -> "。"
#       [ch3] [车牌] track=1222 ... score=0.34 ... -> "大"
#       [ch1] [车牌] track=1296 ... score=0.00 ... -> "aaar"
#   也就是说: "。" / "大" / "K" / "aaar" 这类【单标点、单零碎汉字、
#   背景噪点】都会流进业务中枢。
#   老逻辑 complete_plate() 见到非汉字开头就无脑补 "苏N" ->
#   屏幕上会冒出 "苏N。" 这种内容, 计数也被噪声顶起来。
#
# ★ 所以规则收紧成两条:
#   ① 【只有后缀合法时才补前缀】: 清洗后 5~7 位、且只含 [A-Z0-9] 才算合法。
#      "A339058" -> "苏N·A339058"(7 位, 合法)
#      "。" / "品" / "Ca" / "aaar" -> 一律判【无有效车牌】
#   ② 【判为无有效车牌时返回空串】, 由调用方显示 "未识别",
#      绝不允许把噪声补成 "苏N。" 上屏。
# ---------------------------------------------------------------------------
PLATE_UNKNOWN = "未识别"      # 无有效车牌时的上屏文案
PLATE_BODY_MIN = 5            # 车牌后缀最少 5 位
PLATE_BODY_MAX = 7            # 车牌后缀最多 7 位(新能源牌 8 位总长)
_PLATE_BODY_RE = re.compile(r"^[A-Z0-9]{%d,%d}$" % (PLATE_BODY_MIN, PLATE_BODY_MAX))
# 归一化时要抹掉的字符: 空白 + 我们自己显示时用的间隔号
_NOISE_CHARS = " \t\r\n　·•-"


def _is_cjk(ch: str) -> bool:
    return "一" <= ch <= "鿿"


def clean_plate(plate: str) -> str:
    """把 OCR 原始串清洗成【规范车牌候选】。

    ★ 只做三件事, 且都是"无损"的:
        ① 去掉空白与我们自己用的间隔号("·")  —— 它们不是车牌的一部分
        ② ASCII 字母转大写(OCR 常把 "a" 认成 "A")  —— 不影响汉字
        ③ 首尾去空白
    ★ 【不】做的事: 不删标点、不删汉字、不截断长度。
      那些都是"判为无效"的依据 —— 悄悄删掉会让噪声混进合法车牌。
    """
    p = plate or ""
    for ch in _NOISE_CHARS:
        p = p.replace(ch, "")
    return p.strip().upper()


def split_province(cleaned: str) -> tuple:
    """把清洗后的车牌串拆成 (省份简称, 车牌主体)。

    ★ 车牌的省份简称是【汉字 + 字母】两个字符(苏N / 京A / 粤B),
      主体是后面的 5~7 位。所以:
        "苏NA33905"  -> ("苏N", "A33905")
        "苏NA339058" -> ("苏N", "A339058")
        "苏N"        -> ("苏",  "N")      主体只有 1 位 -> 后面判无效
        "A339058"    -> ("",   "A339058") 没有省份 -> 可补前缀
    """
    if not cleaned or not _is_cjk(cleaned[0]):
        return "", cleaned
    body = cleaned[1:]
    # 省份简称的第二个字符是字母时, 把它算进省份里(剩下的才是主体)
    if len(body) >= 2 and body[0].isalpha():
        return cleaned[:2], body[1:]
    return cleaned[:1], body


def is_valid_plate(cleaned: str) -> bool:
    """严格车牌格式校验(输入必须已经过 clean_plate)。

    · 主体必须 5~7 位、且只含 [A-Z0-9]
    · 有省份简称时, 省份本身不参与长度计算(苏N + A33905 是合法的)
    · 没有省份简称时, 整串就是主体(可以补前缀)
    """
    if not cleaned:
        return False
    _prov, body = split_province(cleaned)
    return bool(_PLATE_BODY_RE.match(body))


def complete_plate(plate: str, default_prefix: str = "苏N") -> str:
    """残缺车牌自动补前缀 —— 【只在后缀合法时才补】。

    ★ 返回空串 = "无有效车牌", 调用方应显示 PLATE_UNKNOWN(未识别)。
      这是与老实现最大的区别: 老实现对任何非空输入都补前缀,
      于是噪声被补成了 "苏N。"。
    ★ 幂等: complete_plate(complete_plate(x)) == complete_plate(x)
      (带间隔号的写法会原样保留间隔号)
    """
    raw = plate or ""
    p = clean_plate(raw)
    if not p:
        return ""
    if _is_cjk(p[0]):
        # 省份简称已经在 —— 但主体不合规照样判无效(不"将就放行")
        if not is_valid_plate(p):
            return ""
        if "·" in raw and default_prefix and p.startswith(default_prefix):
            return default_prefix + "·" + p[len(default_prefix):]
        return p
    if not is_valid_plate(p):
        return ""
    return f"{default_prefix}·{p}"


def build_display(location: str, plate: str, direction: str, counts: dict,
                  default_prefix: str = "苏N") -> list:
    """4 行上屏模板: 地点 / 车牌 / 通行提示 / 今日进出计数。"""
    full = complete_plate(plate, default_prefix)
    plate_line = f"车牌: {full}" if full else f"车牌: {PLATE_UNKNOWN}"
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
        plate_line,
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
        # ★ B5: 把端口【留成属性】—— 以前只有 transport_name, 现场想确认
        #   "到底传进来的是哪个串口"都没地方看。
        self.serial_port = serial_port
        self.host = host
        self.port = port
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
        """屏幕临显一行。

        ★ C7: 转不成 GBK 就【拒绝发包】并告警 —— 与 C++ 的 show_text 一致
          (C++: utf8_to_gbk 失败 -> 打印告警 -> return false, 一个字节都不发)。
          以前 Python 会把编不进去的字符换成 "?" 悄悄发出去, 屏幕上是乱码,
          而驱动还报"发送成功"。
        """
        frame = build_show_text_frame(text, duration_sec, row, color, self.seq)
        if not frame:
            print(f"[led] 临显文本无法转成 GBK, 已拒绝发送: {text}",
                  file=sys.stderr)
            return False
        return self._send(frame)

    def speak(self, text: str) -> bool:
        """语音播报一句。"""
        frame = build_tts_frame(text)
        if not frame:
            if to_gbk(text) is None:
                print(f"[led] 语音文本无法转成 GBK, 已拒绝发送: {text}",
                      file=sys.stderr)
            else:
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
    # ★ C1: --dry-run 是 --transport dry-run 的别名 —— 本文件头部的用法示例
    #   写的就是 --dry-run, 以前照抄会直接 exit 2(unrecognized arguments)。
    ap.add_argument("--dry-run", action="store_true",
                    help="等价 --transport dry-run(只打日志, 不发字节)")
    args = ap.parse_args()
    if args.dry_run:
        args.transport = "dry-run"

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
