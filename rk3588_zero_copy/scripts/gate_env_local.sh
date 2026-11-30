#!/usr/bin/env bash
# ============================================================================
# gate_env_local.sh —— 【可选】外挂配置【字面量解析器】(仓库外)
#
# 干什么:
#   若 ${GATE_ENV_LOCAL:-/home/seeed/.config/rk-gate/gate.env.local} 存在,
#   就按与 config/gate.env 【完全相同的解析规则】把里面的 KEY=VALUE
#   读成 shell 变量, 覆盖同名变量。
#   文件不存在时 —— 本脚本什么都不做, 调用方的行为与"没有这个机制"逐字节一致。
#
# ★★★ C0 安全改造(2026-11-30)★★★ —— 这里原来是【. "$GATE_ENV_LOCAL"】
#
#   旧版直接 source 数据文件, 后果:
#     install_gate_service.sh:90 是以【root】身份 source 本脚本的,
#     而本脚本过去又 source【数据文件】 => 数据文件里的任意一行
#     都会以 root 身份被执行。
#     再叠加 web_console 监听 0.0.0.0:8080 且 /hub/api/* 反代无鉴权,
#     就构成一条 LAN -> root 的命令执行路径(已实测复现)。
#
#   现在改成【纯字面量解析】: 逐行按 KEY=VALUE 读, 绝不 source、绝不 eval、
#   绝不触发命令替换/子 shell/通配符展开。数据文件只是【数据】。
#
#   解析规则(与 config/gate.env 同一套, 也与 Python 侧的
#   hub_config.read_env_file / web_console.read_gate_env 一致):
#     1) 空行、# 开头的行 —— 跳过
#     2) 只认形如 GATE_[A-Za-z0-9_]*= 的行; 其它行一律跳过
#        (含 "export FOO=..." 这种 —— "export " 是独立语句, 不属于任何值)
#     3) KEY=VALUE 按【第一个】= 切分
#     4) 值两侧【成对】的引号("..." 或 '...')会被剥掉
#     5) 赋值用 printf -v —— 纯字面量, 不做任何展开
#
# ★ 为什么值两侧的成对引号要剥掉:
#   渲染器 render_channels_to_env.py 对"裸不安全"的值会加单引号,
#   写出来是 GATE_SN='苏板'; 读回来必须是"苏板"而不是"'苏板'"。
#   而 config/gate.env 里 IPM 那几行本来就是 GATE_CH2_IPM="300,622;..."
#   —— 旧版 source 时引号是 shell 语法不进值, 现在解析器要手工还原同样的效果。
#
# ★ 为什么单独抽一个文件:
#   run_gate_service.sh / preflight_gate.sh / install_gate_service.sh /
#   gate_watchdog.sh 都要用它。
#   几份各写一遍必然漂移(本仓库已经吃过"两份逻辑不同步"的亏), 所以统一放这里。
#   (rtsp_fanout_relay.sh 只取一个键, 走自己的字面量提取, 不 source 本文件 ——
#    见该文件里 GATE_LOG_DIR 那段注释。)
#
# 用法:
#   . /path/to/gate_env_local.sh
# ============================================================================

# ★ 允许用环境变量指定外挂文件位置(测试/多实例场景), 默认在仓库外。
GATE_ENV_LOCAL="${GATE_ENV_LOCAL:-/home/seeed/.config/rk-gate/gate.env.local}"

if [ -r "$GATE_ENV_LOCAL" ]; then
    # ★ 逐行读。IFS= 保证行内的空格原样保留; read -r 保证反斜杠不被吃掉。
    while IFS= read -r _gel_line || [ -n "$_gel_line" ]; do
        # 去掉行首空白与行尾 CR(万一文件是 CRLF 换行)
        _gel_line="${_gel_line#"${_gel_line%%[![:space:]]*}"}"
        _gel_line="${_gel_line%$'\r'}"

        # 1) 空行 / 注释行
        case "$_gel_line" in
            ''|'#'*) continue ;;
        esac

        # 2) 键名必须形如 GATE_[A-Za-z0-9_]* ——
        #    "export FOO=..." 不匹配(它以 "export " 开头), 会被跳过。
        if ! [[ "$_gel_line" =~ ^GATE_[A-Za-z0-9_]*= ]]; then
            continue
        fi

        # 3) 按第一个 = 切分
        _gel_key="${_gel_line%%=*}"
        _gel_val="${_gel_line#*=}"

        # 4) 去掉值两端的空白(与 Python 侧 read_env_file 一致)
        _gel_val="${_gel_val#"${_gel_val%%[![:space:]]*}"}"
        _gel_val="${_gel_val%"${_gel_val##*[![:space:]]}"}"

        # 5) 剥掉两侧成对的引号
        if [ "${#_gel_val}" -ge 2 ]; then
            case "$_gel_val" in
                \"*\") _gel_val="${_gel_val:1:${#_gel_val}-2}" ;;
                \'*\') _gel_val="${_gel_val:1:${#_gel_val}-2}" ;;
            esac
        fi

        # 6) ★ 字面量赋值 —— printf -v 不做任何展开, 绝不执行文件里的内容
        #    ★ 不用 export: 与旧版 `.` 的语义逐字节一致 ——
        #      旧版 source 数据文件时也是【普通赋值】, 已有的 GATE_* 变量
        #      (systemd EnvironmentFile= 那条路上本来就是 exported)
        #      重新赋值不丢 export 属性, 新键则不会被导出。
        #      printf -v 与普通赋值的 export 行为实测完全一致。
        printf -v "$_gel_key" '%s' "$_gel_val"
    done < "$GATE_ENV_LOCAL"

    unset _gel_line _gel_key _gel_val
    echo "[gate] 已加载外挂配置: $GATE_ENV_LOCAL" >&2
fi
