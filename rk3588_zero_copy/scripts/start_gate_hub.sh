#!/usr/bin/env bash
# ============================================================================
# start_gate_hub.sh —— Phase 2 业务中枢(gate_hub.py)的启动脚本
#
# ★ 为什么要脚本, 而不是 unit 里直接 ExecStart=python3 ...:
#   ① 日志文件要【先建好目录】再把输出重定向进去 —— systemd 的 append:
#      是在 ExecStart【之前】打开那个文件的, 那时 StateDirectory 可能
#      还没建好, 服务会直接起不来;
#   ② 生产日志的来源路径要【自动探测】: P-9 上板后是
#      /var/lib/rk-gate/logs/rk-gate-error.log, 上板前是
#      /var/log.hdd/rk-gate-error.log —— 硬编码任一个都会在另一种
#      状态下读到错的东西;
#   ③ 外设串口/端口/干跑开关全部走环境变量, 命令行里不出现凭据。
#
# ★ 所有可调项(见 scripts/systemd/rk-gate-hub.service):
#     GATE_HUB_PORT        中枢端口(默认 18080, 只听本机)
#     GATE_HUB_DATA_DIR    数据目录(默认 /var/lib/rk-gate/hub)
#     GATE_HUB_LOG_DIR     日志目录(默认 /var/lib/rk-gate/hub)
#     GATE_HUB_CHANNELS    通道配置(默认 <repo>/config/channels.example.json)
#     GATE_HUB_DRY_RUN     1 = 外设只打日志不发字节(默认 1)
#     GATE_HUB_LOG         日志尾部来源(不给就自动探测)
#     GATE_LED_PORT        LED 屏串口(留空 = 不碰硬件)
#     GATE_RELAY_PORT      抬杆继电器串口(留空 = 不碰硬件)
#     GATE_LED_TCP         LED 走 TCP 时的 host:port
# ============================================================================
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
PROJ="$(cd "$HERE/.." && pwd)"

PORT="${GATE_HUB_PORT:-18080}"
DATA_DIR="${GATE_HUB_DATA_DIR:-/var/lib/rk-gate/hub}"
LOG_DIR="${GATE_HUB_LOG_DIR:-/var/lib/rk-gate/hub}"
CHANNELS="${GATE_HUB_CHANNELS:-$PROJ/config/channels.example.json}"
DRY_RUN="${GATE_HUB_DRY_RUN:-1}"

mkdir -p "$DATA_DIR" "$LOG_DIR" 2>/dev/null || true
LOG_FILE="$LOG_DIR/hub.log"

# ---- 日志尾部来源(生产 rk_gate 的错误日志): 自动探测 ----
#   P-9 上板后走 /var/lib/rk-gate/logs(两棵镜像区之外, 不会被 rsync 覆盖);
#   还没上板时走 /var/log.hdd —— 那时读到的可能是陈旧副本, 但那本来就是
#   P-9 要解决的问题, 不在本脚本的职责范围内。
LOG_SRC=""
for cand in "${GATE_HUB_LOG:-}" \
            /var/lib/rk-gate/logs/rk-gate-error.log \
            /var/log.hdd/rk-gate-error.log ; do
  if [ -n "$cand" ] && [ -r "$cand" ]; then
    LOG_SRC="$cand"
    break
  fi
done

if [ ! -r "$CHANNELS" ]; then
  echo "[hub] ★ 找不到通道配置: $CHANNELS" >&2
  exit 1
fi

# ---- 组装参数 ----
ARGS=(--data-dir "$DATA_DIR" --port "$PORT" --channels "$CHANNELS")
[ "$DRY_RUN" != "0" ] && ARGS+=(--dry-run)
[ -n "$LOG_SRC" ] && ARGS+=(--log "$LOG_SRC")
# 外设串口: 留空 = 不碰硬件(live 模式下中枢自己会告警, 见 hub_config.driver_options)
[ -n "${GATE_LED_PORT:-}" ] && ARGS+=(--led-port "$GATE_LED_PORT")
[ -n "${GATE_RELAY_PORT:-}" ] && ARGS+=(--relay-port "$GATE_RELAY_PORT")
[ -n "${GATE_LED_TCP:-}" ] && ARGS+=(--led-tcp "$GATE_LED_TCP")

{
  echo "[hub] 启动: $PROJ/scripts/gate_hub.py ${ARGS[*]}"
  echo "[hub] 数据目录: $DATA_DIR   日志: $LOG_FILE"
  echo "[hub] 日志尾部来源: ${LOG_SRC:-<未找到, 不消费日志尾部>}"
  echo "[hub] 外设: dry-run=$([ "$DRY_RUN" != "0" ] && echo 1 || echo 0) "\
"LED=${GATE_LED_PORT:-<无>} 继电器=${GATE_RELAY_PORT:-<无>}"
} >&2

# ---- 自己的输出重定向进日志文件, 再 exec 掉本 shell ----
exec >>"$LOG_FILE" 2>&1
exec /usr/bin/python3 "$PROJ/scripts/gate_hub.py" "${ARGS[@]}"
