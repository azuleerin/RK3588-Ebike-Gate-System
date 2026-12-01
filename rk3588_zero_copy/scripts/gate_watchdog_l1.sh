#!/usr/bin/env bash
# ============================================================================
# gate_watchdog_l1.sh —— 看门狗 L1(日志心跳)的判定逻辑, 单独抽出来
#
# ★ 为什么抽出来:
#   gate_watchdog.sh 是个【死循环脚本】, 没法直接单测。
#   把 L1 的判定抽成纯函数, 主循环调用它, 单测也调用它 ——
#   一份逻辑, 两边用, 不会漂移。
#
# ★ l1_sink_state <err_log> <pid>  ->  OK | BROKEN
#   判"日志管道是不是断了":
#     OK     —— 进程的 stderr 还指着 err_log 这个文件(一切正常)
#     BROKEN —— 进程的 stderr 指着别的东西, 典型是:
#                 "/var/log.hdd/rk-gate-error.log (deleted)"  (被 unlink 的旧 inode)
#               日志还在写, 只是写进了无名的孤儿 inode, 路径上的文件不再更新。
#
#   ★ 为什么必须分开: "日志管道断了"与"整机卡死"是两回事。
#     处置一样(重启服务, 让它重新打开日志), 但结论不能混 ——
#     写成"整机卡死"会把排查方向带偏(以为业务线程卡了, 其实是日志被换了)。
#
# ★ l1_rotation_kind <err_log> <prev_inode> ->  SAME | ROTATED | UNKNOWN
#   判日志文件是不是刚被轮转/替换过(inode 变了):
#     SAME    —— inode 没变, 说明是 copytruncate(同一个 inode 被清零)
#     ROTATED —— inode 变了, 说明是改名式轮转或文件被重建 -> 重新计时
#
# 用法:
#   . scripts/gate_watchdog_l1.sh
# ============================================================================

# ---- L1: 日志管道状态 ----
l1_sink_state() {
    local err_log="${1:-}" pid="${2:-}" fd2
    [ -n "$err_log" ] || { echo "UNKNOWN"; return; }
    if [ -z "$pid" ] || [ "$pid" = "0" ]; then
        echo "UNKNOWN"
        return
    fi
    fd2=$(readlink "/proc/$pid/fd/2" 2>/dev/null || echo "")
    if [ -z "$fd2" ]; then
        echo "UNKNOWN"
    elif [ "$fd2" = "$err_log" ]; then
        echo "OK"
    else
        # ★ (deleted) 是最典型的一种: 文件被 unlink 了, 进程还攥着旧 inode
        echo "BROKEN"
    fi
}

# ---- L1: 日志文件是不是刚被换过 ----
l1_rotation_kind() {
    local err_log="${1:-}" prev="${2:-0}" inode
    inode=$(stat -c %i "$err_log" 2>/dev/null || echo 0)
    if [ "$inode" = "0" ]; then
        echo "UNKNOWN"
    elif [ "$inode" = "$prev" ]; then
        echo "SAME"
    else
        echo "ROTATED"
    fi
}

# ---- L1: 日志有多久没更新了(秒) ----
l1_log_age() {
    local err_log="${1:-}" now="${2:-}" mt
    mt=$(stat -c %Y "$err_log" 2>/dev/null || echo 0)
    if [ "$mt" = "0" ]; then
        echo "999999"
        return
    fi
    echo $((now - mt))
}
