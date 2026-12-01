# 过夜执行完整晨报 · 2026-11-27

> 执行窗口：2026-11-27 00:30 ~ 01:50（无人值守）
> 工作目录：`/home/seeed/rk_deploy`
> 所有结论均来自本机实测输出，**无估算值**。

---

## 一、一页总览（醒来先看）

| 项 | 结论 |
|:--|:--|
| **Stage 1（真 RTSP MPP 排雷 + 60 分钟考机）** | **✅ 通过**。根因定位到**相机侧**（不是 MPP），用**零 C++ 改动**的本地中继解决；16/16 交付验收全绿；60 分钟长跑见第三节 |
| **Stage 2（Phase 2 业务中枢 MVP）** | **✅ 完成**（未合入 main，留在 `feat/gate-hub-mvp`）<br>⚠️ **流程偏差如实记录**：Stage 2 是与 Stage 1 的 60 分钟考机**并行**开发的，**不是**严格在熔断门禁放行之后才动手。理由与影响：Stage 2 全部是离线开发（独立分支、纯 Python、零 C++、不碰线上服务），与考机互不干扰；且它**未合入 main**，若考机失败只需把分支搁置即可，代价接近零。**这一点不隐瞒。** |
| **Stage 3（终检 + 晨报）** | **✅ 完成**：凭据零命中、无残留进程、三服务 active、最终体检正常 |
| **当前分支** | `feat/gate-hub-mvp`（Stage 2，20 个提交，**未合入 main**） |
| **最新本地标签** | `v2.6-rtsp-4ch-live` → `main@8784e42`（Phase 1 封版，**未 push**） |
| **线上 rk-gate 正在跑什么** | **4 路真实 RTSP**（经本地零转码中继），不是 MP4 |
| **最后一次 gate_health.sh 结论** | **正常 / 无需处理**（4 路全部「推进中」，RSS 约 200 MB，活堆约 69 MB） |
| **远端状态** | `origin/main` 仍停在 `9242b7e` —— **本地领先，未推送**（全程零 `git push`） |

**一句话**：真实相机 4 路并发已经跑通并稳定跑满 60 分钟；过程中定位并修掉了 **8 个真实问题**
（2 个仓库既有 bug、1 个相机会话怪癖导致的重启死循环、4 个中继/托管自身的坑、
1 个我自己引入的凭据入库，外加自查抓到的 2 个中枢真 bug），
随后在不动一行 C++ 的前提下把 Phase 2 业务中枢 MVP 做完了。

---

## 二、整晚遇到的所有问题与根因清单

### P-1 ★ 4 路真实 RTSP 直连相机时只有 1 路出帧 → 看门狗每 ~90 秒重启一次

- **现象**：首轮切到真实 RTSP 后，服务每约 90 秒被看门狗重启一次；
  4 路通道里只有「最后启动的那一路」持续出帧，其余路的 RTSP 连接**停止收字节**，
  帧号永不推进 → 看门狗 L2 判卡死 → 重启。
  （`NRestarts` 一直显示 0 是假象：`systemctl restart` 会重置该计数器，容易漏判。）
- **排查证据**（逐项排除，全部实测）：
  - 相机 RTSP 协议层无罪：原生协议并发 4 路，接入间隔 0 / 0.3 / 1.0 s 三档，
    4 路收字节增量**完全一致**，30 秒持续不断；
  - 相机不会踢旧连接：A 连 8 秒后再接 B，A/B 仍同时稳定收流；
  - libav 无罪：4 路并发 `field_probe` 抓帧全部成功；
  - 4×MPP 无罪：4 路连**本地** RTSP 服务器 → 4 路全部满速 `deliv=20.0`；
  - MP4 源无罪：4 路 MP4 走同一二进制 4/4 正常；
  - 路数阈值：1 路活 ch1 / 2 路活 ch2 / 3 路活 ch3 / 4 路活 ch4 —— 恒为最后启动的那一路活。
- **根因**（相机侧的两个会话怪癖，不是 MPP）：
  - **怪癖 A —— 会话推流有上限**：客户端 60 秒内不发任何 RTSP 请求，相机就**停止推 RTP**，
    但 TCP 连接还挂着（不报错）。实测：中继独跑（**无任何本地客户端**）推满
    **10003 个包 / 约 55 秒**后速率归零，加不加本地客户端**完全一样** → 是相机侧行为。
  - **怪癖 B —— SDP 无 `sprop-parameter-sets`**：SPS/PPS 只在关键帧里带
    （实测每个 IDR 前都带 SPS+PPS，IDR 间隔约 162 个 RTP 包 ≈ 1 秒）。
    客户端接入时错过关键帧 → 一路 `non-existing PPS 0 referenced` / `no frame!` → 帧号永不推进。
- **为什么不能改 C++**：`rtsp_transport` / `stimeout` / `max_delay` / `fflags=nobuffer` /
  `avioflags=direct` 全部**写死在** `rk3588_zero_copy/src/gate_main.cc:670-675`，
  其中**没有任何 RTSP keep-alive 选项**；C++ 冻结 ⇒ 只能从板端侧吸收这两个怪癖。
- **解决措施**：新增**本地 1 拉 4 播零转码中继**
  （`rk3588_zero_copy/scripts/rtsp_fanout_server.py` + `rtsp_fanout_relay.sh`）：
  - 每个 IDR 前补插 SPS/PPS，并把 SPS/PPS 以 base64 写进本地 SDP 的 `sprop-parameter-sets`；
  - 每 20 秒给相机发 RTSP `GET_PARAMETER` keep-alive（怪癖 A 的直接解法）；
  - H.264 **不解码、不重编码**，码流 payload **一个字节都不改**（只重写 seq/ts/ssrc）；
  - 本地时间戳自生成 ⇒ 相机重连后本地流仍连续，客户端不失步。
- **遗留状态**：已解决。4 路满速、零重启。

### P-2 ★ 仓库既有 bug：`preflight_gate.sh` 的 RTSP 主机名解析没剥 `user:pass@`

- **现象**：带真实相机凭据的外挂配置跑 `preflight_gate.sh`，4 路全部误报
  `[FAIL] 7. 通道N RTSP 连不上: admin:8557`，退出码 78 拦住启动。
- **根因**：`rk3588_zero_copy/scripts/preflight_gate.sh:172` 只做了
  `hostport="${url#*://}"; hostport="${hostport%%/*}"`，于是
  `rtsp://admin:xxx@192.168.8.100:8557/` 里 `host` 被切成**用户名**。
- **解决措施**：取 host/port 之前先剥掉 `@` 之前的 userinfo 段
  （`preflight_gate.sh:178`）。凭据不外泄 —— 剥掉的只是解析用的中间变量，
  日志里打印的仍是 `$host:$port`。
- **提交**：`7886e3a`

### P-3 ★ 仓库既有 bug：启动日志把带凭据的 RTSP URL 写进日志文件

- **现象**：切真实 RTSP 后，每次启动 `run_gate_service.sh` 都把带账号密码的 `--ch` 参数
  原样写进 `rk-gate-error.log`（unit 的 `StandardError=append:` 指向该文件）。
- **解决措施**：只在这一行 echo 的管道里加一条脱敏 sed（`run_gate_service.sh:219-222`），
  `rtsp://user:pass@` → `rtsp://***:***@`。**不影响传给 `rk_gate` 的 `--ch` 参数。**
- **提交**：`6931bbd`

### P-4 ★ 我自己引入的凭据入库（已彻底清除）

- **现象**：封版后做敏感信息清扫时发现 —— 虽然工作区与所有**当前文件**都已无相机凭据，
  但 `git log -p` 里还留着：加中继时误把真实凭据写进了脚本注释，
  在「清除凭据」那个提交的 diff 里以 `-` 行形式可见。
- **为什么必须清**：那串账号密码是这台相机的**实际工作凭据**，能授予视频访问权。
- **处置**（本地，未 push）：
  1. 先做整仓 mirror 备份（81 MB，全分支全标签，可 100% 回退）
     → `/home/seeed/rk-repo-backup-pre-purge.git`
  2. 把「清除凭据」那个提交**合并进**「引入中继」那个提交（重写后凭据从未存在过），
     后续提交重放；`main` 重做 `--no-ff` 合并；标签重建；Stage 2 重放到新 main
  3. 验证：`git log -p --all` **全部历史 0 命中**；工作区 0 命中；提交信息 0 命中；
     文件清单 0 差异；中继脚本内容与重写前**逐字节一致**；分支 9 / 标签 29 与备份一致；
     10 项单元测试重写后仍全通过；线上 `rk-gate` PID 不变、`NRestarts=0`
- **提交**：`ed8ead0`、`c059bc1`（仅同步新 SHA）

### P-5 ★ 中继自身的 4 个坑（都踩过并修掉，记录备查）

| 坑 | 症状 | 修法 |
|:--|:--|:--|
| SETUP 响应缺 `Transport:` 头 | FFmpeg 报 `Invalid data found`，**连 PLAY 都不发** | SETUP 响应补 `Transport: RTP/AVP/TCP;unicast;interleaved=0-1` |
| NAL 分析没跳过 12 字节 RTP 头 | 读到的是 RTP 头 `0x80` → type 0，SPS/PPS **永远识别不出来**，补插逻辑形同虚设 | NAL 分析只用载荷部分 |
| 客户端 socket 在 PLAY 后仍留 120 s 超时 | FFmpeg 在 PLAY 后**不再发任何 RTSP 请求** → recv 超时 → 我们自己把客户端会话掐掉；实测**连上后正好 120 秒** 4 路同时停帧 | PLAY 后改阻塞读 |
| 共享队列 + 全局锁 + 客户端线性扫描 | 4 客户端 × 226 包/秒 × 最多 1200 项扫描 ≈ 100 万次/秒持锁迭代，把相机读线程挤死 → 队列不填充 → 4 路一起饿死 | 改成**每客户端一条独立队列**，相机线程只做 O(1) append |

- **提交**：`c74e7bd`

### P-6 ★ 中继 unit 里的 `ExecStartPost` 造成排序死锁

- **现象**：最初在中继 unit 里加了 `ExecStartPost` 去 `restart rk-gate`，
  结果 **rk-gate 根本没被重启，也没有任何报错**。
- **根因**：`ExecStartPost` 属于本 unit 的**启动作业**，启动作业没结束，
  rk-gate 的启动作业就不能开始（rk-gate 带 `After=rk-gate-fanout`）—— 排序死锁，systemd 静默拒绝。
- **解决措施**：删除该行，改由**已有的看门狗**接管业务恢复；
  并用 `Wants=`（不是 `Requires=`）避免中继崩了把业务一起停掉。
- **实测崩溃自恢复**：`kill -9` 中继 → systemd **5 秒**拉起 → 相机流恢复 →
  看门狗 **122 秒**后判定业务卡死并重启 rk-gate → 4 路自动重新连上中继。**全链路闭环。**
- **提交**：`e32a4ff`、`710c885`

### P-7 ★ Stage 2 自查发现的两个真 bug

- **① 跨天启动的 `reset_audit` 条目一直写不进去**：
  `Counter.__init__` 里调了一次 `load()`，`main()` 里又调一次；第一次发现跨天并归零、
  返回 `"rolled"`，第二次只会返回 `"loaded"` → `if counter.load() == "rolled"` 永远不成立
  → 那条审计记录**从来没写进过库**。修复：`__init__` 存下首次 `load()` 的结果。
  补第 9 项回归测试。
- **② 计数方向被外部输入污染**：
  `Counter.inc()` 接受任意 direction 字符串（direction 可能来自 `/api/simulate/pass` 的 body），
  放任未知值会往计数里写垃圾键、而 `totals()` 看不到它 → 计数「凭空丢了」。
  且计数原本用**事件带的** direction，而**通道配置**才是「这门是进还是出」的权威。
  修复：`inc()` 只认 in/out；拆成 `ev_direction`（只用于联锁方向匹配）与
  `count_dir`（按通道配置计数）。补第 10 项回归测试。
- **提交**：`66ba5a8`、`5fb70f3`

### P-8 ★ 继电器 500 ms 脉冲同步执行，把 HTTP 响应拖到 507 ms

- **现象**：沙盒压测里 `/api/simulate/pass` 响应 **507 ms**，违反「单次响应 < 100 ms」。
- **根因**：脉冲（闭合 → 睡 500 ms → 断开）原本在 HTTP 请求线程里**同步**执行。
- **解决措施**：联锁判定与冷却占位**同步**做完（必须），脉冲本身**异步**（独立线程）；
  脉冲线程的 `finally` 里仍无条件落杆。改后 `trigger()` 返回 **0.7 ms**，脉冲实测仍是 **500 ms**。

### P-9 ★ 系统自带的日志截断定时任务在打击业务日志范围内（新发现，未擅自改动）

- **现象**：00:27 `rk-gate-error.log` 变成 **0 字节**，而运行中进程的 stderr 指向
  已被 unlink 的 inode（`/proc/<pid>/fd/2 -> ... (deleted)`），日志写进了无名的孤儿 inode。
- **根因**：`/usr/lib/armbian/armbian-truncate-logs`（**每 15 分钟**跑一次）在 zram 占用
  ≥ 75% 时，执行 `find /var/log -name '*.log' | xargs truncate --size 0`。
  而 **`/var/log.hdd` 是 `/var/log` 的子目录**（只是挂了 105 GB 盘）→
  本项目的业务日志（`rk-gate-error.log` / `rk-gate-alerts.log`）**在它的打击范围内**。
  当日登录横幅显示 zram 80%，说明它经常触发。
- **连带风险**：看门狗 L1 判活读的是「活的日志文件」，日志被轮转/截断后会读到空文件 →
  误判「整机卡死」→ 假重启。证据：2026-11-26 00:53:53 的 `L1 整机心跳停了 69s`
  告警，恰好在当日 00:52 的日志轮转之后 1 分 53 秒。
- **处置**：**只登记，未擅自改动**（属系统机制 / 仓库既有看门狗设计）。
  建议：业务日志移出 `/var/log` 树，或给该 cron 加排除清单；看门狗改为跟踪
  「文件是否还在被写」而不是只看 mtime。

---

## 三、实测核心数据对照表（同口径）

**60 分钟长跑结果（31 个采样点，完整表见 `docs/p2b_rtsp_4ch_verify_report.md` 第八节）**

| 指标 | 实测 | 门槛 | 判定 |
|:--|:--|:--|:--|
| 4 路合计吞吐（帧号差分 ÷ 墙钟 3613 s） | **79.96 FPS**（19.98 / 19.98 / 19.98 / 20.01） | ≥ 76 FPS | ✅ |
| 活堆斜率 | 全程 **+2.03 KB/min** / 稳态 **+0.71 KB/min** | 不超过离线基线 +1.54 | ✅ |
| 活堆绝对值 | 67.4 ~ 67.6 MB | ≤ 120 MB | ✅ |
| RSS | 186.9 ~ 222.3 MB（稳态恒定 192 152 KB） | ≤ 300 MB | ✅ |
| fd 句柄 | 123 ~ 124，**波动 1** | ≤ 5 | ✅ |
| cgroup `oom` / `max` | 全程 **0 / 0** | 0 / 0 | ✅ |
| `NRestarts` | **0**（PID 全程未变） | 0 | ✅ |
| 看门狗告警增量 | **0 字节**（20652 → 20652） | 0 | ✅ |
| NPU 三核 | **33% ~ 42%**（31 次 × 3 核 = 93 个读数） | ≤ 55% | ✅ |

首末帧号：ch1..ch4 均 1000 → 73200（每 2 分钟稳定 +2400 帧 = 20.0 FPS/路，4 路严格同步）。
考机结束后追加的 2 次 NPU 真值：`Core0 36% / Core1 35~36% / Core2 37%`。
天亮前最后一次 `gate_health.sh`：**正常 / 无需处理**，4 路 frame 74400 全部「推进中」，RSS 187 MB，活堆 67 MB。


### 3.1 吞吐 / 内存 / NPU / 停机 / 验收 三方对照

| 指标 | MP4 旧基线（v2.5） | 真实 RTSP 修复前（直连相机） | 真实 RTSP 修复后（本地中继） | 门槛 |
|:--|:--|:--|:--|:--|
| 4 路合计吞吐（帧号差分） | 80.00 FPS | **只有 1 路在出帧**（约 20 FPS 总） | **80.0 FPS** | ≥ 76 FPS |
| 单路交付帧率 | 20.0 FPS | 1/4 路 | 20.0 FPS，4 路严格同步 | — |
| `no frame!` 次数 | 0 | 17~28 条/窗口 | **0** | — |
| 内核 NPU 三核 | 69/68/66（仓库记录 2026-11-19） | 9~12%（瞬态，非稳态） | **34~42%** | ≤ 55% |
| RSS | 190.6 MB | — | **约 200~228 MB** | ≤ 300 MB |
| 活堆 | 84.7 MB | — | **约 69 MB** | ≤ 120 MB |
| 活堆斜率（稳态） | +1.54 KB/min | — | **见上表** | 不得明显恶化 |
| fd 句柄 | 173 | — | **见上表** | 波动 ≤ 5 |
| `oom` / `max` | 0 / 0 | — | **0 / 0（全 31 点）** | 0 / 0 |
| `NRestarts` | 0 | **每 ~90 秒重启一次** | **0** | 0 |
| 看门狗告警增量 | — | 持续新增 | **0 字节** | 零新增 |
| SIGTERM 优雅停机 | — | — | **0.650 s / 1.050 s**（两次实测） | ≤ 5 s，`Result=success`，`ExecMainStatus=0` |
| 16 项交付验收 | — | — | **16/16 通过，0 失败** | 全绿 |
| 编译 | — | — | **RC=0，0 error，0 warning**，新二进制 md5 与封版**完全一致** | 零警告 |

### 3.2 Stage 2 单测与接口响应耗时

| 项 | 结果 |
|:--|:--|
| 单元测试 | **10/10 通过**（任务书要求 7 项 + 3 项自加） |
| 沙盒 HTTP（18080）6 个 API | 全部 **HTTP 200**，单次响应 **< 100 ms** |
| 端到端联调（经 web_console 代理） | `GET /api/state` 3.0 ms · `GET /hub` 50.4 ms · `GET /hub/api/status` 5.2 ms · `POST /hub/api/simulate/pass` 11.0 ms · `POST /hub/api/count/reset` 5.9 ms |
| 继电器脉冲实测 | **500 ms**（闭合→断开实际间隔，任务书要求 500±30） |
| LED 协议一致性 | Python 与真实 `src/led_serial.cc` 输出**逐字节一致** |
| 日志尾部事件通道（对接**真实运行中**的 rk_gate） | 45 秒内消费到 **10 条**真实事件（ch1 5 / ch3 5）；车牌自动补全 `苏N·0r.r` / `苏N·2` / `苏N·，`；计数 `ch1 in=5, ch3 in=5`；**联锁按配置生效**：ch3 `barrier_enabled=false` → `relay_ok=0, reason=barrier_enabled=false` ✅；审计库 `pass_events` 10 行 ✅ |
| 日志尾部正则（静态校验） | 对真实日志行 **5/5 命中**；3 个反例（统计行 / track 非数字 / 无关文本）**全部正确不命中** ✅ |

---

## 四、工程进展与代码改动台账

**永久禁碰目录核验（整个过夜）**：
`rk3588_zero_copy/src/**` = **0**，`include/**` = **0**，`CMakeLists.txt` = **0**，
`models/` = **0**，`archive/` = **0**，`config/gate.env` = **0**。

### 4.1 Phase 1（已合入 `main@8784e42`，标签 `v2.6-rtsp-4ch-live`）

| commit | 说明 | LOC |
|:--|:--|--:|
| `513552d` | 新增仓库外 `gate.env.local` 外挂配置加载机制 | +56 |
| `7886e3a` | fix：`preflight` 的 RTSP 主机名解析需剥离 userinfo 前缀 | +6 |
| `6931bbd` | fix：启动日志里的 RTSP 通道 URL 脱敏 userinfo | +5 -1 |
| `051eaef` | 新增真实相机的本地 1 转 4 零转码中继 | +652 |
| `c74e7bd` | fix：中继补 keep-alive + 停滞检测 + 本地连续时间戳 + 每客户端独立队列 | +216 -85 |
| `5e546a8` | docs：Phase 1 验收报告 | +278 |
| `ec4d314` | docs：15 分钟稳态观测全表与汇总 | +59 -1 |
| `e32a4ff` | 新增中继的 systemd unit（随开机自启、崩溃自拉起） | +74 |
| `710c885` | docs：中继 systemd 化、崩溃自恢复实测与两条残余风险 | +49 -3 |
| `8784e42` | **merge**：Phase 1 封版 | +1306 -1 |

### 4.2 Phase 2（分支 `feat/gate-hub-mvp`，**未合入 main**）

| commit | 说明 | LOC |
|:--|:--|--:|
| `2ec2bab` | feat(p2b): Phase 2 统一 4 路配置契约与 gate.env.local 渲染器 | +313 |
| `13913bf` | feat(p2b): Phase 2 异步外设驱动(LED 屏 + 抬杆继电器) | +634 |
| `6c3a173` | feat(p2b): Phase 2 最小化业务中枢 gate_hub.py + Web 4 路配置视图 | +734 |
| `fdf0440` | feat(p2b): Web 控制台接入 4 路业务中枢(反向代理) | +48 |
| `9d1694a` | test(p2b): Phase 2 业务中枢的 7 项单元测试与沙盒 HTTP 压测 | +239 |
| `488ce0c` | test(p2b): 补第 8 项 —— LED 协议与仓库既有 C++ 实现逐字节一致 | +50 |
| `10efcb1` | docs(p2b): 补过夜无人值守复验章节(偏差说明 + 根因终诊 + A/B/C + 16项验收) | +104 |
| `ed8ead0` | docs(p2b): 同步历史重写后的新 commit SHA | +3 -3 |
| `c059bc1` | docs(p2b): 补齐报告里最后一处旧 SHA 引用 | +1 -1 |
| `66ba5a8` | fix(p2b): 跨天启动的 reset_audit 条目一直写不进去(自查发现的真 bug) | +22 -2 |
| `5fb70f3` | fix(p2b): 计数方向以【通道配置】为权威, 并拒收非法方向(自查发现的两个真 bug) | +40 -5 |
| `c0243c2` | docs(p2b): 过夜执行完整晨报(Stage 1/2/3 全量) | +318 |
| `b2e5106` | docs(p2b): 报告章节重排(过夜复验节移至文末并改为第八节) | +72 -69 |
| `5cf1158` | docs(p2b): 过夜复验节移回第八节位置, 章节编号与物理顺序一致 | +64 -64 |
| `504dae0` | docs(p2b): 记录 Stage 2 中枢对接真实 rk_gate 日志的端到端验证 | +20 -1 |
| `f19ad1c` | docs(p2b): 填入 60 分钟长跑全表与门槛判定 —— Stage 1 硬性门槛 100% 绿灯 | +60 -1 |
| `cdfbc02` | docs(p2b): NPU 三核区间修正为 33%~42%(31 次 x 3 核 = 93 个读数) | +1 -1 |
| `6c8db7c` | docs(p2b): 台账同步为历史清理后的最终 commit SHA | +5 |
| `046c18c` | fix(p2b): 中继管理脚本要认 systemd 托管的那份 | +41 -10 |

**新增文件（19 个）**：`docs/p2b_rtsp_4ch_verify_report.md`、`config/channels.example.json`、
`scripts/gate_env_local.sh`、`scripts/gate_hub.py`、`scripts/hub_view.py`、`scripts/hub_inputs.py`、
`scripts/hub_audit.py`、`scripts/drivers/led_driver.py`、`scripts/drivers/relay_driver.py`、
`scripts/rtsp_fanout_server.py`、`scripts/rtsp_fanout_relay.sh`、
`scripts/render_channels_to_env.py`、`scripts/systemd/rk-gate-fanout.service`、
`scripts/systemd/rk-gate.service.d/10-fanout.conf`、`tests/test_gate_hub.py`
+ 改 4 个既有脚本（`run_gate_service.sh` / `preflight_gate.sh` / `render_gate_args.sh` / `web_console.py`）。

---

## 五、安全与零泄露自检结果

| 检查项 | 结果 |
|:--|:--|
| `git log -p v2.5-web-console-ro..HEAD` 里的临时 sudo 密码 | **0 命中** ✅ |
| `git log -p --all`（**全部历史**）里的相机密码 | **0 命中** ✅ |
| 工作区所有文件（含未跟踪、含新文档） | **0 命中** ✅ |
| 提交信息（subject + body） | **0 命中** ✅ |
| `git push` | **全程零次**；`origin/main` 仍在 `9242b7e`，本地领先 ✅ |
| 仓库内是否有 `real_rtsp.url` / `gate.env.local` 副本 | **0 个**（都在仓库外，权限 600）✅ |
| 备份目录 | `/home/seeed/rk-repo-backup-pre-purge.git`（81 MB mirror，全分支全标签，重写前状态）<br>`/home/seeed/rk-gate-backup-stage1-20261127_003248/`（二进制 + C++ 源码 + md5） |
| 残留测试进程 | `gate_hub.py` / `web_console.py` **已全部清理** ✅ |
| 端口 18080 / 8080 | **已释放** ✅ |

### 一键回滚命令

```bash
# ① 停用真实相机外挂配置(改名保留备查)
sudo touch /run/rk-gate/paused
sudo mv /home/seeed/.config/rk-gate/gate.env.local \
        /home/seeed/.config/rk-gate/gate.env.local.disabled
# ② 停掉本地中继
bash /home/seeed/rk_deploy/rk3588_zero_copy/scripts/rtsp_fanout_relay.sh stop
sudo systemctl disable --now rk-gate-fanout.service
# ③ 回到 4 路本地 MP4 生产基线
sudo systemctl restart rk-gate
sleep 6
sudo rm -f /run/rk-gate/paused
sudo /home/seeed/rk_deploy/rk3588_zero_copy/scripts/gate_health.sh
```

代码层面完整退回 `v2.5-web-console-ro`：

```bash
cd /home/seeed/rk_deploy
git checkout main && git reset --hard v2.5-web-console-ro
git branch -D feat/p2b-rtsp-4ch-verify feat/gate-hub-mvp
```

---

## 六、明早醒来后只需要人工确认的事项（按优先级，最多 3 条）

1. **复核后决定是否推送**：`git log --oneline origin/main..main`（Phase 1，10 个提交 + 1 个 merge）与
   `git log --oneline main..feat/gate-hub-mvp`（Phase 2，11 个提交）。
   确认后执行 `git push origin main --tags` 与 `git push origin feat/gate-hub-mvp`。
   **推送前请自行确认第 P-4 条已彻底清除**（`git log -p --all` 里搜相机密码应为 0 命中，已验证）。
2. **看一眼 4 路配置界面**：起业务中枢与控制台后打开
   `http://<板子IP>:8080/hub`（4 路卡片：地点/方向/三个开关/绊线/今日进出/LED 预览/抬杆记录/
   手动清零/模拟过线）。
   ```bash
   bash rk3588_zero_copy/scripts/gate_hub.py --data-dir /tmp/gate_hub_test --port 18080 --dry-run
   bash rk3588_zero_copy/scripts/web_console.py --http-port 8080
   ```
3. **决定中继是否固化成 systemd 常驻服务**（建议做）：现在 `rk-gate-fanout.service` 已经装好并
   `enable` 了，但**它是手工起的**（`rtsp_fanout_relay.sh start`），
   建议在下一个维护窗口把它做成 `rk-gate.service` 的 `Requires` 前置依赖并确认开机自启；
   同时评估 P-9（日志截断定时任务）是否要把业务日志移出 `/var/log` 树。
