#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hub_config.py —— 4 路配置的【草稿层】(rk_gate 启动参数那一层)

★ 为什么单独一个文件:
    gate_hub.py 要守住 450 行, 而"配置草稿 + 校验 + 渲染"是有分量的逻辑。
    这里放的是"要重启 rk_gate 才生效"的字段:
        rtsp_url / detect_enabled / tripwire
  而"热生效"的四个字段(location/direction/count_enabled/barrier_enabled)
  在 gate_hub.py 的 RuntimeConfig 里, 不归这里管。

★ 两层配置的分工(页面上的两个分区):
    热生效区(绿边)  -> RuntimeConfig -> runtime_state.json  改完立即生效
    需重启区(橙边)  -> DraftConfig  -> channels.draft.json  改完要重启 rk_gate

★ 校验走【仓库里现成的】render_channels_to_env.py 的 validate():
    它是 rk_gate 配置的既有权威校验器(防注入/范围/枚举), 复用它而不是
    另写一套 —— 两份规则迟早漂移。

★ 应用(apply) 的安全边界:
    · --dry-run 模式下【一律拒绝】写任何生产文件
    · 写之前先备份, 写的是 tmp + os.replace(原子)
    · 渲染文本由 render_channels_to_env.render() 生成, 与 rk_gate 实际
      吃的那份文件格式一致
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading

from render_channels_to_env import ConfigError, render, validate

# 属于"要重启才生效"的字段
DRAFT_FIELDS = ("rtsp_url", "detect_enabled", "tripwire")
# 需要重启时提示给用户的那句话(页面与接口共用)
# ★ C13(2026-11-30): 这句话以前说"请应用重启 rk-gate" —— 会让人以为点一下
#   就会重启服务。实际上 apply() 【只写文件】, 不会重启任何东西。
#   现在改成与真实行为一致: 写文件 + 备份, 重启要人工在板端做。
RESTART_HINT = ("已保存草稿配置；点击『生成 gate.env.local 配置』写入后，"
                "需在板端手动重启 rk-gate 才生效")

# ============================================================================
# C13: 清零操作人(operator)的白名单校验
# ============================================================================
# ★ 为什么必须校验:
#   operator 是从【请求体】里来的。以前谁都能随便填, 于是 reset_audit 里
#   "这是谁干的"这一栏可以任意伪造 —— 审计表就失去了意义。
#   现在只认白名单里的名字; 缺省归为 "console"。
# ★ 允许: 中文、字母、数字、下划线、连字符, 长度 1~32。
# ★ 拒绝: 换行/控制字符(那会让审计记录变形)、超长串、其它一切标点。
_OPERATOR_RE = re.compile(r"^[一-鿿A-Za-z0-9_-]{1,32}$")
DEFAULT_OPERATOR = "console"


def normalize_operator(value) -> tuple:
    """校验清零操作人。返回 (operator, 错误说明); 错误说明非空即非法。"""
    if value is None:
        return DEFAULT_OPERATOR, ""
    if not isinstance(value, str):
        return "", "operator 必须是字符串"
    v = value.strip()
    if not v:
        return DEFAULT_OPERATOR, ""
    if not _OPERATOR_RE.match(v):
        return "", ("operator 不合法: 只允许中文/字母/数字/下划线/连字符, "
                    "长度 1~32")
    return v, ""


# ============================================================================
# B5/C2: 外设(LCD/继电器)参数 —— 命令行 + channels 配置合成
# ============================================================================
# ★ B5 修的坑(致命): 以前 gate_hub 建驱动时【只传 transport】, 不传 serial_port ——
#   live 模式落进 led_driver 的默认 ""(os.open("") 直接失败), 而失败被
#   静默吞掉 —— 接上真硬件也根本打不开串口, 现场却看不出来。
#   relay_driver 的默认是 "/dev/ttyUSB0", 于是两个外设还会【抢同一个串口】。
# ★ C2 修的坑: channels 配置里的 relay_pulse_ms / relay_cooldown_sec
#   校验了却没人用 —— 实际脉冲/冷却一直是驱动的硬编码默认值。
# ★ 优先级: 命令行 > channels 配置的 device 节 > 驱动默认值。
RELAY_PULSE_MS_RANGE = (100, 2000)        # 脉冲宽度(ms)
RELAY_COOLDOWN_SEC_RANGE = (1.0, 60.0)    # 同车冷却(s)


def _clamp(value, lo, hi, default):
    """把 value 夹到 [lo, hi]; 不是数字就用 default。"""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def add_driver_args(ap) -> None:
    """把外设相关的命令行参数挂到 argparse 上(端口/TCP 地址)。

    ★ 放这里而不是 gate_hub.py: gate_hub.py 有 450 行红线, 已经卡满;
      配置相关的解析集中在本模块, 核心只留一行调用。
    """
    ap.add_argument("--led-port", default="", help="LED 屏串口(如 /dev/ttyUSB0)")
    ap.add_argument("--relay-port", default="", help="抬杆继电器串口(如 /dev/ttyUSB1)")
    ap.add_argument("--led-tcp", default="", help="LED 走 TCP 时的 host:port")


def driver_options(dev: dict, led_port: str = "", relay_port: str = "",
                   led_tcp: str = "", dry_run: bool = False) -> dict:
    """算出 LedDriver / RelayDriver 的构造参数。

    ★ device 节可读的键:
        led_port              —— LED 屏串口(如 /dev/ttyUSB0)
        relay_port            —— 抬杆继电器串口(如 /dev/ttyUSB1)
        relay_pulse_ms        —— 继电器脉冲宽度(夹到 100~2000 ms)
        relay_cooldown_sec    —— 同车冷却(夹到 1.0~60.0 s)
    ★ led_tcp 形如 "host:port" —— 给了就让 LED 走 TCP, 否则走 RS485 串口。
    ★ live 模式下端口为空 -> 【明确告警】, 不静默吞掉 os.open("") 的失败。
    """
    dev = dev if isinstance(dev, dict) else {}

    def _s(key):
        v = dev.get(key, "")
        return v.strip() if isinstance(v, str) else ""

    led_port = (led_port or _s("led_port")).strip()
    relay_port = (relay_port or _s("relay_port")).strip()

    pulse = int(_clamp(dev.get("relay_pulse_ms"),
                       *RELAY_PULSE_MS_RANGE, 500))
    cooldown = float(_clamp(dev.get("relay_cooldown_sec"),
                            *RELAY_COOLDOWN_SEC_RANGE, 5.0))
    for key, lo, hi, unit in (("relay_pulse_ms", *RELAY_PULSE_MS_RANGE, "ms"),
                              ("relay_cooldown_sec", *RELAY_COOLDOWN_SEC_RANGE, "s")):
        raw = dev.get(key)
        try:
            n = float(raw)
        except (TypeError, ValueError):
            continue
        if not (lo <= n <= hi):
            print(f"[hub] ★ 警告: device.{key}={raw!r} 超出安全范围 "
                  f"[{lo}, {hi}]{unit}, 已夹到 {_clamp(raw, lo, hi, n)}",
                  file=sys.stderr)

    led_kw = {"transport": "dry-run" if dry_run else "rs485",
              "serial_port": led_port}
    if led_tcp:
        host, _, port = led_tcp.rpartition(":")
        led_kw = {"transport": "dry-run" if dry_run else "tcp",
                  "host": host or "127.0.0.1",
                  "port": int(port) if port.isdigit() else 0}
    relay_kw = {"transport": "dry-run" if dry_run else "rs485",
                "serial_port": relay_port,
                "pulse_ms": pulse, "cooldown_sec": cooldown}

    if not dry_run:
        # ★ live 模式: 端口为空就【明确告警】, 别让 os.open("") 静默失败
        for label, flag, port in (("LED 屏", "--led-port", led_port),
                                  ("抬杆继电器", "--relay-port", relay_port)):
            if not port and not (label == "LED 屏" and led_tcp):
                print(f"[hub] ★ 警告: {label} 没配串口(live 模式) —— 用 {flag} "
                      f"指定, 或在 channels 配置的 device 节写 "
                      f"led_port / relay_port。该外设将【无法工作】。",
                      file=sys.stderr)
    # ★ 把最终生效的外设参数打出来 —— B5 修的就是"传进去的是哪个串口"
    #   根本看不见, 现场只能靠猜。
    print(f"[hub] 外设: LED {led_kw.get('serial_port') or '(未指定)'} "
          f"[{led_kw['transport']}] · 继电器 {relay_kw['serial_port'] or '(未指定)'} "
          f"[{relay_kw['transport']}] · 脉冲 {pulse}ms · 冷却 {cooldown}s",
          flush=True)
    return {"led": led_kw, "relay": relay_kw}

# 仓库内的生产配置 + 仓库外的外挂配置(覆盖用)
GATE_ENV_REPO = os.path.join("config", "gate.env")
GATE_ENV_LOCAL = "/home/seeed/.config/rk-gate/gate.env.local"


def read_env_file(path: str) -> dict:
    """读一份 KEY=VALUE 配置(只读数据, 不执行)。

    ★ C0(2026-11-30): 解析规则与 scripts/gate_env_local.sh 的【字面量解析器】
      逐条对齐 —— 两侧必须一致, 否则看门狗盯的目录和控制台读的目录
      就不可能是同一个:
        · 空行、# 开头的行 —— 跳过
        · 【export 开头的行 —— 跳过】("export " 是 shell 里的独立语句,
          不属于任何值; 写端也从不生成它。旧版这里是把 export 前缀剥掉
          再取值, 与 shell 侧的新解析器行为不一致, 现已统一)
        · KEY=VALUE 按【第一个】= 切分, 值两端空白剥掉
        · 值两侧【成对】的引号("..." 或 '...')剥掉
    ★ 本函数只做"读数据", 永远不会执行文件里的任何东西。
    """
    out = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    continue
                k, _, v = line.partition("=")
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                out[k.strip()] = v
    except OSError:
        pass
    return out


def resolve_env(proj_root: str) -> dict:
    """config/gate.env + 仓库外的 gate.env.local 合并(后者覆盖前者)。

    ★ 与 scripts/gate_env_local.sh 的覆盖规则一致 —— 两边必须一致,
      否则看门狗盯的目录和控制台读的目录会不是同一个。
    ★ P-9(2026-11-27): 日志目录迁到 /var/lib/rk-gate/logs, 而
      config/gate.env 是【Git 跟踪的禁改文件】, 覆盖值只能放外挂文件。
    """
    env = read_env_file(os.path.join(proj_root, GATE_ENV_REPO))
    local = os.environ.get("GATE_ENV_LOCAL", GATE_ENV_LOCAL)
    env.update(read_env_file(local))
    return env


def default_error_log(proj_root: str) -> str:
    """日志尾部事件的默认来源: $GATE_LOG_DIR/rk-gate-error.log。"""
    d = (resolve_env(proj_root).get("GATE_LOG_DIR") or "/var/log").strip()
    return os.path.join(d, "rk-gate-error.log")


class DraftConfig:
    """4 路配置的草稿层。"""

    def __init__(self, base: dict, path: str):
        self.base = base
        self.path = path
        self.lock = threading.RLock()
        self.drafts = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    self.drafts = json.load(f)
            except (OSError, ValueError):
                self.drafts = {}

    # ------------------------------------------------------------------
    def pending(self) -> list:
        """哪些通道有还没应用的草稿。"""
        with self.lock:
            return sorted(self.drafts.keys())

    def get(self, cid: str) -> dict:
        with self.lock:
            return dict(self.drafts.get(cid, {}))

    def effective(self) -> dict:
        """base + 草稿 合并后的完整配置(给校验/渲染用)。"""
        with self.lock:
            merged = json.loads(json.dumps(self.base))
            for ch in merged.get("channels", []):
                d = self.drafts.get(ch.get("id"), {})
                for k, v in d.items():
                    if k in DRAFT_FIELDS:
                        ch[k] = v
            return merged

    def channels(self) -> list:
        """给页面用: 4 路配置(草稿字段已合并进去)。"""
        cfg = self.effective()
        with self.lock:
            for ch in cfg.get("channels", []):
                if ch.get("id") in self.drafts:
                    ch["_draft"] = True
        return cfg.get("channels", [])

    # ------------------------------------------------------------------
    def update(self, cid: str, fields: dict) -> tuple:
        """保存草稿。返回 (是否成功, 说明)。"""
        bad = [k for k in fields if k not in DRAFT_FIELDS]
        if bad:
            return False, f"不支持的草稿字段: {','.join(bad)}"
        if "detect_enabled" in fields and not isinstance(fields["detect_enabled"], bool):
            return False, "detect_enabled 必须是 true/false"
        if "tripwire" in fields:
            tw = fields["tripwire"]
            if not isinstance(tw, dict):
                return False, "tripwire 必须是对象"
            if set(tw.keys()) - {"x1", "y1", "x2", "y2"}:
                return False, "tripwire 只能有 x1/y1/x2/y2"
        # rtsp_url 传空串 = "没改"(页面上是脱敏显示的, 传回来也认不出原值)
        clean = {k: v for k, v in fields.items()
                 if not (k == "rtsp_url" and not str(v or "").strip())}
        if not clean:
            return True, "草稿无变化"

        with self.lock:
            merged = json.loads(json.dumps(self.base))
            for ch in merged.get("channels", []):
                if ch.get("id") == cid:
                    for k, v in clean.items():
                        ch[k] = v
            for ch in merged.get("channels", []):
                d = self.drafts.get(ch.get("id"), {})
                for k, v in d.items():
                    if k in DRAFT_FIELDS:
                        ch[k] = v
            # ★ 用仓库既有的权威校验器把关 —— 不另写一套规则
            try:
                validate(merged)
            except ConfigError as e:
                return False, f"配置校验不通过: {e}"
            self.drafts.setdefault(cid, {}).update(clean)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.drafts, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        return True, RESTART_HINT

    # ------------------------------------------------------------------
    def apply(self, out_path: str, dry_run: bool) -> tuple:
        """把草稿渲染成 rk_gate 的外挂配置。返回 (是否成功, 说明)。

        ★ dry_run=True 时【绝不】碰生产文件 —— 沙盒不能覆盖线上的
          /home/seeed/.config/rk-gate/gate.env.local。
        """
        if dry_run:
            return False, ("沙盒(--dry-run)模式禁止写入生产配置；"
                           "已保存草稿, 但没有覆盖线上 gate.env.local")
        cfg = self.effective()
        try:
            validate(cfg)
        except ConfigError as e:
            return False, f"配置校验不通过: {e}"
        text = render(cfg)
        d = os.path.dirname(os.path.abspath(out_path))
        if d:
            os.makedirs(d, exist_ok=True)
        # 备份一份旧的(只留一份, 免得越攒越多)
        if os.path.exists(out_path):
            try:
                shutil.copy2(out_path, out_path + ".bak")
            except OSError:
                pass
        tmp = out_path + ".tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, out_path)
            os.chmod(out_path, 0o600)
        except OSError as e:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False, f"写文件失败: {e}"
        return True, (f"已写入 {out_path}（原文件备份为 {out_path}.bak）；"
                      f"★ 不会自动重启服务, 请在板端手动重启 rk-gate 才生效")
