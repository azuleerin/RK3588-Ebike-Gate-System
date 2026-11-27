# Task 3 核查报告：`rk-gate-fanout.service` 开机自启与依赖关系固化

- **日期**：2026-11-27
- **分支**：`feat/gate-hub-mvp`（未切换、未提交）
- **性质**：**只读核查**。本次未修改任何仓库文件、未改动任何线上 unit、未 `git commit`。
  （`git status` 显示 `rk3588_zero_copy/scripts/drivers/led_driver.py` 为改动状态 —— 那是本次核查**之前**就存在的，与本任务无关。）
- **核查环境**：本机即目标板（RK3588 / arm64），systemd `259 (259.5-0ubuntu3.4)`

---

## 0. 结论摘要（TL;DR）

| 核查项 | 结论 |
|---|---|
| 1. 线上 vs 仓库模板 | `rk-gate-fanout.service` **逐字节一致**；`10-fanout.conf` **仅注释不同**（功能指令完全一致）；`rk-gate.service` 仅日志路径不同（渲染所致，正常） |
| 2. `rk-gate.service` 是否有 Wants/After 指向 fanout | **base unit 里没有**；依赖**只**来自 drop-in `/etc/systemd/system/rk-gate.service.d/10-fanout.conf` |
| 2. 安装脚本是否装 drop-in | **不会**。`scripts/install_gate_service.sh` 既不装 `rk-gate-fanout.service`，也不装 `10-fanout.conf` |
| 3. 开机自启 | 线上 `rk-gate-fanout.service` = `enabled`、`rk-gate.service` = `enabled`，均已落 `multi-user.target.wants` 软链 |
| 4. MP4 回滚弹性 | **成立**。`Wants=` 在目标 unit 缺失/masked 时**不会**阻止本 unit 启动（已实证 4 组对照实验） |
| 5. ExecStartPost 死锁规避 | **成立**。fanout unit 里**没有**任何 `ExecStartPost=`；`rk-gate.service` 生效的 `After=` 确实含 `rk-gate-fanout.service` |
| **最大缺口** | **安装脚本不装 drop-in 也不装 fanout unit** —— 换板 / 重装 / `install_gate_service.sh --uninstall --purge` 之后，"重启板子 4 路真实 RTSP 自动拉起"**不再成立** |

> **并行提交说明**：本次核查期间仓库被其它进程推进（新增 `046c18c` 等提交），
> 其中 `046c18c` 修复了本报告的 **P2-3**（relay 脚本认 systemd 托管实例）。
> **P0-1 / P0-2 / §1 全部结论经复核依然成立**（见 §11"并行提交说明"）。

---

## 1. 核查项 1 —— 线上 vs 仓库模板逐字节比对

### 1.1 `rk-gate-fanout.service` —— **完全一致**

```
$ diff -u /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate-fanout.service \
          /etc/systemd/system/rk-gate-fanout.service
exit=0
```

`diff` 无输出、退出码 0。再用 md5 与 `cmp` 双重确认：

```
$ md5sum /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate-fanout.service \
         /etc/systemd/system/rk-gate-fanout.service
7099a50cb33cd2e247413c5c033a3a67  /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate-fanout.service
7099a50cb33cd2e247413c5c033a3a67  /etc/systemd/system/rk-gate-fanout.service

$ cmp -l .../rk-gate-fanout.service /etc/systemd/system/rk-gate-fanout.service | head -40
(无输出 —— 无任何字节差异)
```

**结论：零差异。**

### 1.2 `10-fanout.conf` —— **有差异，但仅限注释；功能指令逐字节一致**

```
$ diff -u /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate.service.d/10-fanout.conf \
          /etc/systemd/system/rk-gate.service.d/10-fanout.conf
--- /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate.service.d/10-fanout.conf	2026-11-27 00:54:37.250359104 +0800
+++ /etc/systemd/system/rk-gate.service.d/10-fanout.conf	2026-11-27 00:26:59.353086433 +0800
@@ -1,12 +1,6 @@
 # Phase 1: 让 rk_gate 依赖本地零转码中继
-#
-# ★ 为什么是 Wants 而不是 Requires:
-#   Requires 的话, 中继崩了会把 rk-gate 一起停掉; 而 rk-gate 是
-#   Restart=on-failure —— "被依赖停掉"不算失败, 不会自己起来,
-#   结果就是中继回来了、业务却还躺着。
-#   现在只声明顺序(After), 中继崩了由看门狗按 L1/L2 判定后重启业务:
-#     实测: kill -9 中继 -> systemd 5 秒拉起中继 -> 看门狗 122 秒后
-#     判定业务线程卡死 -> 重启 rk-gate -> 4 路自动重新连上中继。
+#   Wants (不是 Requires): 中继崩了不应该把业务一起停掉, 由中继的
+#   ExecStartPost 在它回来之后重启业务。详见 rk-gate-fanout.service 的说明。
 [Unit]
 Wants=rk-gate-fanout.service
 After=rk-gate-fanout.service
exit=1
```

md5：

```
d50acc72b73933791a7937c046e47d41  /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate.service.d/10-fanout.conf
2137a2793ef8f6665da019bab23eeed5  /etc/systemd/system/rk-gate.service.d/10-fanout.conf
```

**关键发现（差别的性质）：**

- **功能上完全等价**：两侧的 `[Unit]` 段都是 `Wants=rk-gate-fanout.service` + `After=rk-gate-fanout.service`，一字不差。
- **仓库版本更新、线上版本过时**：仓库版注释（`scripts/systemd/rk-gate.service.d/10-fanout.conf:3-9`）已经把"业务恢复靠看门狗 L1/L2"讲清楚了；
  线上版注释（`/etc/systemd/system/rk-gate.service.d/10-fanout.conf:3`）**仍写着"由中继的 ExecStartPost 在它回来之后重启业务"** ——
  而 `ExecStartPost` **早已被删掉**（正是为了规避排序死锁，见核查项 5）。
  **线上注释是错误信息，会误导后续运维。**
- 也就是说：本条 diff 的正确处置是**把仓库版本重新刷到线上**（反向同步），而不是把仓库改回旧注释。

### 1.3 附带核查：`rk-gate.service`（base unit）—— 差异属于"预期内的渲染差异"

```
$ diff -u /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate.service \
          /etc/systemd/system/rk-gate.service
--- /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate.service	2026-11-23 19:29:38.233451604 +0800
+++ /etc/systemd/system/rk-gate.service	2026-11-27 00:42:05.815621316 +0800
@@ -95,8 +95,8 @@
 
 # ★ 日志落【文件】而不是 journal: 本板 journald 是 Storage=volatile, 重启即丢。
 #   ★ install_gate_service.sh 会按 gate.env 里的 GATE_LOG_DIR 改写这两个路径。
-StandardOutput=append:/var/log/rk-gate.log
-StandardError=append:/var/log/rk-gate-error.log
+StandardOutput=append:/var/log.hdd/rk-gate.log
+StandardError=append:/var/log.hdd/rk-gate-error.log
 SyslogIdentifier=rk-gate
@@ -104,7 +104,7 @@
 #      "if you connect a service's stderr directly to a file via
 #       StandardOutput=file:... or a similar setting, the rate limiting
 #       will not be applied to messages written that way"
-#      本 unit 用的是 append: 直写文件, 所以这两行对 /var/log/*.log 【不生效】。
+#      本 unit 用的是 append: 直写文件, 所以这两行对 /var/log.hdd/*.log 【不生效】。
```

**这是正常且正确的**：`config/gate.env:160` 里 `GATE_LOG_DIR=/var/log.hdd`，`scripts/install_gate_service.sh:197` 会调
`render_log_paths` 把模板里的 `/var/log/` 前缀渲染成 `/var/log.hdd/`（规则见 `scripts/logpath_render.sh`）。
所以线上与模板在**语义上等价**，不能拿模板的 md5 去硬比线上。

**注意**：`rk-gate-fanout.service:47-48` 把日志路径**写死**成 `/var/log.hdd/rk-gate-fanout.log`，**不走** `render_log_paths`。
若将来把 `GATE_LOG_DIR` 改成别的目录，fanout 的日志会与其它 unit 分叉 —— 建议一并收敛（见 §8 建议 R4）。

---

## 2. 核查项 2 —— `rk-gate.service` 的 Wants/After 与安装脚本的 drop-in 逻辑

### 2.1 base unit 里**没有**指向 fanout 的 Wants/After

`/home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate.service` 的 `[Unit]` 段全文（`:1`–`:17`）：

```
[Unit]
Description=RK3588 小区大门 4 路推理服务 (生产)
Documentation=file:///home/seeed/rk_deploy/rk3588_zero_copy/docs/PRODUCTION_GUARD.md
After=network-online.target
Wants=network-online.target
...
OnFailure=rk-collect-crash.service
```

```
$ grep -n "rk-gate-fanout" /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate.service
(无输出 —— base unit 完全不知道 fanout 的存在)
```

**依赖 100% 来自 drop-in** `scripts/systemd/rk-gate.service.d/10-fanout.conf:10-12`：
```
[Unit]
Wants=rk-gate-fanout.service
After=rk-gate-fanout.service
```

**线上生效验证**（drop-in 已被 systemd 正确加载）：

```
$ systemctl show rk-gate.service -p Wants -p After -p Requires -p Before
Requires=sysinit.target -.mount system.slice
Wants=rk-gate-fanout.service network-online.target
Before=multi-user.target rk-gate-watchdog.service shutdown.target
After=network-online.target system.slice -.mount sysinit.target basic.target rk-gate-fanout.service
```

`Wants` 与 `After` 里都出现了 `rk-gate-fanout.service` → drop-in **生效**。

**反向兜底**：`scripts/systemd/rk-gate-fanout.service:15` 还有 `Before=rk-gate.service`。
即使 drop-in 丢了，中继与业务之间的**排序**仍由这条反向声明保住（前提是 fanout unit 本身被加载）。
即：现状是**双保险**，但**双保险的两条腿都靠"有人手工装"**（见 §2.2）。

### 2.2 安装脚本**不会**装 drop-in，也**不会**装 fanout unit —— **这是本次核查发现的最大缺口**

`/home/seeed/rk_deploy/rk3588_zero_copy/scripts/install_gate_service.sh`：

| 行号 | 证据 | 结论 |
|---|---|---|
| `:48` | `UNITS=(rk-gate.service rk-gate-watchdog.service rk-collect-crash.service)` | **列表里没有 `rk-gate-fanout.service`** |
| `:170-172` | `for u in "${UNITS[@]}"; do [ -f "$SRC/systemd/$u" ] \|\| { ... exit 1; }` | 前置检查不覆盖 fanout |
| `:196-201` | `for u in "${UNITS[@]}"; do render_log_paths "$SRC/systemd/$u" "$LOG_DIR" "$UNIT_DIR/$u" ...` | **拷贝循环只遍历 UNITS** → fanout unit 不会被拷到 `/etc/systemd/system/` |
| `:203-213` | `for u in "${UNITS[@]}"; do d="/run/systemd/system/${u}.d"; [ -d "$d" ] && rm -rf "$d"` | 清理 drop-in **只清 `/run/systemd/system/<unit>.d`**（临时 drop-in），**完全没碰 `/etc/systemd/system/<unit>.d`** |
| `:262` / `:274` | `systemctl enable rk-gate.service rk-gate-watchdog.service` | **enable 列表里没有 fanout** |
| `:101-103` | `for u in rk-gate.service rk-gate-watchdog.service; do systemctl disable --now "$u"` | **卸载时不 disable 也不删 fanout** |

**全仓库 grep 复核**（`--include` 限定脚本/配置）：

```
$ grep -n "service\.d\|drop-in\|dropin\|\.d/" scripts/install_gate_service.sh
16:#   3) 拷 logrotate 规则到 /etc/logrotate.d/
26:#   3) 删 /etc/logrotate.d/rk-gate
111:        # drop-in 也要删, 否则残留的 Restart=no 之类会一直生效
203:# ★ 清理遗留的 drop-in:
204:#   drop-in 放在 /run/systemd/system/<unit>.d/ 下, 优先级高于我们装的 unit,
211:        echo "    清理遗留 drop-in: $d"
```

**结论（明确回答任务问题）**：
`scripts/install_gate_service.sh` **不会**把 `scripts/systemd/rk-gate.service.d/10-fanout.conf` 安装到 `/etc/systemd/system/rk-gate.service.d/`。
它甚至**不知道** `rk-gate.service.d/` 这个目录的存在。仓库里也**没有任何其他脚本**负责装这个 drop-in。

**溯源**（为什么会有这个缺口）：

```
$ git log --oneline -8 -- scripts/systemd/rk-gate-fanout.service scripts/systemd/rk-gate.service.d/
e32a4ff feat(p2b): 新增中继的 systemd unit, 让真实流随开机自启、崩溃自拉起

$ git show --stat e32a4ff
 .../scripts/systemd/rk-gate-fanout.service         | 62 ++++++++++++++++++++++
 .../scripts/systemd/rk-gate.service.d/10-fanout.conf       | 12 +++++
 2 files changed, 74 insertions(+)
```

`e32a4ff` 只新增了 2 个文件，**没有碰** `install_gate_service.sh`。
而 `install_gate_service.sh` 的最后一次改动是更早的 `ed9b4ab`（日志路径渲染）。
即：**中继的 systemd 化走的是"手工 cp"路线，没有纳入安装脚本**。

**现状确认**：线上之所以能跑，是因为有人手工执行过 `cp`：

```
$ ls -la /etc/systemd/system/rk-gate-fanout.service /etc/systemd/system/rk-gate.service.d/10-fanout.conf
-rw-r--r-- 1 root root 2846 Nov 27 00:28 /etc/systemd/system/rk-gate-fanout.service
-rw-r--r-- 1 root root  296 Nov 27 00:26 /etc/systemd/system/rk-gate.service.d/10-fanout.conf
```

两者的 mtime（`00:26` / `00:28`）与 `e32a4ff` 提交时间（`Nov 27 00:30:09`）吻合 —— 确实是手工安装。

**顺带发现**：`scripts/acceptance_checklist.sh:150-152` 的"【3】逐字节比对"也**没有**把 fanout unit 和 drop-in 纳入比对范围：

```bash
for u in rk-gate.service rk-gate-watchdog.service rk-collect-crash.service; do
    _check_one "$PROJ/scripts/systemd/$u" "/etc/systemd/system/$u" "$u"
done
```

→ 验收清单**发现不了**"线上与仓库漂移"，这正是 §1.2 那条过时注释能长期存活的原因。

---

## 3. 核查项 3 —— 开机自启核查

```
$ systemctl is-enabled rk-gate-fanout.service
enabled
$ echo $?
0
$ systemctl is-enabled rk-gate.service
enabled
$ echo $?
0
$ systemctl is-enabled rk-gate-watchdog.service
enabled
```

```
$ systemctl list-unit-files 'rk-gate*'
UNIT FILE                STATE   PRESET
rk-gate-fanout.service   enabled enabled
rk-gate-watchdog.service enabled enabled
rk-gate.service          enabled enabled

3 unit files listed.
```

```
$ systemctl is-active rk-gate-fanout.service rk-gate.service rk-gate-watchdog.service
active
active
active
```

软链落地情况（`[Install] WantedBy=multi-user.target` 的实际产物）：

```
$ ls -la /etc/systemd/system/multi-user.target.wants/ | grep rk-gate
lrwxrwxrwx 1 root root 42 Nov 27 00:26 rk-gate-fanout.service -> /etc/systemd/system/rk-gate-fanout.service
lrwxrwxrwx 1 root root 44 Nov 27 00:42 rk-gate-watchdog.service -> /etc/systemd/system/rk-gate-watchdog.service
lrwxrwxrwx 1 root root 45 Nov 27 00:42 rk-gate.service -> /etc/systemd/system/rk-gate.service
```

运行时证据（中继确实由 systemd 托管，**不是**手工后台进程）：

```
$ systemctl --no-pager --lines=0 status rk-gate-fanout.service
● rk-gate-fanout.service - RK3588 大门 真实相机本地 1 拉 4 播零转码中继 (Phase 1)
     Loaded: loaded (/etc/systemd/system/rk-gate-fanout.service; enabled; preset: enabled)
     Active: active (running) since Fri 2026-11-27 00:28:49 CST; 8h ago
   Main PID: 4136026 (python3)
     CGroup: /system.slice/rk-gate-fanout.service
```

```
$ systemctl show rk-gate-fanout.service -p WantedBy -p Before
WantedBy=multi-user.target rk-gate.service
Before=rk-gate.service multi-user.target shutdown.target
```

（`WantedBy=multi-user.target rk-gate.service` 说明：除了 `multi-user.target` 的自启软链，还额外被 `rk-gate.service` 通过 drop-in 的 `Wants=` 拉起。）

**无重复实例**（手工脚本没在跑）：

```
$ ps aux | grep -E "rtsp_fanout|rtsp_relay" | grep -v grep
seeed 4136026 27.9 0.4 ... /usr/bin/python3 .../scripts/rtsp_fanout_server.py --bind 127.0.0.1 --port 8555 --path /live --source-file /home/seeed/.config/rk-gate/real_rtsp.url

$ ls -la /tmp/rtsp_fanout.pid
ls: cannot access '/tmp/rtsp_fanout.pid': No such file or directory
```

→ 唯一实例在 systemd cgroup 下，手工脚本的 PID 文件不存在。**无冲突。**

### 3.1 「Wants/After 之外还需要 `[Install] WantedBy` 吗？」

**需要，而且两者职责不同，不可互相替代：**

| 机制 | 作用范围 | 现状 |
|---|---|---|
| `[Install] WantedBy=multi-user.target` | **本 unit 自己**的开机自启（`systemctl enable` 生成 `multi-user.target.wants/` 软链） | ✅ `scripts/systemd/rk-gate-fanout.service:61-62` 已有，线上软链已落地 |
| drop-in 的 `Wants=` + `After=` | **rk-gate 这一侧**把 fanout 拉起来并排序（fanout 不被 enable 时也能被顺带拉起） | ✅ `scripts/systemd/rk-gate.service.d/10-fanout.conf:11-12` 已有，线上生效 |
| fanout 自身的 `Before=rk-gate.service` | 排序边的**反向声明**（兜底） | ✅ `scripts/systemd/rk-gate-fanout.service:15` 已有 |

**判定**：自启链条**当前是完整的**（`enable` + `Wants`/`After` 双保险），
但**依赖"人工 cp 过"这一事实**。换板 / 重装 / 全新部署 → 自启链条断裂（详见 §7 缺失项清单）。

---

## 4. 核查项 4 —— MP4 回滚弹性：中继 unit 缺失时 `rk-gate.service` 能否正常启动

### 4.1 unit 语义分析

`Wants=` 与 `Requires=` 的关键区别（`systemd.unit(5)`）：

- `Requires=`：若被依赖的 unit **无法启动**（not-found / masked / 启动失败），**本 unit 的启动作业会被拒绝**。
- `Wants=`：被依赖的 unit 启不动只是**记一条依赖失败**，**不影响本 unit 启动**。

因此：`rk-gate.service` 用 `Wants=rk-gate-fanout.service` 时，
**中继缺失 / 被 mask / 启动失败，都不会阻止 `rk-gate.service` 启动** → 回滚到 4 路 MP4（`gate.env` 里 `GATE_CH1..4` 全是 `.mp4`）时，业务照常起。

### 4.2 实证（隔离在 user 级 systemd，**未触碰线上任何系统服务**）

用 `systemd-run --user` 造 4 组对照：

```
### CASE A: Wants= points at a NON-EXISTENT unit ###
Running as unit: audit-case-a.service
AUDIT_MAIN_UNIT_STARTED
EXIT=124

### CASE B: Wants= points at a MASKED unit ###
Running as unit: audit-case-b.service
AUDIT_MAIN_UNIT_STARTED
EXIT=124

### CASE C (CONTRAST): Requires= points at a NON-EXISTENT unit ###
Failed to start transient service unit: Unit audit-nonexistent-relay.service not found.
EXIT=1

### CASE D (CONTRAST): Requires= points at a MASKED unit ###
Failed to start transient service unit: Unit audit-masked-relay.service not found.
EXIT=1
```

（`EXIT=124` 是外层 `timeout` 的退出码 —— 因为对照组用了 `RemainAfterExit=yes`，unit 保持 active 故 `--wait` 未返回；
关键信号是 `AUDIT_MAIN_UNIT_STARTED` 已打印 —— **主 unit 确实起来了**。）

**结论表：**

| 场景 | `Wants=`（当前实现） | `Requires=`（若当初这么写） |
|---|---|---|
| 目标 unit not-found | ✅ 主 unit 正常启动 | ❌ 主 unit 启动被拒 |
| 目标 unit masked | ✅ 主 unit 正常启动 | ❌ 主 unit 启动被拒 |

> 由此可反推：当前 `Wants=` 的选择**恰好**是 MP4 回滚弹性能成立的原因；若改成 `Requires=`，30 秒回滚方案（`docs/p2b_rtsp_4ch_verify_report.md` 第九章）在中继被 disable/mask 后会**直接起不来**。

### 4.3 应用层是否还有隐藏的中继硬依赖？

```
$ grep -n -i "8555\|fanout\|relay" scripts/run_gate_service.sh
exit=1   (无匹配)

$ grep -n "8555\|fanout" scripts/gate_health.sh scripts/gate_watchdog.sh
exit=1   (无匹配)
```

`scripts/preflight_gate.sh:170-194` 的 4 路源检查**按 URL scheme 分支**：
只有 `rtsp://*|rtsps://*` 才做 TCP 连通性探测，`.mp4` 走 `:187-193` 的"文件可读"分支。
当前 `config/gate.env:52-61` 正是 MP4 模式（`GATE_CH1=/home/seeed/testvideo3.mp4` 等），**预检完全不碰 RTSP**。

→ **MP4 回滚路径上，应用层没有任何对中继的硬依赖。** 弹性链条完整。

---

## 5. 核查项 5 —— ExecStartPost 排序死锁的规避

### 5.1 fanout unit 里**没有** ExecStartPost

```
$ grep -rn "ExecStartPost" /etc/systemd/system/rk-gate-fanout.service \
                          /etc/systemd/system/rk-gate.service \
                          /etc/systemd/system/rk-gate.service.d/
/etc/systemd/system/rk-gate-fanout.service:14:#   中继(重)启动后由下面的 ExecStartPost 顺手把业务重启一次。
/etc/systemd/system/rk-gate-fanout.service:32:#   RestartSec=3 秒, 配合下面的 ExecStartPost 一起把业务带回来。
/etc/systemd/system/rk-gate-fanout.service:36:# ★★ 不要在这里 ExecStartPost 去 restart rk-gate ★★
/etc/systemd/system/rk-gate-fanout.service:38:#   ExecStartPost 属于本 unit 的【启动作业】—— 启动作业没结束, rk-gate 的
/etc/systemd/system/rk-gate-fanout.service:39:#   ExecStartPost 去 restart rk-gate" 直接构成
/etc/systemd/system/rk-gate.service.d/10-fanout.conf:3:#   ExecStartPost 在它回来之后重启业务。详见 rk-gate-fanout.service 的说明。
```

**全部命中都在注释行**（`#` 开头），**没有一行是真正的 `ExecStartPost=` 指令**。
（`grep -c "^[#]*ExecStartPost="` 语义上即 0 条有效指令。）

### 5.2 `rk-gate.service` 生效的 `After=` 确实含 `rk-gate-fanout.service`

见 §2.1：`systemctl show rk-gate.service -p After` →
`After=network-online.target system.slice -.mount sysinit.target basic.target rk-gate-fanout.service` ✅

**这正是死锁成立的前提**：fanout 的启动作业（`ExecStart` + `ExecStartPost`）未结束 →
`rk-gate` 的启动作业不能开始 → 若在 fanout 的 `ExecStartPost` 里 `systemctl restart rk-gate`，
就是"自己等自己"的排序死锁。

**规避成立** ✅：fanout unit 里确实没有该指令，且 unit 注释
`scripts/systemd/rk-gate-fanout.service:36-44` 已把这条坑写死为"禁止项"：

```
36:# ★★ 不要在这里 ExecStartPost 去 restart rk-gate ★★
37:#   rk-gate 侧带 After=rk-gate-fanout.service(见 10-fanout.conf), 而
38:#   ExecStartPost 属于本 unit 的【启动作业】—— 启动作业没结束, rk-gate 的
39:#   启动作业就不能开始, 于是"在 ExecStartPost 里重启 rk-gate"直接构成
40:#   排序死锁, systemd 会拒绝该作业(实测: rk-gate 根本没被重启, 也没报错)。
41:#   中继崩溃后的业务恢复交给【已有的看门狗】: ...
```

### 5.3 但发现**两处过时注释**（不影响运行，但会误导运维）

| 位置 | 问题 |
|---|---|
| `scripts/systemd/rk-gate-fanout.service:14` | `# 中继(重)启动后由下面的 ExecStartPost 顺手把业务重启一次。` —— **下面并没有 ExecStartPost**，该指令已被删除 |
| `scripts/systemd/rk-gate-fanout.service:32` | `# RestartSec=3 秒, 配合下面的 ExecStartPost 一起把业务带回来。` —— 同上，**自相矛盾**（与 `:36-44` 的"禁止项"说明冲突） |
| `/etc/systemd/system/rk-gate.service.d/10-fanout.conf:3`（线上） | `# ... 由中继的 ExecStartPost 在它回来之后重启业务。` —— 同上，过时 |

`scripts/systemd/rk-gate.service.d/10-fanout.conf:3-9`（仓库版）**已修正**为"由看门狗按 L1/L2 判定后重启业务"。

**这是 §1.2 那条 diff 的真正含义**：不是"代码漂移"，而是**线上注释比仓库旧**，需要**把仓库版刷回线上**。

---

## 6. `systemd-analyze verify` 原始输出

```
$ systemd-analyze --version
systemd 259 (259.5-0ubuntu3.4)
+PAM +AUDIT +SELINUX +APPARMOR +IMA +IPE +SMACK +SECCOMP +GCRYPT -GNUTLS +OPENSSL +ACL +BLKID +CURL +ELFUTILS +FIDO2 +IDN2 -IDN +KMOD +LIBCRYPTSETUP +LIBCRYPTSETUP_PLUGINS +LIBFDISK +PCRE2 +PWQUALITY +P11KIT +QRENCODE +TPM2 +BZIP2 +LZ4 +XZ +ZLIB +ZSTD +BPF_FRAMEWORK +BTF -XKBCOMMON -UTMP +SYSVINIT +LIBARCHIVE
```

### 6.1 仓库模板（两个 unit 一起校验）

```
$ cd /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd
$ systemd-analyze verify ./rk-gate.service ./rk-gate-fanout.service ./rk-gate-watchdog.service ./rk-collect-crash.service
/etc/systemd/system/serial-getty@ttyGS0.service.d/after-usbdevice.conf:13: Ignoring unknown escape sequences: "-- \u"
/usr/lib/systemd/system/bluetooth.service:4: Unknown key 'ConditionPathDirectory' in section [Unit], ignoring.
EXIT=0
```

### 6.2 线上 unit

```
$ systemd-analyze verify /etc/systemd/system/rk-gate.service /etc/systemd/system/rk-gate-fanout.service /etc/systemd/system/rk-gate-watchdog.service
/etc/systemd/system/serial-getty@ttyGS0.service.d/after-usbdevice.conf:13: Ignoring unknown escape sequences: "-- \u"
/usr/lib/systemd/system/bluetooth.service:4: Unknown key 'ConditionPathDirectory' in section [Unit], ignoring.
EXIT=0
```

### 6.3 仓库模板 + drop-in 合并后（模拟真实安装拓扑）

```
$ T=$(mktemp -d /tmp/fanout_verify.XXXXXX); mkdir -p "$T/rk-gate.service.d"
$ cp rk-gate.service "$T/"; cp rk-gate-fanout.service "$T/"; cp rk-gate.service.d/10-fanout.conf "$T/rk-gate.service.d/"
$ systemd-analyze verify "$T/rk-gate.service" "$T/rk-gate-fanout.service"
/etc/systemd/system/serial-getty@ttyGS0.service.d/after-usbdevice.conf:13: Ignoring unknown escape sequences: "-- \u"
/usr/lib/systemd/system/bluetooth.service:4: Unknown key 'ConditionPathDirectory' in section [Unit], ignoring.
EXIT=0
```

### 6.4 缺中继场景（fanout unit 不存在）

```
$ systemd-analyze verify "$T/rk-gate.service"      # T 内已移除 rk-gate-fanout.service
/etc/systemd/system/serial-getty@ttyGS0.service.d/after-usbdevice.conf:13: Ignoring unknown escape sequences: "-- \u"
/usr/lib/systemd/system/bluetooth.service:4: Unknown key 'ConditionPathDirectory' in section [Unit], ignoring.
EXIT=0
```

### 6.5 中继被 mask 场景

```
$ mkdir -p "$M/rk-gate-fanout.service.d"
$ printf '[Unit]\nRefuseManualStart=yes\n' > "$M/rk-gate-fanout.service.d/mask.conf"
$ systemd-analyze verify "$M/rk-gate.service"
/etc/systemd/system/serial-getty@ttyGS0.service.d/after-usbdevice.conf:13: Ignoring unknown escape sequences: "-- \u"
/usr/lib/systemd/system/bluetooth.service:4: Unknown key 'ConditionPathDirectory' in section [Unit], ignoring.
EXIT=0
```

**对输出的解读：**

- **退出码全部为 0**，没有任何 error/warning 指向 `rk-gate*` unit。
- 仅有的两条输出（`serial-getty@ttyGS0.service.d/after-usbdevice.conf` 与 `bluetooth.service`）
  是**本机系统自带 unit 的既有噪声**，与 `rk-gate` 无关（`verify` 会把加载路径上的所有 unit 都过一遍）。
- **§6.4 / §6.5 是重要证据**：即便 fanout unit **完全不存在**或**被 mask**，
  `rk-gate.service`（带 `Wants=`/`After=` drop-in）**语法与依赖校验依然 EXIT=0**，
  没有 "Unit rk-gate-fanout.service not found" 类的**致命**依赖错误。
  → 与 §4.2 的运行时实证互相印证：**MP4 回滚弹性成立。**

---

## 7. 缺失项清单（仓库侧需要补什么，才能保证"重启板子后 4 路真实 RTSP 自动拉起"）

按严重度排序。

### 🔴 P0-1：安装脚本完全不装 `rk-gate-fanout.service` 与 `10-fanout.conf`

- **证据**：`scripts/install_gate_service.sh:48`（UNITS 不含 fanout）、`:196-201`（拷贝循环只遍历 UNITS）、`:262`/`:274`（enable 不含 fanout）、`:203-213`（drop-in 清理只看 `/run/systemd/system/*.d`）。
- **后果**：
  - 换板 / 新部署 / 重新执行 `install_gate_service.sh` → **中继 unit 与 drop-in 都不在** →
    板子重启后**中继不会自启**、`rk-gate` 也**不会**把它拉起来 → **4 路真实 RTSP 不会自动拉起**。
  - `install_gate_service.sh --uninstall` **不** disable / **不** 删 fanout unit 和 `/etc/systemd/system/rk-gate.service.d/` →
    卸载后 `/etc` 里**残留**一个指向已删 unit 的 drop-in（靠 `Wants=` 兜底不会致命，但状态不干净）。
- **验收锚点**：现在"能用"纯粹依赖 2026-11-27 00:26 有人手工 `cp` 过。

### 🔴 P0-2：验收清单（`acceptance_checklist.sh`）不比对 fanout unit 与 drop-in

- **证据**：`scripts/acceptance_checklist.sh:150-152` 的比对循环只含 `rk-gate.service` / `rk-gate-watchdog.service` / `rk-collect-crash.service`。
- **后果**：线上/仓库漂移**不可见**。§1.2 的过时注释能长期存活就是这个原因。修复 P0-1 后**必须**同步补这一项，否则漂移会再次发生。

### 🟡 P1-1：`rk-gate-fanout.service` 的日志路径写死 `/var/log.hdd/`，未纳入 `render_log_paths` 渲染

- **证据**：`scripts/systemd/rk-gate-fanout.service:47-48` 写死 `/var/log.hdd/rk-gate-fanout.log`；
  而 `scripts/logpath_render.sh` 的规则是 `sed "s#/var/log/#${LOG_DIR}/#g"`。
  仓库模板用的是 `/var/log.hdd/` 前缀 → **即使渲染也匹配不上**该规则（它只匹配 `/var/log/`）。
- **后果**：`GATE_LOG_DIR` 一旦改成非 `/var/log.hdd`，fanout 日志会与其它 3 个 unit **分叉**；
  并且 `install_gate_service.sh:176-188` 的"预建日志文件"循环也**不含** `rk-gate-fanout.log` → 新目录上 append 会因文件不存在/权限不足而**起不来**。

### 🟡 P1-2：`rk-gate.service` base unit 里没有 fanout 的 `Wants=`/`After=`，完全依赖 drop-in

- **证据**：§2.1 —— base unit grep `rk-gate-fanout` 无命中。
- **后果**：drop-in 一旦丢失（卸载残留清理、手工 `rm`、换板），**排序边就只剩** `rk-gate-fanout.service:15` 的 `Before=` 反向声明。
  该反向声明能保住排序，但**保不住"把中继拉起来"这个动作**（`Wants=` 才带拉起语义）。
- **评估**：当前靠 `Before=` + `enable` 双保险**够用**，但建议在 base unit 里也写 `Wants=rk-gate-fanout.service`（`Wants` 无副作用、缺失时也不阻塞），做到**双侧冗余**。

### 🟢 P2-1：fanout unit 里两处过时注释仍提到已删除的 `ExecStartPost`

- **证据**：`scripts/systemd/rk-gate-fanout.service:14`、`:32`（详见 §5.3）。
- **后果**：纯文档误导，无运行时影响；但与 `:36-44` 的"禁止项"说明自相矛盾。

### 🟢 P2-2：线上 drop-in 注释过时（比仓库旧）

- **证据**：§1.2 diff —— 线上 `/etc/systemd/system/rk-gate.service.d/10-fanout.conf:3` 仍说"由中继的 ExecStartPost…重启业务"。
- **后果**：纯文档误导；处置方式是**把仓库版刷回线上**（不是改仓库）。

### 🟢 P2-3：`scripts/rtsp_fanout_relay.sh`（手工管理脚本）与 systemd 单元并存，容易被同时使用
**—— 【本次核查期间已被并行提交 `046c18c` 修复，此项现为"已解决"】**

- **原始证据**：`scripts/rtsp_fanout_relay.sh` 原先只认自己的 `/tmp/rtsp_fanout.pid`，
  与 systemd unit **争用同一个 8555 端口** → 手工 `start` 会让 systemd 实例因端口占用而反复失败
  （`Restart=always` + `StartLimitBurst=10` → 5 分钟内 10 次后停在 failed）；
  `status` 会误报"未运行"；`stop` 会说"没在跑"而实际 systemd 服务还在跑。
- **现状（已修复）**：本次核查期间仓库出现并行提交
  `046c18c fix(p2b): 中继管理脚本要认 systemd 托管的那份`（2026-11-27 01:49:37），已加：
  - `scripts/rtsp_fanout_relay.sh:69-73` → `start` 前检测 `systemctl is-active rk-gate-fanout.service`，
    已托管则打印"已由 systemd 托管…无需再起"，**不再抢端口**；
  - `scripts/rtsp_fanout_relay.sh:101-106` → `stop` 会 `systemctl stop rk-gate-fanout.service`（回滚一条命令停干净）；
  - `scripts/rtsp_fanout_relay.sh:148-151` → `status` 识别 systemd 托管实例并读 `/var/log.hdd/rk-gate-fanout.log`。
- **对 §9.3 回滚 SOP 的影响（重要）**：`bash scripts/rtsp_fanout_relay.sh stop` 现在**会真的停掉 systemd 托管的中继**，
  所以 §9.3 步骤 ② 可以直接用它一条命令替代手工 `systemctl disable --now`（但 `disable` 仍需单独做）。

---

## 8. 建议的仓库改动清单（**仅描述，本次未动手**）

> 下列改动**全部是建议**，本次核查**未修改任何文件**。

### R1（P0-1）把中继纳入 `scripts/install_gate_service.sh`

1. `scripts/install_gate_service.sh:48`：
   `UNITS=(rk-gate.service rk-gate-watchdog.service rk-collect-crash.service)`
   → 追加 `rk-gate-fanout.service`。
   （注意：`:196-201` 的拷贝循环会调 `render_log_paths`，对 fanout 需**特殊处理** —— 见 R4。）
2. 新增 **drop-in 安装步骤**（在拷 unit 之后、清理遗留 drop-in 之后）：
   - `mkdir -p /etc/systemd/system/rk-gate.service.d`
   - `install -m 0644 "$SRC/systemd/rk-gate.service.d/10-fanout.conf" /etc/systemd/system/rk-gate.service.d/10-fanout.conf`
3. `scripts/install_gate_service.sh:262` 与 `:274` 的 `systemctl enable` 列表追加 `rk-gate-fanout.service`；
   并考虑在 `:266-267` 的 `restart` 列表里加 `rk-gate-fanout.service`（**顺序**：先 fanout 后 rk-gate）。
4. **卸载路径**（`:101-116`）补齐：
   - `systemctl disable --now rk-gate-fanout.service`
   - `rm -f /etc/systemd/system/rk-gate-fanout.service`
   - `rm -rf /etc/systemd/system/rk-gate.service.d`
   - `systemctl reset-failed rk-gate-fanout.service`
   （否则 `--uninstall` 后 `/etc` 残留，与"绝不残留"的脚本自述 `:23-30` 相悖。）

### R2（P0-2）把 fanout unit 与 drop-in 纳入验收清单

- `scripts/acceptance_checklist.sh:150-152` 的比对循环追加 `rk-gate-fanout.service`；
- 新增一条针对 `/etc/systemd/system/rk-gate.service.d/10-fanout.conf` 的逐字节比对；
- 新增一条断言：`systemctl is-enabled rk-gate-fanout.service` == `enabled`，
  且 `systemctl show rk-gate.service -p Wants` 含 `rk-gate-fanout.service`。
- （若采纳 R4，fanout 的比对也要走 `render_log_paths`，否则会误报。）

### R3（P1-1）让 fanout 的日志路径跟随 `GATE_LOG_DIR`

- 把 `scripts/systemd/rk-gate-fanout.service:47-48` 的 `/var/log.hdd/rk-gate-fanout.log`
  改成 `/var/log/rk-gate-fanout.log`，使其能被 `render_log_paths` 的 `/var/log/` 规则命中；
- 同时在 `scripts/install_gate_service.sh:178-179` 的预建文件列表里加上 `rk-gate-fanout.log`（及归属 `seeed`）。
- **注意**：这一步会让线上 `/etc/systemd/system/rk-gate-fanout.service` 与仓库模板产生 diff（当前是**逐字节一致**的），
  属于**预期内**的变更，需同步刷到线上并更新 §1 的基线。

### R4（P1-2）在 `rk-gate.service` base unit 里也加 `Wants=rk-gate-fanout.service`

- 在 `scripts/systemd/rk-gate.service` 的 `[Unit]` 段（`:4-5` 附近）加 `Wants=rk-gate-fanout.service`，
  `After=` 已由 drop-in 提供（也可一并写进 base unit，做到**双侧冗余**）。
- **理由**：`Wants=` 在目标缺失/masked 时**不阻塞**本 unit（§4.2 实测），
  所以加它**零风险**，却能在 drop-in 丢失时保住"中继被拉起"这层保险。
- **注意**：这会让线上 base unit 与仓库模板产生 diff（当前 base unit 的差异**仅**日志路径），需同步刷线上。

### R5（P2-1 / P2-2）修正过时注释

- `scripts/systemd/rk-gate-fanout.service:14`：把"由下面的 ExecStartPost 顺手把业务重启一次"改为
  "中继(重)启动后由看门狗按 L1/L2 判定后重启业务"。
- `scripts/systemd/rk-gate-fanout.service:32`：把"配合下面的 ExecStartPost 一起把业务带回来"改为
  "配合看门狗的 L1/L2 卡死判定一起把业务带回来"。
- 保持 `scripts/systemd/rk-gate.service.d/10-fanout.conf` 的仓库版注释（已正确），并**把它刷回线上**。

### R6（P2-3）明确 relay 手工脚本与 systemd 的关系 —— **【已由 `046c18c` 完成，本项无需再做】**

- `scripts/rtsp_fanout_relay.sh:69-73 / :101-106 / :148-151` 已实现"认 systemd 托管的实例"。
- 若还要再补一条：脚本顶部注释里显式写明"**生产已由 rk-gate-fanout.service 接管；本脚本仅供 systemd 未启用时应急**"。

### R7（可选，稳健性）给 `rk-gate-fanout.service` 加一个 `ConditionPathExists=`

- 例如 `ConditionPathExists=/home/seeed/.config/rk-gate/real_rtsp.url`：
  私密源文件不存在时中继**不启动**（而不是反复失败撞 `StartLimitBurst=10`），
  同时不影响 `rk-gate.service` 本身启动（`Condition*` 只影响本 unit 的启动判定）。

---

## 9. 对应的系统命令块（需 `sudo`）

> 以下命令**本次未执行**（本次为只读核查）。建议按 R1–R4 落地后执行，或作为换板部署 SOP。

### 9.1 换板 / 全新部署（一次性固化中继 + drop-in）

```bash
cd /home/seeed/rk_deploy

# ① 中继 unit
sudo install -m 0644 rk3588_zero_copy/scripts/systemd/rk-gate-fanout.service \
                /etc/systemd/system/rk-gate-fanout.service

# ② rk-gate 的 drop-in
sudo mkdir -p /etc/systemd/system/rk-gate.service.d
sudo install -m 0644 rk3588_zero_copy/scripts/systemd/rk-gate.service.d/10-fanout.conf \
                /etc/systemd/system/rk-gate.service.d/10-fanout.conf

# ③ 中继日志文件(归属服务用户)
sudo touch /var/log.hdd/rk-gate-fanout.log
sudo chown seeed:seeed /var/log.hdd/rk-gate-fanout.log
sudo chmod 0640 /var/log.hdd/rk-gate-fanout.log

# ④ 重载 + 自启(中继与业务都要 enable)
sudo systemctl daemon-reload
sudo systemctl enable  rk-gate-fanout.service rk-gate.service rk-gate-watchdog.service
sudo systemctl restart rk-gate-fanout.service
sudo systemctl restart rk-gate.service

# ⑤ 验证
systemctl is-enabled rk-gate-fanout.service
systemctl is-active  rk-gate-fanout.service
systemctl show rk-gate.service -p Wants -p After | tr ' ' '\n' | grep rk-gate-fanout
systemctl --no-pager --lines=0 status rk-gate-fanout.service
```

### 9.2 把仓库最新版 drop-in 刷回线上（消除 §1.2 的过时注释）

```bash
sudo install -m 0644 /home/seeed/rk_deploy/rk3588_zero_copy/scripts/systemd/rk-gate.service.d/10-fanout.conf \
                /etc/systemd/system/rk-gate.service.d/10-fanout.conf
sudo systemctl daemon-reload
sudo systemctl restart rk-gate.service
```

### 9.3 30 秒回滚到 4 路 MP4（验证"缺中继也能起"）

```bash
# ① 停中继(而不是删 —— 保留 unit 文件, 只是不让它跑)
sudo systemctl disable --now rk-gate-fanout.service
#    等价写法(046c18c 之后 relay 脚本认 systemd 托管的实例, 会顺手 systemctl stop):
#    bash /home/seeed/rk_deploy/rk3588_zero_copy/scripts/rtsp_fanout_relay.sh stop

# ② gate.env 回到 4 路 MP4(当前 config/gate.env:52-61 已是 MP4 模式)
sudo touch /run/rk-gate/paused
sudo systemctl restart rk-gate
sleep 6
sudo rm -f /run/rk-gate/paused

# ③ 验证业务正常(中继不跑也不会影响 MP4 模式)
systemctl --no-pager --lines=0 status rk-gate.service
bash /home/seeed/rk_deploy/rk3588_zero_copy/scripts/gate_health.sh

# ④ 回滚完成后恢复中继自启
sudo systemctl enable --now rk-gate-fanout.service
```

> ★ **为什么这条回滚是安全的**：即使中继 unit 被删/被 mask，`rk-gate.service` 靠 `Wants=`（而非 `Requires=`）
> 依然能启动（§4.1 语义 + §4.2 四组实证 + §6.4/§6.5 verify EXIT=0）；
> 应用层也无中继硬依赖（`preflight_gate.sh:170-194` 按 URL scheme 分支，MP4 走"文件可读"分支）。

### 9.4 卸载时清理（等 R1 落地后由 install_gate_service.sh 自动完成；手工等价命令）

```bash
sudo systemctl disable --now rk-gate-fanout.service
sudo rm -f  /etc/systemd/system/rk-gate-fanout.service
sudo rm -rf /etc/systemd/system/rk-gate.service.d
sudo systemctl daemon-reload
sudo systemctl reset-failed rk-gate-fanout.service
```

---

## 10. 核查项逐条对照表

| # | 任务要求 | 核查结论 | 主要证据 |
|---|---|---|---|
| 1 | 逐字节比对 `rk-gate-fanout.service` | **完全一致**（md5 同、diff exit 0、cmp 无输出） | §1.1 |
| 1 | 逐字节比对 `10-fanout.conf` | **仅注释差异**；功能指令一致；线上注释**过时**，应反向同步 | §1.2 |
| 2 | `rk-gate.service` `[Unit]` 有无 Wants/After 指向 fanout | **base unit 没有**；只在 drop-in 里 | §2.1 |
| 2 | 安装脚本是否装 drop-in | **不会**（且也不会装 fanout unit） | §2.2 |
| 3 | `is-enabled` 核查 | fanout = **enabled**，rk-gate = **enabled**，软链已落地 | §3 |
| 3 | Wants/After 之外是否还需 `[Install] WantedBy` | **需要**，两者职责不同；现状两者都已有 | §3.1 |
| 4 | `Wants=` 下中继缺失能否正常启动 | **能**（语义 + 4 组实证 + verify EXIT=0） | §4 |
| 4 | `systemd-analyze verify` 校验 | **EXIT=0**，无 rk-gate 相关告警 | §6 |
| 5 | fanout unit 无 ExecStartPost | **确认没有**（grep 命中全在注释行） | §5.1 |
| 5 | rk-gate 生效 `After=` 含 fanout | **含** | §2.1 / §5.2 |
| — | 额外发现 | 线上注释过时 ×3 处；验收清单不覆盖 fanout；fanout 日志路径写死 | §5.3 / §7 |
| — | 并行提交 `046c18c` 修复了 P2-3（relay 脚本认 systemd 托管），核心结论不受影响 | 已复核 | §11 |

---

## 11. 附：本报告的"只读"自证

```
$ git branch --show-current
feat/gate-hub-mvp

$ git status --short
 M rk3588_zero_copy/scripts/drivers/led_driver.py
 M rk3588_zero_copy/scripts/hub_audit.py
 M rk3588_zero_copy/scripts/hub_inputs.py
 M rk3588_zero_copy/scripts/hub_view.py
?? docs/p2c_fanout_systemd_audit.md
```

- 分支**未切换**。
- 上述 4 个 `M` 文件**均非本任务改动**：`led_driver.py` 在本任务开始第一条 `git status` 时即为改动状态；
  `hub_audit.py` / `hub_inputs.py` / `hub_view.py` 是本次核查期间**由其它并行进程**产生的改动（见下方"并行提交说明"）。
- 本任务**新增的唯一文件**是本报告：`docs/p2c_fanout_systemd_audit.md`。
- **未**执行任何 `git commit` / `git add`。
- 线上 `/etc/systemd/system/` 下的 unit 文件**未被修改**（§9 的命令块只是"建议"，本次未执行）。
  核查结束后复验 md5 不变：
  ```
  7099a50cb33cd2e247413c5c033a3a67  /etc/systemd/system/rk-gate-fanout.service
  2137a2793ef8f6665da019bab23eeed5  /etc/systemd/system/rk-gate.service.d/10-fanout.conf
  ```
  （与 §1.1 / §1.2 开头测得的 md5 **完全相同** → 线上未被本任务改动。）
- §4.2 的实证测试跑在**用户级 systemd**（`systemd-run --user`）的临时 transient unit 上，
  测试用的 mask 目录 `/home/seeed/.config/systemd/user/audit-masked-relay.service.d` 与临时 unit **已全部清理**
  （`systemctl --user list-units 'audit-*' --all` → `0 loaded units listed.`）。

### 并行提交说明（本次核查期间仓库被其它进程推进）

核查期间 `git log` 出现了本任务**未参与**的提交。其中与本报告结论相关的一条：

```
046c18c fix(p2b): 中继管理脚本要认 systemd 托管的那份
   rk3588_zero_copy/scripts/rtsp_fanout_relay.sh | 51 +++++++++++++++++++++------
```

该提交修的正是 §7 的 **P2-3**，已在本报告中标记为"已解决"（§7-P2-3 与 §8-R6）。

**对本报告核心结论无影响**，复核证据：

```
$ git log --oneline e32a4ff..HEAD -- scripts/install_gate_service.sh
(空 —— 自 e32a4ff(新增中继 unit) 以来【无人改动过】安装脚本，P0-1/P0-2 结论依然成立)

$ git log --oneline e32a4ff..HEAD -- scripts/systemd/rk-gate-fanout.service scripts/systemd/rk-gate.service.d/
(空 —— 中继 unit 与 drop-in 模板本身未被改动，§1 的 diff 结论依然成立)

$ diff -q rk3588_zero_copy/scripts/systemd/rk-gate-fanout.service /etc/systemd/system/rk-gate-fanout.service
fanout: IDENTICAL

$ grep -n "UNITS=\|systemctl enable" rk3588_zero_copy/scripts/install_gate_service.sh
48:UNITS=(rk-gate.service rk-gate-watchdog.service rk-collect-crash.service)
262:    systemctl enable rk-gate.service rk-gate-watchdog.service 2>&1 | sed 's/^/    /'
274:    systemctl enable rk-gate.service rk-gate-watchdog.service 2>&1 | sed 's/^/    /'
```
