# Phase 2 界面与逻辑排雷 + P-9 日志防截断 —— 阶段汇报

- **分支**：`feat/gate-hub-mvp`（**未合入 main，未打标，未 push**）
- **基线**：`main` @ `8784e42`
- **本次提交**：`f077eb5` / `e912340` / `3788480` / `ee826c0` / `c468507`
- **红线**：零 C++ 改动、纯 Python 标准库、零新增第三方依赖、4 路真实 RTSP 全程未受干扰

---

## 一、4 个 `/hub` 问题的实测对照

| # | 问题 | 根因（file:line） | 修复 | 实测对照 |
|:--|:--|:--|:--|:--|
| 1 | 最近通行事件永远 `{"error":"not found"}` | ① 中枢无 `/api/records` 路由（`scripts/gate_hub.py:339` 旧 `do_GET`）② 页面 fetch 写死绝对路径 `/api/...`（`scripts/hub_view.py` 旧版），经 `web_console.py:1328` 反代后打到**控制台**而非中枢 | 中枢加 `/api/records`（`/api/events` 留作兼容）；页面按 `location.pathname` **现算** API 基址；反代补转发查询串 | 修复前：直连 `/hub/api/records` → `404 {"error":"not found"}`<br>修复后：直连与反代**均 200** `{"records":[...]}`，含时间/通道/地点/方向/车牌/计数/抬杆/说明 |
| 2 | 车牌 `苏N。` 上屏 + 计数虚增 | `led_driver.py` 老 `complete_plate()` 见非空即补前缀；`hub_inputs.py` 老 `PLATE_RE` 见非空即当过线 | `clean_plate/is_valid_plate/split_province` 严格规则（主体 5~7 位 `[A-Z0-9]`，省份简称占 2 字符）；事件层加计数闸 + 同 track_id 去重 | 现场真实 168 条噪声 → `suppressed_low_score=168`、`accepted=2`、**计数=2**（噪声零进入）；屏上不再出现 `苏N。` |
| 3 | 页面全是 `{'x1': …}` 原始字典 + 4 路配置不可编辑 | `hub_view.py` 渲染时直接 `str(dict)`；配置只读 | 全部改中文表格；AI检测/RTSP/绊线升级为真控件；热生效 vs 需重启分层 | headless chromium 真实渲染：**0 处**原始字典文本；4 路控件齐全；草稿保存回显 `已保存草稿配置，如需生效请应用重启 rk-gate` |
| 4 | 控制台盲连 `127.0.0.1:8554` 刷屏 | `web_console.py:224` 默认地址是 MP4 回放时代的 `8554`（现已无人监听），后台线程死循环重连 | 拉流前先 TCP 探测，连不上进 `unreachable` 静默等待；同错 60 s 内不重复打印；新增 `--no-video` | 启动只打**一行**说明，终端不再刷屏；`8554` 实测 `Connection refused` |

### 附带修掉的 3 个真问题

| 问题 | 位置 | 说明 |
|:--|:--|:--|
| 反代丢查询串 | `web_console.py` `_proxy_hub` | `/hub/api/snapshot.jpg?ch=ch1` 的 `?ch=ch1` 在反代层被丢 → 中枢收到「未知通道」 |
| 页面 API 基址算错 | `hub_view.py` | 经反代打开 `/hub/index.html` 时基址会误判成 `/api` → 又一次 not found |
| Tripwire 方向未换算 | `hub_inputs.py` | 日志里是中文「进/出」，联锁比对的是 `in/out` → 抬杆**永不触发** |

---

## 二、P-9 根因证据与根治方案

### 2.1 先前的说法**不成立**（实测推翻）

先前报告写「`/var/log.hdd` 是 `/var/log` 的子目录，被 `find /var/log | truncate` 打到」。实测：

```
$ findmnt -T /var/log.hdd    → overlayroot[/var/log]  overlay
$ findmnt -T /var/log        → /dev/zram1  ext4
$ readlink -f /var/log.hdd   → /var/log.hdd
```

两棵树**互相独立**，`find /var/log` 够不着 `/var/log.hdd`。

### 2.2 真正的根因：**armbian-ramlog 的双向镜像 + logrotate 每次都触发它**

| 证据（file:line） | 内容 |
|:--|:--|
| `/usr/lib/armbian/armbian-ramlog:12` | `HDD_LOG=/var/log.hdd` |
| `/usr/lib/armbian/armbian-ramlog:50-55` | `syncToDisk`: `rsync -aXWv $RAM_LOG/ $HDD_LOG/`（RAM→HDD，`-W` 强制按校验和比对，**覆盖**同名文件） |
| `/usr/lib/armbian/armbian-ramlog:151-158` | `postrotate`: `cat $file > /var/log/$file` + `touch -r`（HDD→RAM，**连 mtime 一起搬回去**） |
| `/etc/systemd/system/logrotate.service:8` | `ExecStartPre=/usr/lib/armbian/armbian-ramlog write` ← **每次 logrotate 都触发 RAM→HDD rsync** |
| `/etc/systemd/system/logrotate.service:10` | `ExecStartPost=/usr/lib/armbian/armbian-ramlog postrotate` |
| `/usr/lib/armbian/armbian-truncate-logs:30` | `logrotate --force /etc/logrotate.conf`（每 15 分钟的 cron 也会触发） |
| `/usr/lib/armbian/armbian-truncate-logs:32` | `find /var/log -name '*.log' \| truncate --size 0`（只打 `/var/log` 树） |
| `scripts/gate_watchdog.sh` L1 | `mtime(OUT/ERR_LOG)` 停更 > 60 s → 判「整机卡死」→ `systemctl restart` |

**完整因果链**：业务日志在两棵树里同名 → 每次 logrotate 先用 `/var/log` 里那份**陈旧副本**覆盖 `/var/log.hdd` 上的**活日志** → rsync 落盘是「临时文件 + rename」，活日志的**旧 inode 被 unlink** → 业务进程（`StandardError=append:`）的 fd 变成 `… (deleted)` 的孤儿 inode → 路径上的文件不再被写，且 `rsync -a` 把陈旧 mtime 一起带回来 → **L1 判「整机心跳停了」→ 假重启**。

### 2.3 实测证据

| 证据 | 内容 |
|:--|:--|
| md5 一致 | `/var/log/rk-gate-error.log` 与 `/var/log.hdd/rk-gate-error.log.1` 的 md5 **完全相同**（`53e2f112b5e12b1b8e97533cff73abf7`）—— 就是那次 rsync 盖出来的 |
| mtime 冻结 | `/var/log/rk-gate-error.log` 的 mtime 停在 `Nov 23 19:01` —— postrotate 的 `cat + touch -r` 把陈旧 mtime 搬了回来 |
| ramlog 自己的日志 | `/var/log.hdd/armbian-ramlog.log`：`Fri Nov 27 12:27:14 AM CST 2026: Syncing logs to storage`，文件清单含 `rk-gate-error.log` / `rk-gate.log` / `rk-gate-watchdog.log` / `rk-gate-alerts.log` / `rk-gate-crash.log` / `rk-gate-preflight.log`，`sent 12,805,221 bytes` |

### 2.4 根治方案（最小侵入 + 升级不被覆盖）

> 业务日志**既不在 `/var/log` 树、也不在 `/var/log.hdd` 树** → 迁到 `/var/lib/rk-gate/logs`（105G overlayroot）。

- **不去改 `/etc/default/armbian-ramlog`**（Armbian 升级会覆盖）
- **`GATE_LOG_DIR` 覆盖值放仓库外的 `gate.env.local`**（`config/gate.env` 是 Git 跟踪的**禁改文件**；与 RTSP 凭据同一机制）
- 三个读日志目录的地方统一成「仓库内 `gate.env` + 仓库外 `gate.env.local`，后者覆盖前者」：`gate_watchdog.sh` / `install_gate_service.sh` / `web_console.py`
- 中继 unit 的日志路径从写死的 `/var/log.hdd/` 改成 `/var/log/`，让 `logpath_render.sh` 能按 `GATE_LOG_DIR` 渲染它

### 2.5 看门狗 L1 健壮性

| 场景 | 结论 | 证据 |
|:--|:--|:--|
| `copytruncate` 轮转 | **不会**误判 —— inode 不变、`truncate` 刷新 mtime → age 始终很小 | `tests/test_watchdog_l1.py` 用系统里**真的 logrotate** 跑一遍 |
| 改名式轮转（inode 变了） | L1 认出「刚换过」→ 重新计时，不判停滞 | 同上 |
| 日志被 unlink（进程攥着旧 inode） | 判【**日志管道断了**】而不是「整机卡死」 | 同上（复现 rsync 覆盖动作） |

L1 判定抽成纯函数 `scripts/gate_watchdog_l1.sh`，主循环与单测用**同一份**逻辑。

### 2.6 人工落地命令块

```bash
# ① 先看要做什么(什么都不改)
sudo -n true 2>/dev/null; bash scripts/apply_p9_log_hardening.sh --dry-run

# ② 真做(会重启 rk-gate / rk-gate-fanout / rk-gate-watchdog —— 必须停 4 路真实流)
sudo bash scripts/apply_p9_log_hardening.sh

# ③ 验收
systemctl is-active rk-gate rk-gate-fanout rk-gate-watchdog
ls -l /proc/$(systemctl show rk-gate -p MainPID --value)/fd | grep rk-gate   # 不该有 "(deleted)"
tail -f /var/lib/rk-gate/logs/rk-gate-error.log
grep -c . /var/log/rk-gate*.log 2>/dev/null   # 镜像区里应该没有业务日志了
```

脚本全程**不打印** `gate.env.local` 内容、**不写入任何密码**；`--dry-run` 下不碰任何生产文件（已实测 md5 不变）。

---

## 三、中继自启与依赖关系固化

### 3.1 核查发现的最大缺口

线上 `rk-gate-fanout.service` 与仓库模板**逐字节一致**，`10-fanout.conf` 也一致（仅一段过时注释）。但：

- `install_gate_service.sh` 的 `UNITS` 里**没有** `rk-gate-fanout.service` → 不会被装到 `/etc`
- **完全没碰** `/etc/systemd/system/rk-gate.service.d/` → `10-fanout.conf` 没人装
- `systemctl enable` 列表里也没有中继
- 全仓 grep 无任何脚本负责装 drop-in

⇒ 线上能跑纯粹是 2026-11-27 00:26 有人**手工 cp 过**；换板/重装就会丢，且**没有任何检查会报**。

### 3.2 本次固化

| 项 | 内容 |
|:--|:--|
| 安装 | `UNITS` 加中继；新增 drop-in 安装（`install -m 0644`）；`enable` 加中继；重装时先重启中继再重启业务 |
| 卸载 | 补齐：disable 中继 + 删 `/etc/.../rk-gate.service.d/`（脚本自述「零残留」原来做不到） |
| 双保险 | `rk-gate.service` 的 `[Unit]` 也加 `Wants=/After=rk-gate-fanout.service` —— drop-in 万一没装上仍兜底 |
| 验收 | `acceptance_checklist.sh` 比对列表加中继 unit + drop-in；加断言「中继必须 enabled」「rk-gate 的 After 必须含中继」；卸载零残留检查同步补齐 |
| 过时注释 | 线上 drop-in 还写着「由中继的 ExecStartPost 在它回来之后重启业务」—— 那个 `ExecStartPost` 早已删除（正是为规避排序死锁）。仓库版已改对，落地脚本会刷回 |

### 3.3 回滚弹性（实测，非推断）

- `Wants=` 指向 not-found / masked 时主 unit **正常启动**（`systemd-run` 实测 `AUDIT_MAIN_UNIT_STARTED`）；对照组 `Requires=` 启动被拒
- ⇒ 回滚到 MP4 模式、删掉中继 unit，`rk-gate` 照常起
- 中继 unit 里**没有任何有效的 `ExecStartPost=`** → 无排序死锁
- 安装脚本重启中继前会先看源地址文件在不在：MP4 模式下该文件本就不存在，此时不重启中继（它会起不来并反复重试）

---

## 四、单测与红线审计

### 4.1 自动化单测（24 项全绿）

| 套件 | 项数 | 结果 |
|:--|:--|:--|
| `tests/test_gate_hub.py` | 20 | **OK**（连跑两次稳定） |
| `tests/test_watchdog_l1.py` | 4 | **OK** |

新增覆盖：`/api/records` 直连与反代 · 车牌过滤正反例（`。`/`品`/`Ca`/`""` → 绝不输出 `苏N。`；`A339058` → `苏N·A339058`）· 日志尾部噪声过滤（168 条真实噪声）· 同轨迹去重 · 配置落盘回显 · HTML 无原始字典 · RTSP 脱敏 · copytruncate 不误判 · 改名式轮转 · deleted inode 判定

### 4.2 沙盒 HTTP 验测（18080 + 18081，不占 8080）

| 项 | 结果 |
|:--|:--|
| 18 条路由（直连 9 + 反代 9） | **全部 HTTP 200** |
| 最慢一次响应 | **56.4 ms**（门槛 < 100 ms） |
| headless chromium | **0 条 JS 报错**；事件表被 JS 真实填充 |
| 渲染后 DOM 原始字典文本 | **0 处** |
| 进程残留 | **已杀净**（`pgrep` 空，18080/18081/18082 全部空闲） |

### 4.3 生产服务全程未受干扰

| 服务 | 会话开始 | 会话结束 | MainPID 变化 | NRestarts 变化 |
|:--|:--|:--|:--|:--|
| `rk-gate` | active / 4139647 / 0 | active / 4139647 / 0 | **无** | **无** |
| `rk-gate-fanout` | active / 4136026 / 1 | active / 4136026 / 1 | **无** | **无** |
| `rk-gate-watchdog` | active / 4139650 / 0 | active / 4139650 / 0 | **无** | **无** |
| `rk-kernel-log` | active / 2454287 / 0 | active / 2454287 / 0 | **无** | **无** |

看门狗告警日志 234 字节未变；4 路仍在出帧（`frame 649700`）。

### 4.4 红线审计

| 红线 | 结论 |
|:--|:--|
| 禁碰目录（`src/` `include/` `CMakeLists.txt` `models/` `archive/rk12ch/` `third_party/` `config/gate.env`） | `git diff main` **0 改动** |
| `gate_hub.py` 行数 | **450 行**（≤450 ✓） |
| 第三方依赖 | **0 新增**（中枢纯标准库；抓帧走子进程，OpenCV 是板上既有依赖且缺了会降级报错） |
| 凭据泄露 | Git 跟踪 695 个文件 + 全历史：**0 处**含真实 `user:pw` 组合（脚本用精确组合比对，非模糊匹配） |
| 密码写入 | 本次全部改动**未写入任何密码**；`apply_p9_log_hardening.sh` 不打印 `gate.env.local` 内容 |
| `git push` | **未执行** |
| 沙盒进程 | **已杀净** |

---

## 五、待人工执行 / 待确认

1. **执行 `sudo bash scripts/apply_p9_log_hardening.sh`**（会重启 3 个服务，4 路真实流短暂中断）
2. **二次打开浏览器验 `/hub` 新画面**（建议重点看：4 路控件、草稿提示、刷新实景抓拍、事件表）
3. 确认后再合入 `main` 并打标 `v2.7-gate-hub-mvp` —— **本次未做**
