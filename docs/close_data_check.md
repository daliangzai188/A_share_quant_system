# 收盘数据核对（2026-12-10起）

## 一、为什么要做

2026-12-07~12-09 QMT 行情线路落后，15:10 收盘采集用到的行情快照停在一两个小时以前，QMT 自己算的涨停池
12-07 少 2 只、12-08 少 8 只、12-09 少 21 只（12-09 另有 1 只连板天数被前一天的漏选带错）。过去日子的涨停池
存下来以后也不会再改，漏掉的股票会一直影响之后的连板天数和选股。用户要求（2026-12-10）：

> 既不能漏掉，也不能算错……要能发现异常，或者是要做互相校验，或者是做两次检查。总之不能漏。

做法是三道防线，全部自动，不用用户每天去看、去重跑：

1. **收盘采集拒绝过时快照**（QMT 里，15:10）：当天日线要靠快照补时，快照时间早于 15:00:00 的超过 20 只，
   不生成，写 `data/state/close_snapshot_stale.json` 并报错；收盘流水线每 5 分钟照常重跑，等 QMT 日线到齐。
   守护进程看到这个文件推送一次“行情快照落后”。
2. **每天晚上和 Tushare 逐只核对**（QMT 外取数，QMT 里核对）：Tushare 出数后，把信号日日线和最近 10 个交易日的
   涨停池送进 QMT，守护进程每 2 分钟核对一次。
3. **不一致自动重算，重算后仍不一致就改用 Tushare 数据**（用户 2026-12-10 决定）：最多重算 2 次；
   到截止时间还没核对通过（或没取到 Tushare 数据），**当天 ACE、M 不开新仓**，L 照常，推送说明。

## 二、核对标准（按 2026-11-26~12-09 实测定）

| 数据 | 必须一致 | 不比 |
|---|---|---|
| 涨停池（最近 10 个交易日） | 股票代码集合相同；收盘价相同（差不超过 0.005）；连板天数相同；封单金额相差不超过 2% | 首次/最后涨停时间、炸板次数（两边算法不同，正常日子约 12% 的行不同；现行实盘和回测本来就有这个差别） |
| 日线（信号日） | Tushare 有成交（vol>0）的股票 QMT 都要有；开高低收、昨收相同（差不超过 0.005）；成交量、成交额相差不超过 1% | 北交所的成交量、成交额 |

单位：QMT 日线成交量 = Tushare `vol`（手）；QMT 成交额（元）= Tushare `amount`（千元）× 1000。

## 三、每天的时间线

| 时间（北京） | 在哪里 | 做什么 |
|---|---|---|
| 15:10 起 | QMT 收盘流水线 | 采集；快照过时就拒绝生成（第一道防线），每 5 分钟重跑 |
| 15:40 起 | 虚拟机推送转发程序 | 每 10 分钟跑 `scripts/build_close_reference.py`：取 Tushare 信号日日线、最近 10 天涨停池，查 Tushare 自己出全了没有（日线行数不少于前一天的 98%；涨停池都是收盘价=涨停价的股票，且至少占非 ST 收盘价=涨停价股票的 85%）；**连续两次取到一样的内容才发布**，写进注册表 `HKCU\Software\A_System\QmtNative\CloseRef`。发布后到当晚 23:00 每小时再取一次，Tushare 改过数据就重新发布 |
| 发布后 1 分钟内 | QMT | 读注册表，校验通过存成 `data/reference/close_reference.json`（日志 `close reference for … loaded from the forwarder`） |
| 每 2 分钟 | QMT 里的守护进程 | 逐只核对。一致 → `confirmed`（只记日志）；不一致 → 推送“正在自动重算”，重跑收盘流水线：存着的涨停池和 Tushare 不一致的日子重新生成，重新生成后仍不一致就整天改用 Tushare 涨停池；日线 QMT 缺的、不同的改用 Tushare 的值。重算完核对一致 → `corrected`，推送“已改正”，重算计划并重推 |
| 次日 08:00 | 守护进程 | 截止前 30 分钟起不再发起新的重算 |
| 次日 08:30（截止） | 守护进程 | 还没核对通过 → `failed`（重算 2 次仍不一致）或 `unavailable`（没取到 Tushare 数据），推送“ACE、M 不开新仓”，之后不再翻案 |
| 08:50 早盘推送 | 守护进程 | 计划推送带一行“【收盘数据】……” |

截止前已经判“未通过”的，Tushare 重新发布、核对一致还会改判 `corrected`，推送“已改正”并重算计划。

## 四、不开新仓的范围

- 核对没通过：**ACE（含 D）、M 不开新仓**，已有持仓的卖出、止盈止损照常；L 用龙虎榜数据，不受影响，照常。
- 核对还没出结果（截止时间以前）：计划推送写“核对通过才开仓（ACE、M）”；正常日子 Tushare 一般收盘后一两个小时出数，
  夜里就已核对完。
- 门禁在执行时实时读核对结果（`src/close_data_check.py` 的 `close_data_gate`）：组合引擎开仓前（`live_open_gate`）、
  M 开仓前（`src/daemon/buy_m.py`）、方案甲判定之后（`src/daemon/plans.py`），读不了按没通过处理（fail-closed）。

## 五、配置（`config/config.json` 的 `close_data_check`）

| 键 | 现值 | 含义 |
|---|---|---|
| `enabled` | true | false 时全部不做，和以前完全一样（生产链对照标准用的合成配置没有这一段） |
| `reference_days` | 10 | 核对最近几个交易日的涨停池 |
| `repair_cutoff` | `08:30` | 截止时间 |
| `max_repairs` | 2 | 自动重算次数上限（Tushare 重新发布时重新计数） |
| `fd_amount_tolerance` | 0.02 | 封单金额容差 |
| `volume_tolerance` | 0.01 | 成交量、成交额容差 |
| `snapshot_min_time` | `15:00:00` | 快照早于这个时间算过时 |
| `snapshot_stale_tolerance` | 20 | 过时快照超过这么多只就拒绝生成（正常日子的快照时间分布上线后第一天看日志“当日快照时间”核实） |

## 六、文件

| 文件 | 内容 |
|---|---|
| `src/close_data_check.py` | 核对标准、门禁、参考数据编码（QMT 和 QMT 外共用，兼容 Python 3.6） |
| `src/daemon/close_check.py` | 守护进程的核对线程、自动重算、推送 |
| `scripts/build_close_reference.py` | 虚拟机上取 Tushare 参考数据并发布（推送转发程序调起；排查用的 `--no-registry` 只留档到 `reports/close_reference/no_registry/`，不写注册表，也不影响正式发布） |
| `qmt_native_phase0/qmt_notify_forwarder.py` | 定时调起上面的脚本（调度出错只记日志，不拖垮推送转发等其他功能；L 计划、18:40 的 QMT 外策略检查也一样，出错时到点没出结果的提醒照样推） |
| `data/reference/close_reference.json` | QMT 收到的参考数据（不进 git） |
| `data/state/close_data_check.json` | 每个信号日的核对结果（保留 15 天） |
| `data/state/close_data_repair.json` | 最近一次重算改了什么 |
| `data/state/close_snapshot_stale.json` | 最近一次拒绝过时快照的记录 |
| 虚拟机 `reports/close_reference/` | 每次取数的结果和发布记录（保留 15 份） |

QMT 侧（QMT 工作仓库）：`inqmt/replacements/collect_all_data.py`（快照新鲜度、按参考数据重建）、`inqmt/qn_host.py`
（读注册表 `CloseRef`）；测试 `inqmt/test_close_ref_feed.py`、`inqmt/test_close_ref_collect.py`，已加进完整回归。

## 七、换版和排查

- 换版时要重启推送转发程序（`Stop-ScheduledTask A_System_QmtNotifyForwarder; Start-ScheduledTask A_System_QmtNotifyForwarder`），
  不然转发程序还是旧代码、不取 Tushare 数据，08:30 后 ACE、M 会按规则不开仓。步骤见 QMT 换版手册附录。
- 查当天结果：QMT 日志搜“收盘数据核对”“QMT原生采集”“close reference”；计划推送里的“【收盘数据】”一行。
- 推送“没取到 Tushare 核对数据”：先看虚拟机转发程序在不在跑、`reports/close_reference/` 里最新一份的报错
  （Tushare 没出全、取数失败、注册表写不了）。
- 这项检查只保证 QMT 用的数据和 Tushare 一致；Tushare 自己出错（两次取到一样的错数据）查不出来，靠完整性检查挡住
  明显没出全的情况。
