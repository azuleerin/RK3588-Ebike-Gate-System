#!/usr/bin/env bash
# ============================================================================
# rtsp_fanout_relay.sh —— 真实相机的【1 拉 4 播】本地零转码中继(管理脚本)
#
# ★ 为什么需要它(2026-11-26 Phase 1 实测):
#   rk_gate 的 4 路通道【直连远端相机】时, 4 路里只有最先启动的那一路能持续
#   出帧, 其余 3 路的帧号永不推进 -> 看门狗 L2 判卡死 -> 每 ~90 秒重启一次
#   服务。逐项排除后确认: 相机协议层/libav/4xMPP/MP4 源都没问题, 只有
#   "FFmpeg RTSP 客户端直连远端相机"这条路有问题, 而那几个
#   rtsp_transport/stimeout/max_delay/nobuffer/direct 选项写死在 gate_main.cc
#   里, 本阶段 C++ 冻结不能改。
#
#   => 唯一不改 C++ 的解: 板端起一个本地中继, 只从相机拉【1 路】,
#      再在本地零转码地分发给 4 个通道。
#      实测: 4 路全通, 每路 deliv=20.0 满速, "no frame" 从 17~28 条降到 0。
#
# ★ 零转码: H.264 不解码不重编码, 码流 payload 一个字节都不改。
#   中继只在 RTP 层做两件事:
#     1) 在每个 IDR 前面补插 SPS/PPS(相机只在关键帧里带参数集,
#        客户端错过就永远解不出来);
#     2) 重写 seq/ts/ssrc。
#
# 用法:
#   bash scripts/rtsp_fanout_relay.sh start     # 起中继(后台)
#   bash scripts/rtsp_fanout_relay.sh status    # 看状态(不泄密)
#   bash scripts/rtsp_fanout_relay.sh stop      # 停中继
#   bash scripts/rtsp_fanout_relay.sh restart
#
# 产物:
#   PID 文件: /tmp/rtsp_fanout.pid
#   日志:     /tmp/rtsp_fanout.log
#   本地地址: rtsp://127.0.0.1:8555/live   (rk_gate 的 4 路都连这个)
#
# ★ 凭据: 相机的 RTSP 地址从【仓库外】的私密文件读
#   /home/seeed/.config/rk-gate/real_rtsp.url (chmod 600),
#   所以进程命令行里【没有】账号密码, 日志里也做了脱敏。
# ============================================================================
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SERVER="$HERE/rtsp_fanout_server.py"

PORT="${FANOUT_PORT:-8555}"
PATH_URI="${FANOUT_PATH:-/live}"
BIND="${FANOUT_BIND:-127.0.0.1}"
SRC_FILE="${FANOUT_SOURCE_FILE:-/home/seeed/.config/rk-gate/real_rtsp.url}"

PID_FILE=/tmp/rtsp_fanout.pid
LOG_FILE=/tmp/rtsp_fanout.log
# ★ 2026-11-27(P-9): systemd 托管的那个中继, 日志在【实际日志目录】里,
#   不是写死的 /var/log.hdd —— 那里是 armbian-ramlog 的镜像目录,
#   业务日志放那儿会被 rsync 覆盖(P-9 的根因)。
#   同样的覆盖机制在 gate.env.local 里, 读不到就用 /var/log 兜底。
GATE_ENV_LOCAL="${GATE_ENV_LOCAL:-/home/seeed/.config/rk-gate/gate.env.local}"
GATE_LOG_DIR=""
# ★ C0(2026-11-30): 这里只【读数据】, 绝不 source 外挂配置 ——
#   解析规则与 scripts/gate_env_local.sh 的字面量解析器逐条对齐:
#   只认 GATE_LOG_DIR=, 值两端空白剥掉, 两侧成对引号剥掉。
#   (不 source 那个文件: 它是【数据】, 里面写什么都不该被执行。)
if [ -r "$GATE_ENV_LOCAL" ]; then
    _v=$(sed -n 's/^GATE_LOG_DIR=//p' "$GATE_ENV_LOCAL" | tail -1)
    _v="${_v#"${_v%%[![:space:]]*}"}"
    _v="${_v%"${_v##*[![:space:]]}"}"
    if [ "${#_v}" -ge 2 ]; then
        case "$_v" in
            \"*\") _v="${_v:1:${#_v}-2}" ;;
            \'*\') _v="${_v:1:${#_v}-2}" ;;
        esac
    fi
    GATE_LOG_DIR="$_v"
    unset _v
fi
FANOUT_LOG="${GATE_LOG_DIR:-/var/log}/rk-gate-fanout.log"

usage() {
    sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
}

alive() {
    [ -f "$PID_FILE" ] || return 1
    local p; p="$(cat "$PID_FILE" 2>/dev/null)"
    [ -n "$p" ] || return 1
    kill -0 "$p" 2>/dev/null
}

case "${1:-}" in
start)
    if alive; then
        echo "[relay] 已经在跑 (PID $(cat "$PID_FILE"))"
        exit 0
    fi
    # ★ systemd 已经在托管时不要再起一个 —— 端口会被占, 起不来还留一堆日志。
    if command -v systemctl >/dev/null 2>&1 && \
       systemctl is-active --quiet rk-gate-fanout.service 2>/dev/null; then
        spid=$(systemctl show rk-gate-fanout -p MainPID --value 2>/dev/null)
        echo "[relay] 已由 systemd 托管(rk-gate-fanout.service), PID=$spid —— 无需再起"
        exit 0
    fi
    if [ ! -r "$SRC_FILE" ]; then
        echo "[relay] 读不到相机地址文件: $SRC_FILE" >&2
        echo "        里面应该是一行 rtsp://用户名:密码@相机IP:8557/ (权限 600)" >&2
        exit 1
    fi
    if [ ! -r "$SERVER" ]; then
        echo "[relay] 找不到中继服务端: $SERVER" >&2
        exit 1
    fi
    : > "$LOG_FILE"
    nohup python3 "$SERVER" --bind "$BIND" --port "$PORT" --path "$PATH_URI" \
        --source-file "$SRC_FILE" >> "$LOG_FILE" 2>&1 &
    echo $! > "$PID_FILE"
    sleep 2
    if ! alive; then
        echo "[relay] 启动失败, 日志尾部:" >&2
        tail -5 "$LOG_FILE" >&2
        rm -f "$PID_FILE"
        exit 1
    fi
    echo "[relay] 已启动 PID=$(cat "$PID_FILE")  本地地址: rtsp://$BIND:$PORT$PATH_URI"
    echo "[relay] 日志: $LOG_FILE"
    ;;

stop)
    # ★ systemd 托管的也要能停 —— 回滚时"一条命令停干净"很重要。
    if ! alive; then
        if command -v systemctl >/dev/null 2>&1 && \
           systemctl is-active --quiet rk-gate-fanout.service 2>/dev/null; then
            systemctl stop rk-gate-fanout.service 2>&1 | sed 's/^/    /'
            echo "[relay] 已停(systemd 托管的 rk-gate-fanout.service)"
        else
            echo "[relay] 没在跑"
        fi
        rm -f "$PID_FILE"
        exit 0
    fi
    p="$(cat "$PID_FILE")"
    kill "$p" 2>/dev/null
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        alive || break
        sleep 0.3
    done
    if alive; then
        kill -9 "$p" 2>/dev/null
        sleep 0.5
    fi
    rm -f "$PID_FILE"
    echo "[relay] 已停止 (PID $p)"
    ;;

restart)
    "$0" stop
    sleep 1
    "$0" start
    ;;

status)
    # ★ 两种托管方式都要认:
    #   (a) 本脚本自己起的(有 PID 文件);
    #   (b) systemd 托管的 rk-gate-fanout.service(生产推荐, 随开机自启)。
    #   只看 PID 文件的话, systemd 托管时会误报"未运行"。
    if alive; then
        echo "[relay] 状态: 运行中(脚本托管)  PID=$(cat "$PID_FILE")"
        echo "[relay] 本地地址: rtsp://$BIND:$PORT$PATH_URI"
        if command -v ss >/dev/null 2>&1; then
            ss -tn 2>/dev/null | grep -c ":$PORT " | xargs echo "[relay] 本地 $PORT 上的连接数:"
        fi
        echo "[relay] 日志尾部:"
        tail -5 "$LOG_FILE" 2>/dev/null | sed 's/^/    /'
        exit 0
    fi
    if command -v systemctl >/dev/null 2>&1 && \
       systemctl is-active --quiet rk-gate-fanout.service 2>/dev/null; then
        spid=$(systemctl show rk-gate-fanout -p MainPID --value 2>/dev/null)
        echo "[relay] 状态: 运行中(systemd 托管)  PID=$spid"
        echo "[relay] 本地地址: rtsp://$BIND:$PORT$PATH_URI"
        if command -v ss >/dev/null 2>&1; then
            ss -tn 2>/dev/null | grep -c ":$PORT " | xargs echo "[relay] 本地 $PORT 上的连接数:"
        fi
        echo "[relay] 日志尾部:"
        tail -5 "$FANOUT_LOG" 2>/dev/null | sed 's/^/    /'
        exit 0
    fi
    echo "[relay] 状态: 未运行"
    exit 1
    ;;

*)
    usage
    ;;
esac
