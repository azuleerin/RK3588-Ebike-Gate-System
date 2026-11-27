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
import shutil
import threading

from render_channels_to_env import ConfigError, render, validate

# 属于"要重启才生效"的字段
DRAFT_FIELDS = ("rtsp_url", "detect_enabled", "tripwire")
# 需要重启时提示给用户的那句话(页面与接口共用)
RESTART_HINT = "已保存草稿配置，如需生效请应用重启 rk-gate"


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
                      f"请重启 rk-gate 使其生效")
