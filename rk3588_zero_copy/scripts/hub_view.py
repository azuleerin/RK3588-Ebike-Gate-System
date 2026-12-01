#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hub_view.py —— 业务中枢的 Web 视图(4 路配置卡片)

★ 从 gate_hub.py 拆出来是为了让中枢核心(gate_hub.py)守住 450 行以内 ——
  视图是"外围关注点", 不该把核心逻辑挤出行数预算。

★ 零第三方依赖: 纯 HTML + 原生 JS, 不引 CSS 框架, 不引 JS 框架。

★★★ 2026-11-27 修掉的 4 个"人工验货"问题(都在这个文件里) ★★★
  ① 「最近通行事件」永远显示 {"error": "not found"}
     根因: 页面里的 fetch 写死了 '/api/...' 这类【绝对路径】。页面经
     web_console 反代后挂在 '/hub' 下, 浏览器的 '/api/records' 打到的是
     【控制台】而不是【中枢】—— 控制台没有这个路由, 于是 404。
     修法: API 基址在页面里【按 location.pathname 现算】——
         独立跑中枢(/)      -> /api
         经控制台反代(/hub)  -> /hub/api
     见页面里的 BASE 常量。
 ② 页面上到处是 Python 原始字典文本({'x1': ..., } {'ts': ...})
     根因: 渲染时直接 str(dict) 塞进 <pre>。
     修法: 全部改成中文表格 / 键值对。
 ③ AI检测开关 / RTSP 地址 / 绊线坐标 是【只读展示】, 改不了
     修法: 升级成真正的可编辑控件, 并区分
         · 热生效字段(地点/方向/计数开关/抬杆开关) -> 点保存立即生效
         · 需重启字段(AI检测/RTSP地址/绊线坐标)   -> 保存成草稿,
           用 render_channels_to_env.py 校验合法性, 提示
           "已保存草稿配置；点击『生成 gate.env.local 配置』写入后，
            需在板端手动重启 rk-gate 才生效"
    ★ C13(2026-11-30): 上面这句话以前说"请应用重启 rk-gate" —— 会让人以为
      点一下按钮就会重启服务。实际 apply() 【只写文件 + 备份】, 不重启任何东西。
      文案已与真实行为对齐。
 ④ 现场看不到当前相机画面, 没法照着画绊线
     修法: 「刷新实景抓拍」按钮 —— 点一次抓 1 帧 JPEG(不常驻拉流)。
"""
from __future__ import annotations

import html
import re

HTML_HEAD = """<!doctype html><html><head><meta charset="utf-8">
<title>门禁业务中枢</title><style>
body{font-family:system-ui,sans-serif;margin:16px;background:#0f1115;color:#e6e6e6}
h1{font-size:20px;margin:0 0 10px}h2{font-size:16px;margin:0 0 8px}
h3{font-size:15px;margin:18px 0 6px}
.bar{background:#161a21;border:1px solid #2a2f38;border-radius:8px;padding:10px;
 margin-bottom:12px;font-size:13px;line-height:1.8}
.bar b{color:#7dd3fc}
.cards{display:flex;gap:12px;flex-wrap:wrap}
.card{background:#1a1d23;border:1px solid #2a2f38;border-radius:8px;padding:12px;width:340px}
.row{font-size:13px;margin:4px 0;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.row>label{font-size:12px;color:#9aa4b2;min-width:76px}
input,select{background:#0f1115;border:1px solid #333;color:#eee;padding:4px;
 border-radius:4px;font-size:12px}
input[type=text]{width:210px}input[type=number]{width:74px}
.hot{border-left:3px solid #3a6;padding-left:8px}
.draft{border-left:3px solid #b45309;padding-left:8px;margin-top:6px}
.tagnote{font-size:11px;color:#f59e0b}
.hint{font-size:11px;color:#8b949e}
button{margin-top:8px;padding:6px 10px;border-radius:4px;border:1px solid #3a6;
 background:#1d4ed8;color:#fff;cursor:pointer;font-size:13px}
button.warn{background:#b45309}button.ghost{background:#263041}
table{border-collapse:collapse;font-size:13px;width:100%;background:#14171d;
 border:1px solid #2a2f38;border-radius:6px;overflow:hidden}
th,td{border-bottom:1px solid #232833;padding:5px 8px;text-align:left;
 white-space:nowrap}
th{background:#1b1f27;color:#9aa4b2;font-weight:600}
pre{background:#0b0d10;padding:10px;border-radius:6px;font-size:12px;overflow:auto;
 margin:0;line-height:1.6}
.msg{margin-top:8px;font-size:12px;min-height:16px}
.ok{color:#4ade80}.warntxt{color:#fbbf24}.err{color:#f87171}
img.snap{width:100%;max-width:320px;border:1px solid #333;border-radius:6px;
 margin-top:6px;display:block}
#evwrap{max-height:340px;overflow:auto}
/* ---- C6: 管理口令 ---- */
.tokbox{background:#161a21;border:1px solid #2a2f38;border-radius:8px;padding:8px 10px;
 margin-bottom:12px;font-size:12px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.tokbox input{width:190px}
.tokbox button{margin-top:0;padding:3px 8px;font-size:12px}
</style></head><body>"""


def esc(s) -> str:
    """HTML 转义 —— 页面上任何来自配置/日志的文本都要过一遍。"""
    return html.escape(str(s if s is not None else ""), quote=True)


def mask_url(url: str) -> str:
    """RTSP 地址脱敏: rtsp://user:pass@host -> rtsp://***:***@host"""
    return re.sub(r"://([^@/]*)@", r"://***:***@", url or "")


def fmt_tripwire(tw: dict) -> str:
    """绊线坐标 -> 人话(而不是 {'x1': 700, ...})。"""
    if not isinstance(tw, dict):
        return "未配置"
    parts = []
    for k, label in (("x1", "左端 x"), ("y1", "左端 y"),
                      ("x2", "右端 x"), ("y2", "右端 y")):
        v = tw.get(k)
        parts.append(f"{label} {v}" if v is not None else f"{label} 未设")
    return " · ".join(parts)


def fmt_device_count(dc: dict) -> str:
    """板端计数 -> 人话。"""
    if not isinstance(dc, dict) or not dc.get("ts"):
        return "板端计数：尚未收到上报"
    return (f"板端计数：进 {dc.get('in', 0)} / 出 {dc.get('out', 0)}"
            f"（上报时间 {dc.get('ts')}）")


def fmt_relay(r: dict) -> str:
    """抬杆最近动作 -> 一行人话。"""
    if not isinstance(r, dict) or not r.get("ts"):
        return "还没有抬杆动作"
    res = "成功" if r.get("ok") else "未执行"
    reason = r.get("reason") or ""
    tail = f"（原因：{reason}）" if reason else ""
    return f"{r.get('ts')} · {r.get('channel_id') or '-'} · {res}{tail}"


def fmt_input_stats(st: dict) -> str:
    """日志尾部过滤统计 -> 人话(证明噪声被挡住了)。"""
    if not isinstance(st, dict) or not st:
        return ""
    bits = []
    for k, label in (("accepted", "已采纳"),
                     ("suppressed_low_score", "低分丢弃"),
                     ("suppressed_bad_plate", "非法车牌丢弃"),
                     ("suppressed_dup_track", "同轨迹去重")):
        v = st.get(k)
        if v:
            bits.append(f"{label} {v}")
    return " · ".join(bits)


def _card(ch: dict, cnt: dict) -> str:
    cid = ch["id"]
    loc = ch.get("location", "")
    tw = ch.get("tripwire", {}) or {}
    det = "开" if ch.get("detect_enabled") else "关"
    return f"""<div class="card">
<h2>{esc(cid)} · {esc(loc)}</h2>
<img class="snap prev" id="prev-{cid}" alt="{esc(cid)} 低帧率预览" style="display:none">
<div class="hot">
<div class="row"><label>方向</label>
<select id="dir-{cid}">
<option value="in"{' selected' if ch.get('direction') == 'in' else ''}>进（入场）</option>
<option value="out"{' selected' if ch.get('direction') == 'out' else ''}>出（离场）</option>
</select></div>
<div class="row"><label>地点</label>
<input type="text" id="loc-{cid}" value="{esc(loc)}"></div>
<div class="row"><label>计数开关</label>
<input type="checkbox" id="cnt-{cid}"{' checked' if ch.get('count_enabled') else ''}>
<label>抬杆开关</label>
<input type="checkbox" id="bar-{cid}"{' checked' if ch.get('barrier_enabled') else ''}></div>
</div>
<div class="draft">
<div class="row"><label>AI 检测</label>
<input type="checkbox" id="det-{cid}"{' checked' if ch.get('detect_enabled') else ''}>
<span class="tagnote">重启生效</span></div>
<div class="row"><label>RTSP 地址</label>
<input type="text" id="rtsp-{cid}" value="{esc(mask_url(ch.get('rtsp_url', '')))}"></div>
<div class="row"><label>绊线坐标</label>
<input type="number" id="twx1-{cid}" min="0" max="16384" value="{esc(tw.get('x1', 0))}">
<input type="number" id="twy1-{cid}" min="0" max="16384" value="{esc(tw.get('y1', 0))}">
<input type="number" id="twx2-{cid}" min="0" max="16384" value="{esc(tw.get('x2', 0))}">
<input type="number" id="twy2-{cid}" min="0" max="16384" value="{esc(tw.get('y2', 0))}"></div>
<div class="row"><span class="hint">坐标顺序：左端 x, 左端 y, 右端 x, 右端 y</span></div>
</div>
<div class="row"><label>今日计数</label>进 <b>{cnt.get('in', 0)}</b> / 出 <b>{cnt.get('out', 0)}</b></div>
<div class="row"><button class="ghost" onclick="snap('{cid}')">刷新实景抓拍</button>
<span class="hint" id="snaphint-{cid}"></span></div>
<img class="snap" id="snap-{cid}" alt="{esc(cid)} 实景抓拍" style="display:none">
<div class="row">
<button onclick="save('{cid}')">保存</button>
<button class="ghost" onclick="apply('{cid}')">生成 gate.env.local 配置</button>
<button class="warn" onclick="sim('{cid}')">模拟过线</button></div>
<div class="msg" id="msg-{cid}"></div>
</div>"""


def render_page(st: dict) -> bytes:
    """把状态字典渲染成 4 路配置视图。"""
    cards = [_card(ch, st.get("counts", {}).get(ch["id"], {}))
             for ch in st.get("channels", [])]
    tot = st.get("totals", {}) or {}
    led_lines = st.get("last_led", []) or []
    led = "<br>".join(esc(x) for x in led_lines) or "（还没有下发过）"
    relay = fmt_relay(st.get("last_relay", {}) or {})
    dev = fmt_device_count(st.get("device_count", {}) or {})
    stats = fmt_input_stats(st.get("input_stats", {}) or {})
    return (HTML_HEAD +
            f"<h1>门禁业务中枢 · 4 路配置</h1>"
            # ★ C6: 管理口令输入框 —— 只存 sessionStorage(关掉标签页即失效),
            #   不进 URL、不写进源码、不落盘到服务器。
            "<div class='tokbox'>"
            "<input id='tok' type='password' placeholder='管理口令(改配置/清零需要)' "
            "autocomplete='off'>"
            "<button onclick=\"saveTok()\">记住</button>"
            "<button class='ghost' onclick=\"clearTok()\">清除</button>"
            "<span class='hint' id='tokhint'></span>"
            "</div>"
            # ★ C14: 4 路低帧率预览的总开关 —— 【默认关闭】。
            #   唯一的预览出口是中枢 18080 的 /api/preview/<ch>.jpg, 经控制台
            #   反代暴露成 /hub/api/preview/<ch>.jpg (BASE 已经按页面路径算好)。
            #   默认关闭是为了"谁打开页面都不会持续占带宽"; 切到后台标签页
            #   (document.hidden)会自动暂停轮询。
            "<div class='tokbox'>"
            "<button id='prevbtn' onclick=\"togglePrev()\">开启 4 路低帧率预览</button>"
            "<span class='hint' id='prevhint'>默认关闭 —— 开启后每 500 ms 拉一次 4 路"
            "(同源去重, 4 路共用一个源时实际只抓 1 次)</span>"
            "</div>"
            f"<div class='bar'>"
            f"<div>统计日期 <b>{esc(st.get('date', ''))}</b> · "
            f"中枢今日计数 进 <b>{esc(tot.get('in', 0))}</b> / "
            f"出 <b>{esc(tot.get('out', 0))}</b></div>"
            f"<div>{esc(dev)}</div>"
            + (f"<div>日志尾部过滤：{esc(stats)}</div>" if stats else "") +
            f"<div class='hint'>计数口径：只有板端判定的过线事件、或车牌格式合法且置信度达标的事件才计数。</div>"
            f"</div>"
            "<div class='cards'>" + "".join(cards) + "</div>"
            "<p><button class='warn' onclick=\"reset()\">手动清零（需填备注）</button> "
            "<input id='rsn' placeholder='清零备注（会写进审计）' size='40'></p>"
            f"<h3>LED 最近下发</h3><pre>{led}</pre>"
            f"<h3>抬杆最近动作</h3><pre>{esc(relay)}</pre>"
            "<h3>最近通行事件</h3>"
            "<div id='evwrap'><table><thead><tr>"
            "<th>时间</th><th>通道</th><th>地点</th><th>方向</th><th>车牌</th>"
            "<th>计入计数</th><th>抬杆</th><th>说明</th></tr></thead>"
            "<tbody id='evbody'><tr><td colspan='8'>读取中…</td></tr></tbody>"
            "</table></div>"
            """<script>
// ★ API 基址按【当前页面路径】现算 —— 独立跑中枢与经控制台反代都要能用。
//   独立: http://127.0.0.1:18080/           -> /api
//   独立: http://127.0.0.1:18080/index.html -> /api
//   反代: http://<ip>:8080/hub              -> /hub/api
//   反代: http://<ip>:8080/hub/index.html  -> /hub/api
//   (这就是"最近通行事件"一直 404 的根因: 原来写死了 '/api/...')
let _P = location.pathname.replace(/\\/+$/,'');
if (_P.endsWith('/index.html')) _P = _P.slice(0, -'/index.html'.length);
const BASE = (_P === '') ? '/api' : _P + '/api';

function say(id, txt, cls){const e=document.getElementById('msg-'+id);
  if(e){e.textContent=txt; e.className='msg '+(cls||'');}}

// ★ C6: 管理口令 —— 只放 sessionStorage(关掉标签页就没了),
//   不进 URL、不写进源码、也不落到服务器上。
//   写操作由 web_console.py 校验 X-Gate-Token 头; 只读接口不需要。
const TOK_KEY='gate_console_token';
function getTok(){try{return sessionStorage.getItem(TOK_KEY)||'';}catch(e){return '';}}
function setTok(v){try{ if(v){sessionStorage.setItem(TOK_KEY,v);}
                       else {sessionStorage.removeItem(TOK_KEY);} }catch(e){}}
function saveTok(){
  const v=(document.getElementById('tok').value||'').trim();
  setTok(v);
  const h=document.getElementById('tokhint');
  if(h){h.textContent = v ? '已记住(本次会话有效)' : '已清除';}
}
function clearTok(){
  setTok(''); document.getElementById('tok').value='';
  const h=document.getElementById('tokhint');
  if(h){h.textContent='已清除';}
}
(function(){const e=document.getElementById('tok');
  if(e){e.value=getTok();
    const h=document.getElementById('tokhint');
    if(h&&getTok()){h.textContent='已记住(本次会话有效)';}}})();

async function j(u,o){
  o=o||{};
  o.headers=Object.assign({}, o.headers||{});
  const t=getTok();
  if(t){o.headers['X-Gate-Token']=t;}
  const r=await fetch(u,o);
  let d=null; try{d=await r.json();}catch(e){d=null;}
  if(r.status===401){
    throw new Error('未授权: 请在页面顶部填入管理口令(改配置/清零需要)');
  }
  // ★ C13: 失败要【状态码与响应体】都看 —— 上游有可能用 200 带着 ok:false 回。
  //   C12 之后反代已经原样透传上游状态码, 这里再补一道"响应体说了算"。
  if(!r.ok || (d && d.ok===false)){
    throw new Error((d&&(d.reason||d.error||d.message))||('HTTP '+r.status));
  }
  return d;}

function num(id){const e=document.getElementById(id);
  const v=parseInt(e.value,10); return isNaN(v)?0:v;}

async function save(id){
  try{
    // ---- 热生效字段: 地点 / 方向 / 计数开关 / 抬杆开关 ----
    await j(BASE+'/channels/'+id,{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({location:document.getElementById('loc-'+id).value,
        direction:document.getElementById('dir-'+id).value,
        count_enabled:document.getElementById('cnt-'+id).checked,
        barrier_enabled:document.getElementById('bar-'+id).checked})});
    // ---- 需重启字段: AI 检测 / RTSP 地址 / 绊线坐标 ----
    const rtspEl=document.getElementById('rtsp-'+id);
    let rtsp=rtspEl.value.trim();
    const masked = rtsp.indexOf('***')>=0;
    const d=await j(BASE+'/channels/'+id+'/draft',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({detect_enabled:document.getElementById('det-'+id).checked,
        rtsp_url:masked?'':rtsp,
        tripwire:{x1:num('twx1-'+id),y1:num('twy1-'+id),
                  x2:num('twx2-'+id),y2:num('twy2-'+id)}})});
    say(id,'已保存（地点/方向/开关已即时生效）；'+(d.message||d.reason||'草稿已保存'),'ok');
  }catch(e){say(id,'保存失败：'+e.message,'err');}
}

async function apply(id){
  // ★ C13: 弹窗文案必须与真实行为一致 ——
  //   apply() 只【校验 + 写入 gate.env.local + 备份旧文件】, 不会重启任何服务。
  //   旧文案承诺会自动重启服务, 会让人以为点一下按钮服务就重启了。
  if(!confirm('将校验并把草稿配置写入 gate.env.local（自动备份旧文件）。\\n'
            +'注意：本操作【不会自动重启服务】，需在板端手动重启 rk-gate 才生效。\\n继续？'))return;
  try{
    const d=await j(BASE+'/config/apply',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({channel_id:id,confirm:true})});
    say(id,d.message||d.reason||'已写入 gate.env.local','ok');
  }catch(e){say(id,'应用失败：'+e.message,'err');}
}

async function sim(id){
  try{
    await j(BASE+'/simulate/pass',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({channel_id:id,track_id:'sim-'+(Date.now()%100000),
        plate:'A339058'})});
    say(id,'已模拟一次过线','ok');
  }catch(e){say(id,'模拟失败：'+e.message,'err');}
}

async function reset(){
  const rsn=document.getElementById('rsn').value;
  try{
    await j(BASE+'/count/reset',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({reason:rsn})});
    location.reload();
  }catch(e){alert('清零失败：'+e.message);}
}

// ★ 按需抓拍: 只在点按钮时抓 1 帧 JPEG, 不常驻拉流(NPU/CPU 增幅≈0)
function snap(id){
  const img=document.getElementById('snap-'+id);
  const hint=document.getElementById('snaphint-'+id);
  if(hint)hint.textContent='抓拍中…';
  const img2=new Image();
  img2.onload=function(){img.src=img2.src;img.style.display='block';
    if(hint)hint.textContent='已更新 '+new Date().toLocaleTimeString();};
  img2.onerror=function(){if(hint)hint.textContent='抓拍失败（相机/中继不可达）';};
  img2.src=BASE+'/snapshot.jpg?ch='+id+'&t='+Date.now();
}

// ★ C14: 4 路低帧率预览 —— 默认【关闭】, 由页面顶部的总开关控制。
//   · 出口唯一: 中枢 /api/preview/<ch>.jpg, 经控制台反代 = /hub/api/preview/<ch>.jpg
//     (BASE 已经是按当前页面路径现算的, 独立跑中枢与经反代都能用)
//   · 服务端按【源 RTSP URL】去重 + 节流(2 FPS), 4 路共用一个源时
//     实际只抓 1 次源帧 —— 这里的 4 个请求是同一份数据。
//   · t=Date.now() 只是浏览器端的缓存破坏参数, 服务端【忽略】它:
//     缓存的 key 是源 URL, 所以 t 绕不过服务端的节流。
//   · 切到后台标签页(document.hidden)自动暂停, 回前台再继续 ——
//     不然一个没人看的标签页会一直占带宽。
const PREV_MS = 500;
let prevOn = false, prevTimer = null;

function prevImgs(){
  return Array.prototype.slice.call(document.querySelectorAll('img.prev'));
}
function prevIds(){
  return prevImgs().map(function(el){return (el.id||'').replace(/^prev-/,'');});
}
function prevTick(){
  if(!prevOn || document.hidden) return;
  prevImgs().forEach(function(el){
    const id=(el.id||'').replace(/^prev-/,'');
    if(!id) return;
    const img2=new Image();
    img2.onload=function(){el.src=img2.src;el.style.display='block';};
    img2.onerror=function(){el.style.display='none';};
    // ★ C15: 把【当前输入框里的】绊线坐标一起发过去 —— 改完坐标不用先存
    //   草稿, 下一帧就画出新线位(服务端优先用查询串里的坐标)。
    //   dir 传通道方向, 服务端据此在绊线中点标出 IN/OUT。
    img2.src=BASE+'/preview/'+encodeURIComponent(id)+'.jpg?t='+Date.now()
        +curTripQ(id);
  });
}
// 取某一路当前的绊线坐标与方向(供预览实时叠加)
function curTripQ(id){
  const g=function(n){const e=document.getElementById(n+'-'+id);
                       return e?e.value:'';};
  const tw=[g('twx1'),g('twy1'),g('twx2'),g('twy2')].join(',');
  const dirEl=document.getElementById('dir-'+id);
  const dir=dirEl?dirEl.value:'';
  return '&tw='+encodeURIComponent(tw)+'&dir='+encodeURIComponent(dir);
}
function prevStart(){
  prevTick();
  if(prevTimer) clearInterval(prevTimer);
  prevTimer=setInterval(prevTick, PREV_MS);
}
function prevStop(){
  if(prevTimer){clearInterval(prevTimer);prevTimer=null;}
  prevImgs().forEach(function(el){el.style.display='none';el.removeAttribute('src');});
}
function togglePrev(){
  prevOn=!prevOn;
  const b=document.getElementById('prevbtn');
  const h=document.getElementById('prevhint');
  if(b) b.textContent = prevOn ? '暂停 4 路低帧率预览' : '开启 4 路低帧率预览';
  if(prevOn){
    prevStart();
    if(h) h.textContent='预览已开启（每 500 ms 一次；切到后台标签页会自动暂停）';
  }else{
    prevStop();
    if(h) h.textContent='预览已暂停';
  }
}
document.addEventListener('visibilitychange', function(){
  if(document.hidden){ prevStop(); }
  else if(prevOn){ prevStart(); }
});

async function evs(){
  const tb=document.getElementById('evbody');
  try{
    const d=await j(BASE+'/records');
    const rows=d.records||[];
    if(!rows.length){tb.innerHTML='<tr><td colspan="8">暂无通行记录</td></tr>';return;}
    tb.innerHTML=rows.map(function(r){
      const dir=r.direction==='out'?'出':'进';
      return '<tr><td>'+esc(r.ts)+'</td><td>'+esc(r.channel_id)+'</td>'+
        '<td>'+esc(r.location||'-')+'</td><td>'+dir+'</td>'+
        '<td>'+esc(r.plate||'未识别')+'</td>'+
        '<td>'+(r.counted?'是':'否')+'</td>'+
        '<td>'+(r.relay_ok?'已抬杆':'未抬杆')+'</td>'+
        '<td>'+esc(r.reason||'-')+'</td></tr>';
    }).join('');
  }catch(e){
    tb.innerHTML='<tr><td colspan="8">读取失败：'+esc(e.message)+'</td></tr>';
  }
}
function esc(s){const d=document.createElement('div');
  d.textContent=(s===null||s===undefined)?'':String(s);return d.innerHTML;}
evs();
</script></body></html>""").encode()
