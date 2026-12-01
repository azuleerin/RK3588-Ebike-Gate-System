#!/usr/bin/env bash
# ============================================================================
# apply_p9_log_hardening.sh —— P-9 一键落地脚本(把业务日志搬出 ramlog 镜像区)
#
# ★★ 需要 root, 会重启 rk-gate / rk-gate-fanout / rk-gate-watchdog ★★
#   (unit 里的 StandardOutput=append: 路径是【装的时候烤进文件】的,
#    换目录必须重装 unit 并重启服务, 没有别的办法)
#
# 用法:
#   sudo scripts/apply_p9_log_hardening.sh --dry-run   # 只看要做什么, 不改任何东西
#   sudo scripts/apply_p9_log_hardening.sh             # 真做
#
# ---------------------------------------------------------------------------
# 它到底在修什么(根因, 证据在 scripts/logrotate/rk-gate 的 P-9 注释里):
#
#   /var/log(zram) 与 /var/log.hdd(真实盘)是 armbian-ramlog 互为镜像的两棵树,
#   而 /etc/systemd/system/logrotate.service 每次跑 logrotate 都会:
#       ExecStartPre  -> armbian-ramlog write       (rsync /var/log -> /var/log.hdd)
#       ExecStartPost -> armbian-ramlog postrotate  (cat + touch -r, 搬回 /var/log)
#   业务日志在两棵树里同名, 于是 RAM->HDD 那次 rsync 会用【陈旧】副本覆盖掉
#   /var/log.hdd 上的【活】日志; rsync 落盘是"临时文件 + rename", 活日志的旧
#   inode 被 unlink -> 业务进程的 stderr fd 变成 "(deleted)" 的孤儿 inode ->
#   路径上的文件不再被写、mtime 被冻 -> 看门狗 L1 判"整机心跳停了" -> 假重启。
#
#   所以根治只有一个办法: 业务日志【既不在 /var/log 树、也不在 /var/log.hdd 树】。
#   目标目录: /var/lib/rk-gate/logs(105G 真实盘, 与两棵树都无关,
#             Armbian 升级也不会覆盖它 —— 不去改 /etc/default/armbian-ramlog)
#
# ★ 为什么用"仓库外的 gate.env.local" 放 GATE_LOG_DIR:
#   config/gate.env 是被 Git 跟踪的【禁改文件】, 现场覆盖值只能放仓库外 ——
#   与 RTSP 凭据同一个机制(scripts/gate_env_local.sh)。
#
# ★ 本脚本绝不打印 gate.env.local 的内容(里面可能有相机凭据),
#   也绝不写入任何密码。
# ============================================================================
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
PROJ="$(cd "$HERE/.." && pwd)"
ENV_LOCAL="${GATE_ENV_LOCAL:-/home/seeed/.config/rk-gate/gate.env.local}"
NEW_LOG_DIR="${P9_NEW_LOG_DIR:-/var/lib/rk-gate/logs}"
SVC_USER="${GATE_SERVICE_USER:-seeed}"
DRY_RUN=0

for a in "$@"; do
    case "$a" in
        --dry-run|-n) DRY_RUN=1 ;;
        --new-log-dir=*) NEW_LOG_DIR="${a#--new-log-dir=}" ;;
        -h|--help) sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "未知参数: $a" >&2; exit 2 ;;
    esac
done

# ---- 安全护栏: 目标目录绝不能落回那两棵树里 ----
case "$NEW_LOG_DIR" in
    /var/log|/var/log/*|/var/log.hdd|/var/log.hdd/*)
        echo "拒绝执行: 目标目录 $NEW_LOG_DIR 落在 ramlog 的镜像区里, 会把 P-9 装回去" >&2
        exit 2 ;;
esac

run() {
    if [ "$DRY_RUN" = "1" ]; then
        echo "    [dry-run] $*"
    else
        "$@"
    fi
}

if [ "$DRY_RUN" != "1" ] && [ "$(id -u)" != "0" ]; then
    echo "需要 root, 请用: sudo $0 $*" >&2
    exit 1
fi

echo "==========================================================="
echo " P-9 加固: 业务日志迁出 ramlog 镜像区"
echo "   目标目录 : $NEW_LOG_DIR"
echo "   外挂配置 : $ENV_LOCAL"
echo "   模式     : $([ $DRY_RUN = 1 ] && echo 'dry-run(什么都不改)' || echo '真做')"
echo "==========================================================="

# ---------------------------------------------------------------------------
echo ""
echo "[1/6] 迁移业务日志"
run mkdir -p "$NEW_LOG_DIR"
run chown "$SVC_USER":"$SVC_USER" "$NEW_LOG_DIR"
run chmod 0750 "$NEW_LOG_DIR"
echo "    目录就绪 $NEW_LOG_DIR"

# 把两棵树里的业务日志都搬过来(搬, 不是删 —— 它们是 P-9 的现场证据)
for src in /var/log /var/log.hdd; do
    [ -d "$src" ] || continue
    for f in "$src"/rk-gate*.log "$src"/rk-gate*.log.[0-9]* "$src"/rk-gate*.log.gz; do
        [ -e "$f" ] || continue
        base="$(basename "$f")"
        dst="$NEW_LOG_DIR/$base"
        if [ -e "$dst" ]; then
            dst="$NEW_LOG_DIR/${base}.from$(basename "$src")"
        fi
        echo "    搬 $f -> $dst"
        run mv "$f" "$dst"
    done
done
echo "    (搬完这两棵树里就没有业务日志了, ramlog 的镜像再也碰不到它们)"

# ---------------------------------------------------------------------------
echo ""
echo "[2/6] 写 GATE_LOG_DIR 到仓库外的外挂配置"
if [ ! -f "$ENV_LOCAL" ]; then
    echo "    外挂配置不存在, 新建"
    run touch "$ENV_LOCAL"
    run chmod 0600 "$ENV_LOCAL"
fi
if grep -q '^GATE_LOG_DIR=' "$ENV_LOCAL" 2>/dev/null; then
    echo "    已有 GATE_LOG_DIR, 改写"
    run sed -i "s#^GATE_LOG_DIR=.*#GATE_LOG_DIR=$NEW_LOG_DIR#" "$ENV_LOCAL"
else
    echo "    追加 GATE_LOG_DIR=$NEW_LOG_DIR"
    run sh -c "printf '\n# ---- P-9(2026-11-27): 业务日志搬出 ramlog 镜像区 ----\nGATE_LOG_DIR=$NEW_LOG_DIR\n' >> '$ENV_LOCAL'"
fi
run chmod 0600 "$ENV_LOCAL"
echo "    ★ 只改了 GATE_LOG_DIR 一项, 文件里的其它内容(可能有凭据)原样保留"

# ---------------------------------------------------------------------------
echo ""
echo "[3/6] 重装 systemd unit 与 logrotate 规则(按新日志目录渲染)"
if [ "$DRY_RUN" = "1" ]; then
    echo "    [dry-run] $HERE/install_gate_service.sh"
    echo "    [dry-run] 它会: 停服务 -> 装 unit/drop-in/logrotate -> daemon-reload"
    echo "    [dry-run]         -> enable -> 重启 中继/业务/看门狗"
else
    "$HERE/install_gate_service.sh" || { echo "安装失败, 请看上面的输出" >&2; exit 1; }
fi

# ---------------------------------------------------------------------------
echo ""
echo "[4/6] 核对装出来的路径"
for f in /etc/systemd/system/rk-gate.service \
         /etc/systemd/system/rk-gate-fanout.service \
         /etc/systemd/system/rk-gate-watchdog.service \
         /etc/logrotate.d/rk-gate; do
    if [ -f "$f" ]; then
        # ★ grep -c 在"没匹配"时会【打印 0 并返回 1】, 所以这里必须用 `|| true`
        #   而不是 `|| echo 0` —— 后者会多出一个 0, 输出变成 "0\n0 处"。
        hits=$(grep -c "$NEW_LOG_DIR" "$f" 2>/dev/null || true)
        old=$(grep -c "/var/log.hdd" "$f" 2>/dev/null || true)
        echo "    $f : 新目录 $hits 处 / 旧目录 $old 处"
    fi
done

# ---------------------------------------------------------------------------
echo ""
echo "[5/6] 核对 drop-in 与服务状态"
if [ -f /etc/systemd/system/rk-gate.service.d/10-fanout.conf ]; then
    echo "    drop-in 在位: $(grep -c 'rk-gate-fanout.service' /etc/systemd/system/rk-gate.service.d/10-fanout.conf) 处引用"
else
    echo "    ★ drop-in 不在位!"
fi
if [ "$DRY_RUN" != "1" ]; then
    for u in rk-gate-fanout.service rk-gate.service rk-gate-watchdog.service; do
        printf "    %-26s %s / %s\n" "$u" \
            "$(systemctl is-active "$u" 2>/dev/null)" \
            "$(systemctl is-enabled "$u" 2>/dev/null)"
    done
fi

# ---------------------------------------------------------------------------
echo ""
echo "[6/6] 验证: 业务日志不再落在镜像区"
for d in /var/log /var/log.hdd; do
    n=$(ls "$d"/rk-gate*.log 2>/dev/null | wc -l)
    echo "    $d 里还有 $n 个业务日志文件(应为 0)"
done
if [ "$DRY_RUN" != "1" ]; then
    echo ""
    echo "  收尾自检:"
    echo "    · 看新日志:  tail -f $NEW_LOG_DIR/rk-gate-error.log"
    echo "    · 看告警  :  tail -f $NEW_LOG_DIR/rk-gate-alerts.log"
    echo "    · 4 路在跑 :  ls -l /proc/\$(systemctl show rk-gate -p MainPID --value)/fd | grep rk-gate"
    echo "    ★ 若 fd 后面带 '(deleted)', 说明还踩在镜像区里, 把上面的输出发回来"
fi

echo ""
echo "==========================================================="
echo " 完成。"
echo "==========================================================="
