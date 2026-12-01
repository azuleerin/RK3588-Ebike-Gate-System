#!/usr/bin/env bash
# ============================================================================
# install_gate_service.sh —— rk_gate 生产守护的一键安装 / 卸载
#
# 用法:
#   sudo scripts/install_gate_service.sh              # 安装 + 立即启动
#   sudo scripts/install_gate_service.sh --no-start   # 只安装不启动
#   sudo scripts/install_gate_service.sh --uninstall   # 卸载(彻底清理)
#   sudo scripts/install_gate_service.sh --uninstall --purge-logs   # 连日志一起删
#
# 安装做了什么:
#   1) 在日志目录下预建 4 个日志文件, 并把属主设成服务用户
#      (systemd 的 StandardOutput=append: 会以服务用户身份打开它们;
#       logrotate 的 "su seeed root" 也要求属主正确)
#   2) 拷 6 个 unit 到 /etc/systemd/system/
#      (业务 + 看门狗 + 崩溃收集 + 中继 + 业务中枢 + 网页控制台)
#   3) 拷 logrotate 规则到 /etc/logrotate.d/
#   4) 建 /etc/rk-gate/systemd_managed 标记 -> 禁止手动再起一个实例
#   5) 建 /run/rk-gate/ 目录 + rk-gate.lock -> flock 互斥锁
#      ★ 目录由 unit 的 RuntimeDirectory=rk-gate 保证 (owner=seeed:seeed),
#        这里先建一份是为了装完就能用; 锁文件本身由启动脚本每次启动时建。
#   6) daemon-reload + enable --now
#
# 卸载做了什么(【绝不残留】, 但【绝不删用户数据】):
#   1) systemctl disable --now (主服务 + 看门狗 + 中继 + 中枢 + 控制台)
#   2) 删 /etc/systemd/system/ 下的 6 个 unit
#   3) 删 /etc/logrotate.d/rk-gate
#   4) 删 /etc/rk-gate/ (含 systemd_managed 标记)
#   5) 删 /run/rk-gate/ (含锁文件与维护标记)
#   6) reset-failed + daemon-reload
#   7) 日志默认【保留】(是证据); 加 --purge-logs 才删
#   ★ 用户数据【一律不删】:
#       /var/lib/rk-gate/hub/            中枢状态目录(审计库 audit.db 在里面)
#       /home/seeed/.config/rk-gate/     控制台管理口令(console.token 在里面)
#     卸载只回收 /etc 下的 unit 与配置 —— 换板/重装时这些数据还要留着用。
#
# ★ 离线自测: 本脚本的安装/卸载路径可以用环境变量重定向到临时目录
#   (见下面 RK_GATE_* 那几行), 单测就是靠它跑完整套安装/卸载的 ——
#   默认值与真机完全一致, 不设置就还是装到 /etc。
# ============================================================================
set -u

SRC="$(cd "$(dirname "$0")" && pwd)"
PROJ="$(cd "$SRC/.." && pwd)"

# ★ 这几个路径可以用环境变量重定向 —— 只给【离线自测】用:
#   单测要在临时目录里跑完整套"安装 -> 卸载", 绝不许碰真机的 /etc,
#   更不许碰到正在跑的服务(所以 systemctl 也要能被替换成桩)。
#   默认值与真机逐字节一致 —— 不设这些变量, 行为与从前一模一样。
UNIT_DIR="${RK_GATE_UNIT_DIR:-/etc/systemd/system}"
LOGROTATE_DIR="${RK_GATE_LOGROTATE_DIR:-/etc/logrotate.d}"
STATE_DIR="${RK_GATE_STATE_DIR:-/etc/rk-gate}"
RUN_DIR="${RK_GATE_RUN_DIR:-/run/rk-gate}"
SYSTEMCTL="${RK_GATE_SYSTEMCTL:-systemctl}"
# systemd 的运行时目录(/run/systemd/system) —— 里面放的是 drop-in,
# 优先级高于我们装的 unit。离线自测时也重定向, 免得误删真机的。
SYSTEMD_RUNTIME_DIR="${RK_GATE_SYSTEMD_RUNTIME_DIR:-/run/systemd/system}"
ENV_FILE="${RK_GATE_ENV_FILE:-$PROJ/config/gate.env}"

# ★ 日志路径重写规则 —— 与验收清单共用同一份(见 logpath_render.sh 的说明)
. "$SRC/logpath_render.sh"

MARK="$STATE_DIR/systemd_managed"
LOCK=$RUN_DIR/rk-gate.lock

# ★ 中枢的状态目录与控制台的管理口令 —— 卸载【绝不】碰它们。
#   HUB_DATA_DIR: 中枢的 StateDirectory(= /var/lib/rk-gate/hub),
#                 audit.db / count_state.json 都在里面, 是审计证据。
#   CONSOLE_TOKEN_FILE: 控制台的写操作口令(C6), 丢了就得重新配。
#   (路径以 unit 里的 Environment=GATE_CONSOLE_TOKEN_FILE= 为准 ——
#    单一事实来源, 两边各写一份早晚会漂移。)
HUB_DATA_DIR="${RK_GATE_HUB_DATA_DIR:-/var/lib/rk-gate/hub}"
_token_from_unit=$(sed -n 's/^Environment=GATE_CONSOLE_TOKEN_FILE=//p' \
                       "$SRC/systemd/rk-web-console.service" 2>/dev/null | head -1)
CONSOLE_TOKEN_FILE="${RK_GATE_TOKEN_FILE:-${_token_from_unit:-/home/seeed/.config/rk-gate/console.token}}"

UNITS=(rk-gate.service rk-gate-watchdog.service rk-collect-crash.service
       rk-gate-fanout.service rk-gate-hub.service rk-web-console.service)
# ★ 这两个 unit【逐字节安装】, 不走日志路径重写:
#   它们的日志与状态目录【刻意】在 /var/lib/rk-gate/{hub,web-console} ——
#   P-9 的假重启就出在 /var/log(zram) 与 /var/log.hdd(镜像区)两棵树上,
#   把它们拉回日志目录等于把受害者又请回来。
#   (render_log_paths 的规则是 s#/var/log/#<LOG_DIR>/#g, 与这两个 unit 里的
#    /var/lib/rk-gate/... 本来就无交集; 这里仍然逐字节装 —— 免得以后有人
#    在 unit 里写了 /var/log/ 前缀, 被悄悄改到日志目录里去。)
VERBATIM_UNITS=(rk-gate-hub.service rk-web-console.service)
LOGROTATE_SRC="$SRC/logrotate/rk-gate"

# ★ 这个 unit 是不是"逐字节安装"那一类?
_is_verbatim() {
    local u="${1:-}" v
    for v in "${VERBATIM_UNITS[@]}"; do
        [ "$u" = "$v" ] && return 0
    done
    return 1
}

# ★ drop-in 目录: rk-gate 依赖本地中继的那条(10-fanout.conf)
#   必须一起装 —— 仓库里有模板但没装到 /etc, 线上是当初手工 cp 的,
#   换板/重装就会丢(2026-11-27 核查发现)。
DROPIN_SRC="$SRC/systemd/rk-gate.service.d/10-fanout.conf"
DROPIN_DST_DIR="$UNIT_DIR/rk-gate.service.d"

DO_INSTALL=1
DO_UNINSTALL=0
DO_START=1
PURGE_LOGS=0

for a in "$@"; do
    case "$a" in
        --uninstall)  DO_UNINSTALL=1; DO_INSTALL=0 ;;
        --purge-logs) PURGE_LOGS=1 ;;
        --no-start)   DO_START=0 ;;
        -h|--help)    sed -n '2,40p' "$0"; exit 0 ;;
        *) echo "未知参数: $a (用 --help 看用法)" >&2; exit 1 ;;
    esac
done

# ---- 必须 root (离线自测模式除外) ----
#   ★ 离线自测: 设置 RK_GATE_OFFLINE_TEST=1 时允许非 root 运行 ——
#     单测要把整套"安装 -> 卸载"跑在临时目录里, 绝不许碰真机的 /etc,
#     更不许碰正在跑的服务(systemctl 也会被换成桩)。
#     这个开关【必须】配合下面的路径重定向一起用, 否则真机路径会因权限
#     不足而直接失败 —— 写不进去, 也就伤不到。
if [ "$(id -u)" != "0" ] && [ "${RK_GATE_OFFLINE_TEST:-0}" != "1" ]; then
    echo "需要 root, 请用: sudo $0 $*" >&2
    exit 1
fi
if [ "${RK_GATE_OFFLINE_TEST:-0}" = "1" ]; then
    # ★ 离线自测模式下【禁止】装到 /etc 下面 —— 防止有人图省事直接跑
    #   "RK_GATE_OFFLINE_TEST=1 sudo install_gate_service.sh" 把真机搞乱。
    case "$UNIT_DIR" in
        /etc/*)
            echo "★ 离线自测模式不许装到 $UNIT_DIR (请把 RK_GATE_UNIT_DIR 指到临时目录)" >&2
            exit 1
            ;;
    esac
fi

# ---- 读配置 ----
if [ ! -r "$ENV_FILE" ]; then
    echo "配置文件读不到: $ENV_FILE" >&2
    exit 1
fi
# shellcheck disable=SC1090
. "$ENV_FILE"
# ★ 2026-11-27(P-9): 也要加载【仓库外】的外挂配置 ——
#   日志目录的最终值可能来自 /home/seeed/.config/rk-gate/gate.env.local
#   (config/gate.env 是 Git 跟踪的禁改文件, 覆盖值只能放外挂文件)。
#   装出来的 unit 与 logrotate 规则要按【最终生效的】日志目录渲染。
# shellcheck disable=SC1091
[ -r "$SRC/gate_env_local.sh" ] && . "$SRC/gate_env_local.sh"

LOG_DIR="${GATE_LOG_DIR:-/var/log}"
SVC_USER="${GATE_SERVICE_USER:-seeed}"

if ! id "$SVC_USER" >/dev/null 2>&1; then
    echo "服务用户不存在: $SVC_USER" >&2
    exit 1
fi

echo "==========================================================="
echo " rk_gate 生产守护 —— $([ $DO_UNINSTALL = 1 ] && echo '卸载' || echo '安装')"
echo "   配置   : $ENV_FILE"
echo "   日志目录: $LOG_DIR"
echo "   服务用户: $SVC_USER"
echo "==========================================================="

# ===========================================================================
# 卸载
# ===========================================================================
if [ "$DO_UNINSTALL" = "1" ]; then
    echo ""
    echo "[1/6] 停服务并取消开机自启"
    # ★ 中枢与控制台也要停 —— 它们现在也归这个脚本管了。
    #   (单元文件删了但服务还在跑, 等于留了个没主人的进程。)
    for u in rk-gate.service rk-gate-watchdog.service rk-gate-fanout.service \
             rk-gate-hub.service rk-web-console.service; do
        "$SYSTEMCTL" disable --now "$u" 2>&1 | sed 's/^/    /' || true
    done
    "$SYSTEMCTL" stop rk-collect-crash.service 2>/dev/null || true

    echo "[2/6] 删除 unit 文件"
    for u in "${UNITS[@]}"; do
        if [ -f "$UNIT_DIR/$u" ]; then
            rm -f "$UNIT_DIR/$u" && echo "    删 $UNIT_DIR/$u"
        fi
        # drop-in 也要删, 否则残留的 Restart=no 之类会一直生效
        d="$SYSTEMD_RUNTIME_DIR/${u}.d"
        if [ -d "$d" ]; then
            rm -rf "$d" && echo "    删 $d"
        fi
    done
    # ★ /etc 下的 drop-in 也要删(脚本自述"绝不残留", 这里补齐)
    if [ -d "$DROPIN_DST_DIR" ]; then
        rm -rf "$DROPIN_DST_DIR" && echo "    删 $DROPIN_DST_DIR"
    fi

    echo "[3/6] 删除 logrotate 规则"
    [ -f "$LOGROTATE_DIR/rk-gate" ] && rm -f "$LOGROTATE_DIR/rk-gate" && echo "    删 $LOGROTATE_DIR/rk-gate"

    echo "[4/6] 删除状态目录与标记"
    [ -f "$MARK" ] && rm -f "$MARK" && echo "    删 $MARK"
    rmdir "$STATE_DIR" 2>/dev/null && echo "    删 $STATE_DIR" || true
    [ -f "$LOCK" ] && rm -f "$LOCK" && echo "    删 $LOCK"
    rm -rf "$RUN_DIR" 2>/dev/null && echo "    删 $RUN_DIR"

    echo "[5/6] daemon-reload + reset-failed"
    "$SYSTEMCTL" daemon-reload
    "$SYSTEMCTL" reset-failed rk-gate.service 2>/dev/null || true
    "$SYSTEMCTL" reset-failed rk-gate-watchdog.service 2>/dev/null || true
    "$SYSTEMCTL" reset-failed rk-gate-hub.service 2>/dev/null || true
    "$SYSTEMCTL" reset-failed rk-web-console.service 2>/dev/null || true

    echo "[6/6] 日志"
    if [ "$PURGE_LOGS" = "1" ]; then
        for f in rk-gate.log rk-gate-error.log rk-gate-watchdog.log \
                 rk-gate-alerts.log rk-gate-crash.log rk-gate-preflight.log; do
            rm -f "$LOG_DIR/$f" "$LOG_DIR/$f".* 2>/dev/null && echo "    删 $LOG_DIR/$f*"
        done
        echo "    日志已全部删除"
    else
        echo "    日志保留在 $LOG_DIR (是证据, 不默认删)"
        echo "    要一起删: sudo $0 --uninstall --purge-logs"
    fi

    # ★★ 用户数据【一律保留】(2026-12-01 v2.7.1) ——
    #   卸载只回收 /etc 下的 unit 与配置, 【绝不】删:
    #     $HUB_DATA_DIR/audit.db   中枢的审计库(每一趟通行的记录)
    #     $CONSOLE_TOKEN_FILE      控制台的管理口令(C6)
    #   换板/重装时这些还要留着; 审计库更是事后追责的证据。
    #   ★ StateDirectory= 的目录在 unit 停止时【不会】被 systemd 删掉
    #     (systemd.exec(5): "The directories specified with StateDirectory= ...
    #      are not removed when the unit is stopped"),
    #     所以这里也不主动删 —— 两边都不动, 数据才是安全的。
    echo ""
    echo "    用户数据保留(不删):"
    [ -d "$HUB_DATA_DIR" ] && echo "      中枢状态目录 $HUB_DATA_DIR"
    [ -f "$CONSOLE_TOKEN_FILE" ] && echo "      控制台口令   $CONSOLE_TOKEN_FILE"

    echo ""
    echo " 卸载完成。残留检查:"
    for u in "${UNITS[@]}"; do
        [ -f "$UNIT_DIR/$u" ] && echo "   ★ 还在: $UNIT_DIR/$u"
    done
    [ -f "$MARK" ] && echo "   ★ 还在: $MARK"
    [ -f "$LOCK" ] && echo "   ★ 还在: $LOCK"
    "$SYSTEMCTL" list-unit-files 2>/dev/null | grep -E "rk-gate" | sed 's/^/   ★ 还在: /' || true
    echo "==========================================================="
    exit 0
fi

# ===========================================================================
# 安装
# ===========================================================================
echo ""
echo "[1/6] 检查前置文件"
for f in "$SRC/preflight_gate.sh" "$SRC/run_gate_service.sh" "$SRC/gate_watchdog.sh" \
         "$ENV_FILE" "$GATE_BIN"; do
    if [ -e "$f" ]; then
        echo "    OK  $f"
    else
        echo "    ★ 缺: $f" >&2
        exit 1
    fi
done
for u in "${UNITS[@]}"; do
    [ -f "$SRC/systemd/$u" ] || { echo "    ★ 缺 unit 源文件: $SRC/systemd/$u" >&2; exit 1; }
done
[ -f "$LOGROTATE_SRC" ] || { echo "    ★ 缺 logrotate 源文件: $LOGROTATE_SRC" >&2; exit 1; }

# ★ 中枢与控制台的启动脚本必须有 x 位 ——
#   unit 的 ExecStart 直接调它们, 少个 x 就是 "Permission denied" 起不来。
#   (从 Windows/压缩包拷过来、或者 git 检出时丢了模式位, 都会这样。)
for f in "$SRC/start_gate_hub.sh" "$SRC/start_web_console_service.sh"; do
    if [ ! -f "$f" ]; then
        echo "    ★ 缺启动脚本: $f" >&2
        exit 1
    fi
    chmod 0755 "$f" 2>/dev/null || true
    echo "    OK  $f ($(stat -c '%a' "$f" 2>/dev/null || echo '?'))"
done

# ★ 控制台管理口令(C6 的硬要求) —— 缺了【不阻断】核心安装:
#   控制台照样能起来(只读看板有用), 但所有写操作一律 401, 这是设计如此。
#   这里只把生成办法说清楚; ★ 脚本【绝不】自动写口令 ——
#   自动生成一个弱口令, 等于给 LAN 上所有人开后门。
if [ -r "$CONSOLE_TOKEN_FILE" ]; then
    echo "    OK  管理口令 $CONSOLE_TOKEN_FILE"
else
    echo "    ★ 缺管理口令 $CONSOLE_TOKEN_FILE"
    echo "      控制台仍会启动, 但所有写操作一律 401(C6 的规矩)。生成办法:"
    echo "        sudo install -m 600 /dev/null $CONSOLE_TOKEN_FILE"
    echo "        sudo sh -c 'openssl rand -hex 16 > $CONSOLE_TOKEN_FILE'"
    echo "      ★ 本脚本不会替你生成口令 —— 自动写个弱口令等于给 LAN 开门。"
fi

echo ""
echo "[2/6] 预建日志文件并赋权 (属主 $SVC_USER)"
mkdir -p "$LOG_DIR"
for f in rk-gate.log rk-gate-error.log rk-gate-watchdog.log \
         rk-gate-alerts.log rk-gate-crash.log rk-gate-preflight.log \
         rk-gate-fanout.log; do
    p="$LOG_DIR/$f"
    if [ ! -e "$p" ]; then
        touch "$p"
        echo "    建 $p"
    fi
    chown "$SVC_USER":"$SVC_USER" "$p" 2>/dev/null || true
    chmod 0640 "$p"
done
echo "    属主/权限已设为 $SVC_USER:0640"

echo ""
echo "[3/6] 拷贝 systemd unit (日志路径按 GATE_LOG_DIR=$LOG_DIR 重写)"
# ★ 重写规则走共享件 scripts/logpath_render.sh —— 与验收清单的【3】项
#   用的是【同一条规则】, 两边不可能漂移。
#   (原来这里是 "if /var/log 就 cp, 否则 sed" 两个分支; LOG_DIR=/var/log 时
#    sed 是恒等变换, 已实测与 cp 逐字节相同, 所以统一成一条。)
mkdir -p "$UNIT_DIR"
for u in "${UNITS[@]}"; do
    if _is_verbatim "$u"; then
        # ★ 中枢/控制台: 逐字节装, 【不做】日志路径重写 ——
        #   它们的日志与状态目录【刻意】在 /var/lib/rk-gate/{hub,web-console},
        #   绝不能被日志目录(可能是 /var/log 或 /var/log.hdd 那两棵镜像树)带走。
        install -m 0644 "$SRC/systemd/$u" "$UNIT_DIR/$u" \
            || { echo "    ★ 拷贝失败: $u" >&2; exit 1; }
    else
        render_log_paths "$SRC/systemd/$u" "$LOG_DIR" "$UNIT_DIR/$u" \
            || { echo "    ★ 重写失败: $u" >&2; exit 1; }
        chmod 0644 "$UNIT_DIR/$u"
    fi
    echo "    -> $UNIT_DIR/$u"
done

# ★ 装完再核对一遍: 中枢与控制台的状态目录必须还是 /var/lib/rk-gate/...
#   (万一以后有人改了渲染规则, 这一行会当场抓住, 而不是等板子跑歪了才发现)
for u in "${VERBATIM_UNITS[@]}"; do
    case "$u" in
        rk-gate-hub.service)    _want=/var/lib/rk-gate/hub ;;
        rk-web-console.service) _want=/var/lib/rk-gate/web-console ;;
    esac
    grep -q -- "$_want" "$UNIT_DIR/$u" || {
        echo "    ★ $u 里找不到状态目录 $_want —— 安装中止" >&2
        exit 1
    }
done
echo "    中枢/控制台的状态目录保持 /var/lib/rk-gate/{hub,web-console}(未随日志目录改写)"

# ★ 清理遗留的 drop-in:
#   drop-in 放在 /run/systemd/system/<unit>.d/ 下, 优先级高于我们装的 unit,
#   装 unit 是【覆盖不掉】它的 —— 烤机时留下的 `Restart=no` 会让看门狗
#   挂掉后不自动重启, 守护链就断了一截。重装必须把它清掉。
for u in "${UNITS[@]}"; do
    d="$SYSTEMD_RUNTIME_DIR/${u}.d"
    if [ -d "$d" ]; then
        rm -rf "$d"
        echo "    清理遗留 drop-in: $d"
    fi
done

# ★ 装 drop-in: rk-gate 依赖本地中继(Phase 1)
#   没有它, rk-gate 与中继就没有顺序关系 —— 中继慢起 1 秒, 4 路就开不了源。
#   用的是 Wants(不是 Requires): 中继崩了不应该把业务一起停掉。
[ -f "$DROPIN_SRC" ] || { echo "    ★ 缺 drop-in 源文件: $DROPIN_SRC" >&2; exit 1; }
mkdir -p "$DROPIN_DST_DIR"
install -m 0644 "$DROPIN_SRC" "$DROPIN_DST_DIR/10-fanout.conf"
echo "    -> $DROPIN_DST_DIR/10-fanout.conf"

echo ""
echo "[4/6] 拷贝 logrotate 规则"
mkdir -p "$LOGROTATE_DIR"
render_log_paths "$LOGROTATE_SRC" "$LOG_DIR" "$LOGROTATE_DIR/rk-gate" \
    || { echo "    ★ 重写失败: logrotate 规则" >&2; exit 1; }
chmod 0644 "$LOGROTATE_DIR/rk-gate"
echo "    -> $LOGROTATE_DIR/rk-gate"

echo ""
echo "[5/6] 建状态标记与互斥锁"
mkdir -p "$STATE_DIR" && chmod 0755 "$STATE_DIR"
printf 'installed_by=install_gate_service.sh\ninstalled_at=%s\nlog_dir=%s\n' \
    "$(date '+%F %T')" "$LOG_DIR" > "$MARK"
chmod 0644 "$MARK"
echo "    标记 $MARK"

mkdir -p "$RUN_DIR" && chmod 0755 "$RUN_DIR"
chown "$SVC_USER":"$SVC_USER" "$RUN_DIR" 2>/dev/null || true
touch "$LOCK" 2>/dev/null || true
chown "$SVC_USER":"$SVC_USER" "$LOCK" 2>/dev/null || true
chmod 0666 "$LOCK" 2>/dev/null || true
echo "    锁   $LOCK (owner $SVC_USER)"

# ★ 把 gate.env 里的锁路径切回标准位置。
#   前提: 刚装的 unit 带 RuntimeDirectory=rk-gate (scripts/systemd/rk-gate.service),
#         systemd 启动时会建 /run/rk-gate/ 且属主 = 服务用户 -> 锁文件建得出来。
#   没有这个前提就切 = 服务又起不来(2026-11-21 那次就是死在这)。
#   ★ 用 cat > 而不是 sed -i: sed -i 会换 inode, 属主变成 root,
#     而 gate.env 必须保持 $SVC_USER 可写(现场只改这个文件)。
if grep -q '^GATE_LOCK_FILE=' "$ENV_FILE" 2>/dev/null; then
    if grep -q "^GATE_LOCK_FILE=${LOCK}\$" "$ENV_FILE" 2>/dev/null; then
        echo "    配置 锁路径已是标准值 $LOCK"
    else
        _old=$(grep -m1 '^GATE_LOCK_FILE=' "$ENV_FILE" | cut -d= -f2-)
        if sed "s#^GATE_LOCK_FILE=.*#GATE_LOCK_FILE=$LOCK#" "$ENV_FILE" > "$ENV_FILE.new" 2>/dev/null; then
            cat "$ENV_FILE.new" > "$ENV_FILE" && rm -f "$ENV_FILE.new"
            echo "    配置 锁路径 ${_old} -> $LOCK"
        else
            rm -f "$ENV_FILE.new"
            echo "    配置 锁路径改写失败, 请手工把 GATE_LOCK_FILE 改成 $LOCK"
        fi
    fi
fi

echo ""
echo "[6/6] daemon-reload + enable"
"$SYSTEMCTL" daemon-reload
if [ "$DO_START" = "1" ]; then
    # ★ 中继也要 enable: 板子重启后 4 路真实 RTSP 要能自己拉起来。
    #   中枢与控制台同样要 enable —— 它们现在也归这个脚本管。
    "$SYSTEMCTL" enable rk-gate.service rk-gate-watchdog.service \
        rk-gate-fanout.service rk-gate-hub.service rk-web-console.service 2>&1 | sed 's/^/    /'
    # ★ 用 restart 而不是 start —— start 对【已经在跑】的服务是空操作,
    #   改了 gate.env / unit 之后重装, 配置就不会生效(踩过)。
    #   restart 对没跑的服务等价于 start。
    # ★ 顺序: 中继先起来, 再起业务(rk-gate 侧有 After=rk-gate-fanout.service,
    #   这里再显式排一次, 免得 restart 的时候两边抢)。
    # ★ 中继的源地址(真实相机的 RTSP)在仓库外:
    #   /home/seeed/.config/rk-gate/real_rtsp.url
    #   没有它就别去重启中继 —— 回滚到 MP4 模式时那个文件可能本来就不存在,
    #   这时重启中继只会让它起不来并反复重试(业务不受影响: rk-gate 侧是
    #   Wants= 不是 Requires=, 中继缺失/起不来都不挡业务启动)。
    _fanout_src=/home/seeed/.config/rk-gate/real_rtsp.url
    if [ -r "$_fanout_src" ]; then
        "$SYSTEMCTL" restart rk-gate-fanout.service
    else
        echo "    跳过重启 rk-gate-fanout (没有 $_fanout_src, 中继没有源地址)"
        echo "    ★ 回滚到 MP4 模式时这是正常的; rk-gate 用 Wants=, 不依赖中继"
    fi
    "$SYSTEMCTL" restart rk-gate.service
    "$SYSTEMCTL" restart rk-gate-watchdog.service
    # ★ 中枢先起, 控制台再起 —— 控制台的 unit 里是 Wants=rk-gate-hub.service,
    #   反代要把 /hub/api/* 转给中枢; 中枢还没起来时控制台的只读看板照样能用。
    "$SYSTEMCTL" restart rk-gate-hub.service
    "$SYSTEMCTL" restart rk-web-console.service
    sleep 3
    echo ""
    echo "    状态:"
    "$SYSTEMCTL" --no-pager --lines=0 status rk-gate.service 2>&1 | head -6 | sed 's/^/    /'
    "$SYSTEMCTL" --no-pager --lines=0 status rk-gate-fanout.service 2>&1 | head -4 | sed 's/^/    /'
    "$SYSTEMCTL" --no-pager --lines=0 status rk-gate-watchdog.service 2>&1 | head -4 | sed 's/^/    /'
    "$SYSTEMCTL" --no-pager --lines=0 status rk-gate-hub.service 2>&1 | head -4 | sed 's/^/    /'
    "$SYSTEMCTL" --no-pager --lines=0 status rk-web-console.service 2>&1 | head -4 | sed 's/^/    /'
else
    "$SYSTEMCTL" enable rk-gate.service rk-gate-watchdog.service \
        rk-gate-fanout.service rk-gate-hub.service rk-web-console.service 2>&1 | sed 's/^/    /'
    echo "    (--no-start: 已 enable, 未启动)"
fi

echo ""
echo "==========================================================="
echo " 安装完成。验收命令:"
echo "   systemctl status rk-gate.service"
echo "   systemctl status rk-gate-hub.service      # 业务中枢(18080, 只听本机)"
echo "   systemctl status rk-web-console.service   # 网页控制台(8080)"
echo "   tail -f $LOG_DIR/rk-gate-error.log"
echo "   cat $LOG_DIR/rk-gate-preflight.log | tail -30"
echo "   systemctl stop rk-gate          # 停止"
echo "   sudo touch $RUN_DIR/paused     # 维护窗口(看门狗闭嘴)"
echo "==========================================================="
