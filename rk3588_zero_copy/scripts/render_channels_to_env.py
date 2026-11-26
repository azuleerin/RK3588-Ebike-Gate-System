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
    3) 值里不出现未加引号的空格 —— 需要引号时用 "..."。

★ 防注入: 渲染前逐项校验, 任何不合法的值【直接报错退出】, 不做"清洗后放行"。
    具体校验:
      · URL 必须是 rtsp:// 或 http(s):// 开头, 且不含换行/引号/反斜杠/$( 等
      · mode 只能是 near|high
      · direction 只能是 in|out
      · 布尔只能是 true|false
      · tripwire 坐标必须是 0..16384 的整数
      · 地点名/前缀不允许出现换行与控制字符
    值里含空格是允许的(会被 "..." 包起来), 但不允许出现会破坏 ini 解析的字符。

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
# 不允许出现在任何值里的字符: 换行/回车/制表、引号、反斜杠、$ ` ; & | < > { } #
FORBIDDEN = set("\n\r\t\"'\\$`;&|<>{}#")


class ConfigError(Exception):
    """配置非法 —— 直接报错退出, 不做清洗后放行。"""


def _check_text(field: str, val: str, allow_space: bool = True) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ConfigError(f"{field} 必须是非空字符串")
    for ch in val:
        if ch in FORBIDDEN:
            raise ConfigError(f"{field} 含非法字符 {ch!r}")
    if not allow_space and " " in val:
        raise ConfigError(f"{field} 不允许含空格")
    return val


def _check_url(field: str, val: str) -> str:
    _check_text(field, val)
    if not (val.startswith("rtsp://") or val.startswith("http://")
            or val.startswith("https://")):
        raise ConfigError(f"{field} 必须以 rtsp:// / http:// / https:// 开头")
    return val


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
            "location": _check_text(f"{cid}.location", ch.get("location", "")),
            "rtsp_url": _check_url(f"{cid}.rtsp_url", ch.get("rtsp_url", "")),
            "preview_url": _check_url(f"{cid}.preview_url",
                                      ch.get("preview_url", "http://127.0.0.1:8080/")),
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
        f"GATE_SN={dev['sn']}",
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
            f"GATE_CH{i}={ch['rtsp_url']}",
            f"GATE_CH{i}_KIND={ch['mode']}",
        ]
        if ch["mode"] == "high":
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
