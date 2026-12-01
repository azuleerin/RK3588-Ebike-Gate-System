#!/usr/bin/env bash
# ============================================================================
# start_web_console_service.sh —— 网页控制台的【板端 systemd 托管】启动脚本
#
# ★ 与 scripts/start_web_console.sh 的区别:
#   start_web_console.sh        —— 给人手动在 PC 上起一个(带 MQTT broker 参数)
#   start_web_console_service.sh —— 给 systemd 托管的板端实例用(本脚本)
#
# ★ 为什么要脚本, 而不是 unit 里直接 ExecStart=python3 ...:
#   ① 日志文件要【先建好目录】再重定向 —— systemd 的 append: 是在
#      ExecStart【之前】打开文件的, 那时 StateDirectory 未必已建好,
#      两者先后关系在不同 systemd 版本上并不一致, 交给脚本自己开才确定;
#   ② 口令文件必须在【仓库外】且权限 600 —— 控制台默认监听 0.0.0.0,
#      而 C6 的规则是"没配到口令 + 非回环 => 写操作一律 401"。
#      这里把路径显式钉死并检查, 免得因为找不到口令而整台落进 deny 模式
#      却没人知道为什么按钮点不动。
#
# ★ 可调项(见 scripts/systemd/rk-web-console.service):
#     GATE_CONSOLE_BIND          监听地址(默认 0.0.0.0, 即 LAN 可达)
#     GATE_CONSOLE_PORT          网页端口(默认 8080)
#     GATE_CONSOLE_LOG_DIR       日志目录(默认 /var/lib/rk-gate/web-console)
#     GATE_CONSOLE_TOKEN_FILE    管理口令文件(默认 ~/.config/rk-gate/console.token)
#     GATE_CONSOLE_NO_VIDEO      1 = 完全不拉视频(默认 1)
# ============================================================================
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
PROJ="$(cd "$HERE/.." && pwd)"

BIND="${GATE_CONSOLE_BIND:-0.0.0.0}"
PORT="${GATE_CONSOLE_PORT:-8080}"
LOG_DIR="${GATE_CONSOLE_LOG_DIR:-/var/lib/rk-gate/web-console}"
TOKEN_FILE="${GATE_CONSOLE_TOKEN_FILE:-/home/seeed/.config/rk-gate/console.token}"
NO_VIDEO="${GATE_CONSOLE_NO_VIDEO:-1}"

mkdir -p "$LOG_DIR" 2>/dev/null || true
LOG_FILE="$LOG_DIR/console.log"

if [ ! -r "$TOKEN_FILE" ]; then
  echo "[web] ★ 警告: 读不到管理口令文件 $TOKEN_FILE —— 写操作将一律 401" >&2
  echo "[web]   生成办法: install -m 600 /dev/null $TOKEN_FILE && openssl rand -hex 16 > $TOKEN_FILE" >&2
fi

ARGS=(--bind "$BIND" --http-port "$PORT" --token-file "$TOKEN_FILE"
      --rtsp-config "$LOG_DIR/rtsp.json")
[ "$NO_VIDEO" != "0" ] && ARGS+=(--no-video)

{
  echo "[web] 启动: $PROJ/scripts/web_console.py ${ARGS[*]}"
  echo "[web] 口令文件: $TOKEN_FILE"
  echo "[web] 日志: $LOG_FILE"
} >&2

exec >>"$LOG_FILE" 2>&1
exec /usr/bin/python3 "$PROJ/scripts/web_console.py" "${ARGS[@]}"
