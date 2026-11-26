#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hub_view.py —— 业务中枢的 Web 视图(4 路配置卡片)

★ 从 gate_hub.py 拆出来是为了让中枢核心(gate_hub.py)守住 450 行以内 ——
  视图是"外围关注点", 不该把核心逻辑挤出行数预算。

★ 零第三方依赖: 纯 HTML + 原生 JS, 不引 CSS 框架, 不引 JS 框架。
"""
from __future__ import annotations

import re

HTML_HEAD = """<!doctype html><html><head><meta charset="utf-8">
<title>门禁业务中枢</title><style>
body{font-family:system-ui,sans-serif;margin:16px;background:#0f1115;color:#e6e6e6}
h1{font-size:20px}.cards{display:flex;gap:12px;flex-wrap:wrap}
.card{background:#1a1d23;border:1px solid #2a2f38;border-radius:8px;padding:12px;width:330px}
.card h2{font-size:16px;margin:0 0 8px}.row{font-size:13px;margin:3px 0}
label{font-size:12px;color:#9aa4b2}input,select{width:100%;margin-top:2px;
background:#0f1115;border:1px solid #333;color:#eee;padding:4px;border-radius:4px}
button{margin-top:8px;padding:6px 10px;border-radius:4px;border:1px solid #3a6;
background:#1d4ed8;color:#fff;cursor:pointer}button.warn{background:#b45309}
pre{background:#0b0d10;padding:10px;border-radius:6px;font-size:12px;overflow:auto}
</style></head><body>"""


def mask_url(url: str) -> str:
    """RTSP 地址脱敏: rtsp://user:pass@host -> rtsp://***:***@host"""
    return re.sub(r"://([^@/]*)@", r"://***:***@", url or "")


def _card(ch: dict, cnt: dict) -> str:
    cid = ch["id"]
    return f"""<div class="card"><h2>{cid} · {ch.get('location','')}</h2>
<div class="row">方向:
<select id="dir-{cid}"><option value="in"{' selected' if ch.get('direction')=='in' else ''}>进 in</option>
<option value="out"{' selected' if ch.get('direction')=='out' else ''}>出 out</option></select></div>
<div class="row">地点: <input id="loc-{cid}" value="{ch.get('location','')}"></div>
<div class="row">AI检测: {'开' if ch.get('detect_enabled') else '关'} ·
过线计数: <input type="checkbox" id="cnt-{cid}" {'checked' if ch.get('count_enabled') else ''}> ·
抬杆联动: <input type="checkbox" id="bar-{cid}" {'checked' if ch.get('barrier_enabled') else ''}></div>
<div class="row">今日 进 <b>{cnt.get('in',0)}</b> / 出 <b>{cnt.get('out',0)}</b></div>
<div class="row">RTSP: <code>{mask_url(ch.get('rtsp_url',''))}</code></div>
<div class="row">绊线: {ch.get('tripwire',{})}</div>
<button onclick="save('{cid}')">保存</button>
<button class="warn" onclick="sim('{cid}')">模拟过线</button></div>"""


def render_page(st: dict) -> bytes:
    """把状态字典渲染成 4 路配置视图。"""
    cards = [_card(ch, st.get("counts", {}).get(ch["id"], {}))
             for ch in st.get("channels", [])]
    tot = st.get("totals", {})
    led = "<br>".join(st.get("last_led", []))
    return (HTML_HEAD +
            f"<h1>门禁业务中枢 · 4 路配置</h1><div class='row'>日期 {st.get('date','')} · "
            f"总计 进 {tot.get('in',0)} 出 {tot.get('out',0)} · "
            f"板端计数 {st.get('device_count',{})}</div>"
            "<div class='cards'>" + "".join(cards) + "</div>"
            "<p><button class='warn' onclick=\"reset()\">手动清零(需填备注)</button> "
            "<input id='rsn' placeholder='清零备注' size='40'></p>"
            f"<h3>LED 最近下发</h3><pre>{led}</pre>"
            f"<h3>抬杆最近动作</h3><pre>{st.get('last_relay',{})}</pre>"
            "<h3>最近通行事件</h3><pre id='ev'></pre>"
            """<script>
async function j(u,o){const r=await fetch(u,o);return r.json()}
async function save(id){const b={location:document.getElementById('loc-'+id).value,
 direction:document.getElementById('dir-'+id).value,
 count_enabled:document.getElementById('cnt-'+id).checked,
 barrier_enabled:document.getElementById('bar-'+id).checked};
 await j('/api/channels/'+id,{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify(b)});location.reload()}
async function sim(id){await j('/api/simulate/pass',{method:'POST',
 headers:{'Content-Type':'application/json'},
 body:JSON.stringify({channel_id:id,track_id:'sim-'+(Date.now()%100000),plate:'A339058'})});
 location.reload()}
async function reset(){const rsn=document.getElementById('rsn').value;
 await j('/api/count/reset',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({reason:rsn})});location.reload()}
async function evs(){document.getElementById('ev').textContent=
 JSON.stringify(await j('/api/events'),null,1)}
evs();
</script></body></html>""").encode()
