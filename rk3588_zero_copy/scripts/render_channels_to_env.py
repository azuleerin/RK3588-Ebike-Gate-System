#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""render_channels_to_env.py —— 把 channels.json 渲染成 rk_gate 的外挂配置 gate.env.local

★ 为什么要有这个:
    rk_gate 的 4 路通道配置在 config/gate.env 里(仓库跟踪, 改了就进 Git 了),
    而现场的 RTSP 地址带账号密码, 绝不能进仓库。
    所以: 4 路配置走一个【仓库外的 channels.json】, 由本脚本渲染成
    仓库外的 gate.env.local, 再由 scripts/gate_env_local.sh 加载。
    仓库里只留 channels.example.json(脱敏示例)。

★ 安全规则(三条硬规矩, 与 config/gate.env 完全一致):
    1) 渲染结果里【不写 export】—— config/gate.env 是被 systemd 的
       EnvironmentFile= 读的, 同时又被脚本 source 一遍; 写了 export 两边行为就不一致。
    2) 【不写命令替换/管道】—— EnvironmentFile= 不做命令替换。
    3) 值里不出现未加引号的空格 —— 需要引号时用 '...' (单引号, 里面的内容只可能是字面量)。

★ 防注入(C0, 2026-11-30 加固): 【白名单】校验 + 【单引号安全转义】。
    ★★ 为什么必须加固(已实测复现的漏洞):
       渲染结果 gate.env.local 过去被 scripts/gate_env_local.sh 用 `.` (source)
       加载, 而 install_gate_service.sh:90 是以【root】身份 source 那个脚本
       —— 于是数据文件里的任意内容都会以 root 身份执行。
       配合 web_console 监听 0.0.0.0:8080 且 /hub/api/* 反代无鉴权,
       构成 LAN -> root 的命令执行路径。
    ★ 双端封堵:
       写端(本文件): 值只允许【白名单字符】; 渲染时按需加单引号并转义。
       读端(gate_env_local.sh): 改成【字面量解析器】, 不再 source 数据文件。
    具体校验:
      · 每个字符都必须在该字段的【白名单】里(白名单是允许集, 不是拒绝集)
      · 换行/回车/制表/反引号/$/;/|/&/>/</引号/反斜杠 等【硬拒绝】并给出原因
      · 值里出现 "export " 一律硬拒绝
      · URL 必须是 rtsp:// 或 http(s):// 开头
        (唯一例外: preview_url 允许站内相对路径 /hub/api/preview/<ch_id>.jpg
         或空串 —— 见 C16 的 preview_url 契约)
      · mode 只能是 near|high; direction 只能是 in|out
      · 布尔只能是 true|false; tripwire 坐标必须是 0..16384 的整数

用法:
    python3 scripts/render_channels_to_env.py --config /path/channels.json \\
        --out /path/gate.env.local [--force] [--print]

    --force   允许覆盖已存在的输出文件(默认拒绝, 防止误伤线上正在用的配置)
    --print   只打印渲染结果, 不写文件
"""
from __future__ import annotations

import argparse
import json
import os
import sys

VALID_MODES = ("near", "high")
VALID_DIRECTIONS = ("in", "out")
MAX_COORD = 16384

# ============================================================================
# C0: 白名单(允许集) —— 取代过去的黑名单 FORBIDDEN
# ============================================================================
# 过去用的是黑名单(列出几个危险字符), 结果是"没列到的就放行" ——
# 空格、`export `、以及任何没被列到的元字符都能溜进去, 而值又被 source 加载,
# 于是就是一条 root 命令执行路径。
# 现在改成【允许集】: 每个字符都必须在允许集里, 否则硬拒绝。
#
# 文本类(设备号/前缀/时间/地点): 字母、数字、CJK、少量标点。
#   地点允许空格 —— 它只出现在【注释行】里, 不是赋值, 空格无害。
_ALLOWED_TEXT = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "._-/:"                      # 标点
) | frozenset(chr(c) for c in range(0x4E00, 0xA000))   # CJK 汉字

# URL 类: 文本类 + URL 专用字符。
#   ★ 不含 & ; ( ) ~ * —— 它们在 shell 里都是元字符, 一律硬拒绝。
_ALLOWED_URL = _ALLOWED_TEXT | frozenset("@?=%+,")

# ★ 明确点名【硬拒绝】的写法 —— 先查这张表再查白名单,
#   这样报出来的 reason 能一眼看出是哪种攻击, 而不是干巴巴的"字符不合法"。
#   注意: 空格不在表里 —— 它由 allow_space 参数单独管(地点名允许空格)。
_HARD_REJECT = (
    ("\r", "回车"), ("\n", "换行"), ("\t", "制表符"), ("\x00", "NUL"),
    ("`", "反引号(命令替换)"), ("$", "美元符(变量/命令替换)"),
    (";", "分号"), ("|", "管道"), ("&", "与号"),
    (">", "重定向"), ("<", "重定向"),
    ("'", "单引号"), ('"', "双引号"), ("\\", "反斜杠"),
    ("#", "井号"), ("{", "花括号"), ("}", "花括号"),
    ("*", "通配符"), ("!", "历史展开"),
    ("(", "子 shell"), (")", "子 shell"),
    ("[", "通配符"), ("]", "通配符"), ("^", "脱字符"), ("~", "波浪号"),
)

# ★ "export " 单独拎出来: 它在 shell 里是一条独立语句, 不属于任何值。
#   值里出现它 = 有人想让这个文件多定义一个变量 —— 硬拒绝。
_EXPORT_PREFIX = "export "


class ConfigError(Exception):
    """配置非法 —— 直接报错退出, 不做清洗后放行。"""


def _reject_reason(ch: str) -> str:
    """这个字符为什么要拒绝? 返回空串 = 没有硬拒绝理由。"""
    for bad, why in _HARD_REJECT:
        if ch == bad:
            return why
    return ""


def _check_text(field: str, val: str, allow_space: bool = False) -> str:
    """按【白名单】校验一个文本字段。

    ★ 默认【不允许空格】—— 因为绝大多数字段最终会变成 KEY=VALUE 赋值,
      值里有空格在 shell 里就是"命令 + 参数"。
      唯一例外是 location(只进注释行), 调用方显式传 allow_space=True。
    """
    if not isinstance(val, str) or not val.strip():
        raise ConfigError(f"{field} 必须是非空字符串")
    for ch in val:
        why = _reject_reason(ch)
        if why:
            raise ConfigError(f"{field} 含非法字符 {ch!r}({why})")
    for ch in val:
        if ch not in _ALLOWED_TEXT and not (allow_space and ch == " "):
            raise ConfigError(f"{field} 含不允许的字符 {ch!r}")
    if not allow_space and " " in val:
        raise ConfigError(f"{field} 不允许含空格")
    if _EXPORT_PREFIX in val:
        raise ConfigError(f"{field} 不允许出现 'export '")
    return val


def _check_url(field: str, val: str) -> str:
    _check_text(field, val, allow_space=False)
    for ch in val:
        if ch not in _ALLOWED_URL:
            raise ConfigError(f"{field} 含不允许的字符 {ch!r}")
    if not (val.startswith("rtsp://") or val.startswith("http://")
            or val.startswith("https://")):
        raise ConfigError(f"{field} 必须以 rtsp:// / http:// / https:// 开头")
    return val


# ★ C16(2026-12-01): preview_url 的契约是【站内相对路径】。
#   4 路低帧率预览由中枢 18080 提供(/api/preview/<ch_id>.jpg),
#   经控制台反代暴露为 /hub/api/preview/<ch_id>.jpg —— 浏览器拿到的是
#   相对路径, 所以换 IP、换端口都不用改配置。
#   为什么不能继续用绝对 URL: 旧的 http://127.0.0.1:8080/preview/chN 指向的
#   端点从来就不存在(8080 上只有控制台自己), 是个纯死地址。
#   仍然接受 http(s):// 绝对 URL —— 现场老配置里可能有, 不因为这次收紧
#   就把人家已经落地的配置判成非法。
_PREVIEW_REL_PREFIX = "/hub/api/preview/"


def _check_preview_url(field: str, val: str) -> str:
    """preview_url 允许三种写法: 空串 / 站内相对路径 / http(s) 绝对 URL。"""
    if val is None:
        val = ""
    if not isinstance(val, str):
        raise ConfigError(f"{field} 必须是字符串")
    v = val.strip()
    if v == "":
        return ""                     # 空串 = 这一路不出预览
    _check_text(field, v, allow_space=False)
    for ch in v:
        if ch not in _ALLOWED_URL:
            raise ConfigError(f"{field} 含不允许的字符 {ch!r}")
    if v.startswith(_PREVIEW_REL_PREFIX):
        return v                      # 新契约: 站内相对路径
    if v.startswith("http://") or v.startswith("https://"):
        return v                      # 兼容: 绝对 URL
    raise ConfigError(
        f"{field} 必须是站内相对路径 {_PREVIEW_REL_PREFIX}<ch_id>.jpg "
        f"或 http:// / https:// 绝对 URL (或空串表示不出预览)")


def _check_bool(field: str, val) -> bool:
    if not isinstance(val, bool):
        raise ConfigError(f"{field} 必须是 true/false(不接受字符串)")
    return val


def _check_int(field: str, val, lo: int = 0, hi: int = MAX_COORD) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{field} 必须是整数")
    if not (lo <= val <= hi):
        raise ConfigError(f"{field} 超出范围 [{lo}, {hi}]: {val}")
    return val


def validate(cfg: dict) -> dict:
    """校验整份配置, 返回规范化后的副本。任何一个字段不合法就抛 ConfigError。"""
    if not isinstance(cfg, dict):
        raise ConfigError("顶层必须是 JSON 对象")
    dev = cfg.get("device")
    if not isinstance(dev, dict):
        raise ConfigError("缺少 device 段")
    out_device = {
        "sn": _check_text("device.sn", dev.get("sn", "")),
        "default_plate_prefix": _check_text("device.default_plate_prefix",
                                             dev.get("default_plate_prefix", "")),
        "daily_reset_time": _check_text("device.daily_reset_time",
                                        dev.get("daily_reset_time", "")),
        "relay_pulse_ms": _check_int("device.relay_pulse_ms",
                                      dev.get("relay_pulse_ms", 500), 50, 10000),
        "relay_cooldown_sec": dev.get("relay_cooldown_sec", 5.0),
    }
    if not isinstance(out_device["relay_cooldown_sec"], (int, float)):
        raise ConfigError("device.relay_cooldown_sec 必须是数字")
    out_device["relay_cooldown_sec"] = float(out_device["relay_cooldown_sec"])

    chans = cfg.get("channels")
    if not isinstance(chans, list) or not chans:
        raise ConfigError("channels 必须是非空数组")
    if len(chans) != 4:
        raise ConfigError(f"channels 必须是 4 路(现在是 {len(chans)} 路)")

    out_chans = []
    seen = set()
    for i, ch in enumerate(chans, 1):
        if not isinstance(ch, dict):
            raise ConfigError(f"channels[{i-1}] 必须是对象")
        cid = ch.get("id", f"ch{i}")
        if cid != f"ch{i}":
            raise ConfigError(f"channels[{i-1}].id 必须是 ch{i}(现在是 {cid!r})")
        if cid in seen:
            raise ConfigError(f"通道 id 重复: {cid}")
        seen.add(cid)
        mode = ch.get("mode")
        if mode not in VALID_MODES:
            raise ConfigError(f"{cid}.mode 必须是 {VALID_MODES}")
        direction = ch.get("direction")
        if direction not in VALID_DIRECTIONS:
            raise ConfigError(f"{cid}.direction 必须是 {VALID_DIRECTIONS}")
        tw = ch.get("tripwire") or {}
        if not isinstance(tw, dict):
            raise ConfigError(f"{cid}.tripwire 必须是对象")
        out_chans.append({
            "id": cid,
            "location": _check_text(f"{cid}.location", ch.get("location", ""),
                                    allow_space=True),
            "rtsp_url": _check_url(f"{cid}.rtsp_url", ch.get("rtsp_url", "")),
            # ★ C16: 走 preview 专用校验(允许站内相对路径与空串),
            #   默认值也从那个不存在的 http://127.0.0.1:8080/ 改成空串 ——
            #   没写 preview_url 就是"不出预览", 而不是指向一个假地址。
            "preview_url": _check_preview_url(f"{cid}.preview_url",
                                              ch.get("preview_url", "")),
            "mode": mode,
            "direction": direction,
            "detect_enabled": _check_bool(f"{cid}.detect_enabled",
                                          ch.get("detect_enabled", True)),
            "count_enabled": _check_bool(f"{cid}.count_enabled",
                                         ch.get("count_enabled", True)),
            "barrier_enabled": _check_bool(f"{cid}.barrier_enabled",
                                           ch.get("barrier_enabled", True)),
            "tripwire": {
                "x1": _check_int(f"{cid}.tripwire.x1", tw.get("x1", 0)),
                "y1": _check_int(f"{cid}.tripwire.y1", tw.get("y1", 0)),
                "x2": _check_int(f"{cid}.tripwire.x2", tw.get("x2", 0)),
                "y2": _check_int(f"{cid}.tripwire.y2", tw.get("y2", 0)),
            },
        })
    return {"device": out_device, "channels": out_chans}


# ★ 裸着写就绝对安全的字符集(ASCII、无空白、无任何元字符)。
#   只有落在这一组里的值才【不加引号】直接写出去 —— 这样正常配置的
#   渲染结果与加固前【逐字节一致】。
#   不在这一组里的值(比如含 CJK 的设备号)一律加单引号 ——
#   加了引号后, 连【旧版那个还在 source 的读端】也不会被它伤到。
_SAFE_UNQUOTED = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "._/:@%+=,-"
)


def _emit(key: str, val: str) -> str:
    """把一个值渲染成 KEY=VALUE 这一行。

    ★ 安全模型:
        - 值在进这里之前已经过了白名单校验(不含空白与任何 shell 元字符);
        - "裸安全"的值原样写出 -> 与加固前逐字节一致;
        - 其它值用【单引号】包起来, 并把单引号本身转义成 '\'' ——
          bash 单引号内不做任何展开, 所以引号里的内容只可能是字面量。
        - 单引号里的换行在 bash 里也是字面量, 但它会破坏 KEY=VALUE 的
          行结构, 所以换行在白名单阶段就已经被硬拒绝了(见 _HARD_REJECT)。
    ★ 与读端配对: scripts/gate_env_local.sh 的字面量解析器会剥掉成对引号,
      所以 "KEY='v'" 与 "KEY=v" 读回来是同一个值。
    """
    if val and all(c in _SAFE_UNQUOTED for c in val):
        return f"{key}={val}"
    # 单引号内的单引号: 结束引号 -> 转义的单引号 -> 重新开始引号
    escaped = val.replace("'", "'\\''")
    return f"{key}='{escaped}'"


def render(cfg: dict) -> str:
    """渲染成 gate.env.local 的文本内容(不写 export, 不写命令替换)。"""
    dev = cfg["device"]
    lines = [
        "# ============================================================================",
        "# gate.env.local —— 由 render_channels_to_env.py 从 channels.json 渲染生成",
        "#   ★ 仓库外文件, 权限 600。里面可能带相机凭据, 严禁提交进 Git。",
        "#   ★ 不要手工改这个文件 —— 改 channels.json 再重新渲染。",
        "#   ★ 渲染器已做防注入校验: 值里含引号/换行/$( 等字符会直接报错退出。",
        "# ============================================================================",
        "",
        _emit("GATE_SN", dev["sn"]),
        "",
    ]
    for ch in cfg["channels"]:
        i = ch["id"][2:]
        # ★ detect_enabled=false 的通道【跳过】—— 不渲染, rk_gate 那边就没有这一路。
        if not ch["detect_enabled"]:
            lines.append(f"# --- {ch['id']} ({ch['location']}) detect_enabled=false, 已跳过 ---")
            continue
        tw = ch["tripwire"]
        lines += [
            f"# --- {ch['id']} {ch['location']} ({ch['direction']}) ---",
            _emit(f"GATE_CH{i}", ch["rtsp_url"]),
            _emit(f"GATE_CH{i}_KIND", ch["mode"]),
        ]
        if ch["mode"] == "high":
            # IPM 的四个坐标都是校验过的整数, 逗号/分号是渲染器自己拼的, 不是用户输入。
            lines.append(
                f'GATE_CH{i}_IPM="{tw["x1"]},{tw["y1"]};{tw["x2"]},{tw["y1"]};'
                f'{tw["x2"]},{tw["y2"]};{tw["x1"]},{tw["y2"]}"'
            )
        else:
            # 近景通道的虚拟绊线(过线计数用), 渲染成 GATE_TRIPWIRE_CH{i}
            lines.append(f"GATE_TRIPWIRE_CH{i}={tw['x1']},{tw['y1']},{tw['x2']},{tw['y2']}")
        lines.append("")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True, help="channels.json 路径")
    ap.add_argument("--out", default="", help="输出的 gate.env.local 路径")
    ap.add_argument("--force", action="store_true", help="允许覆盖已存在的输出")
    ap.add_argument("--print", dest="do_print", action="store_true", help="只打印不写文件")
    args = ap.parse_args()

    try:
        with open(args.config, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        print(f"[render] 找不到配置文件: {args.config}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as e:
        print(f"[render] JSON 解析失败: {e}", file=sys.stderr)
        return 2

    try:
        cfg = validate(raw)
    except ConfigError as e:
        print(f"[render] 配置校验失败: {e}", file=sys.stderr)
        return 1

    text = render(cfg)
    if args.do_print:
        sys.stdout.write(text)
        return 0
    if not args.out:
        print("[render] 必须给 --out 或 --print", file=sys.stderr)
        return 2
    if os.path.exists(args.out) and not args.force:
        print(f"[render] 输出文件已存在, 拒绝覆盖(要覆盖请加 --force): {args.out}",
              file=sys.stderr)
        return 1

    tmp = args.out + ".tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, args.out)
        os.chmod(args.out, 0o600)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        print(f"[render] 写文件失败: {e}", file=sys.stderr)
        return 1

    active = sum(1 for c in cfg["channels"] if c["detect_enabled"])
    print(f"[render] 已生成 {args.out} (4 路配置, 渲染出 {active} 路; "
          f"跳过 {4 - active} 路 detect_enabled=false)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
