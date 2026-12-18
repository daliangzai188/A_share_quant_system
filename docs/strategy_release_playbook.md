# 策略发布与后续操作手册

> 2026-12-15 本版采用 ACE + M + L，删除 D 的盘中策略、研究和回放。
> 历史混合证书只供核对旧版本。仓位和同日开仓顺序见[策略 L 与组合资金规则](strategy_l.md)。
> 发布与 QMT 换版单独核验，实际运行版本以终端为准。

本文档用于指导后续操作。以后你让我“先读文档”时，优先读取：

```text
AGENTS.md
README.md
docs/strategy_release_playbook.md
```

核心原则：

```text
固定策略版本
发布前验证
运行期不随意改参数
每天核对执行，季度体检、年度复核，异常触发临时复核
先模拟，后小资金，再考虑扩大
```

需要专门进行月度研究时，研究方法以
[ACE 月度数据更新、策略优化与精确回测标准流程](monthly_acde_optimization_sop.md)为准。
每次选出研究胜者后，必须先展示上月旧窗口、旧策略新窗口、新策略新窗口三组结果，
逐项说明规则、样本、收益、回撤和交易差异，然后停止等待用户审核。研究阶段不得直接
修改正式配置或提交代码；只有用户明确要求再次精准校验并在成功后提交，才进入最终
认证与提交阶段。

### 固定组合腿序标准

研究、优化、回测、认证和生产执行在 ACE 内部统一使用以下固定顺序。

```text
A > C
```

A 优先，C 在 A 无计划时补位（原第三顺位 E 于 2026-12-18 删除）。两者都无计划时 ACE 不开仓。
高顺位已有计划，即使未成交也不转向低顺位。整账户按 ACE → L → M 核对资金，
同票回避、A/L 分仓、停手和连亏降仓沿用组合规则。

每次优化必须执行：

```text
冻结 A>C 和其余组合参数
    ↓
按真实action_date和退出日回放单账户资金
    ↓
先检查被优化策略的独立指标
    ↓
再核对只替换该策略后的 ACE 指标及 ACE + M + L 整体指标
    ↓
复核样本、回撤、最大亏损、连续亏损、成交、滑点和过拟合风险
    ↓
通过发布认证后才允许建立新版本
```

禁止用信号日替代开仓日重排候选，禁止低优先级策略绕过高优先级正式计划。
其他腿序结果只能用于诊断。除非用户以后明确推翻本标准并完成独立顺序发布流程，
普通因子、阈值、过滤、排序和退出优化都不得修改 `A>C`。

### 当前model=3冻结发布门禁

当前实盘组合除了认证文件的配置/代码/输入哈希外，还必须通过
`config/strategy_release_freeze.json`。认证脚本允许刷新认证时效，但不会自动改写冻结清单；
因此同一历史窗口重新调参、改腿序或更换候选代码后，即使回测认证重新通过，也会先被实盘
买入门禁阻断，直到人工明确发布新版本并提交冻结清单。

发布新版本的固定顺序：

```text
1. 完成训练/测试/样本外、成交、回撤和容量复核
2. python research/certify_strict_asof_portfolio.py
3. python research/freeze_current_strategy_release.py \
     --release-id <唯一版本号> \
     --change-reason <至少8个字符的发布原因> \
     --oos-start-date <晚于研究截止日的YYYYMMDD> \
     --baseline-commit <策略行为基线提交> \
     --replace
4. 运行全量测试并提交认证文件、冻结清单和代码
```

`oos_start_date`之后的结果只进入滚动真实成交报告，不得用于回填、改写本次冻结清单；
如果根据这些新结果调参，必须产生新的`release_id`和新的样本外起点。

### 真实容量与TCA监控

收盘流水线先重建`reports/execution_tracking/trade_completion_summary.csv`，再运行：

```text
python scripts/report_rolling_live_performance.py
```

报告的“真实执行容量与TCA”只使用开仓前已冻结的`LIVE_FROZEN`计划。上线前历史交易的
目标数量由真实持仓反推，统一标为`BACKFILLED`，只能用于收益和成交审计，不能证明容量。
容量状态使用以下数据：

```text
真实冻结计划数
买入98%以上完成率
平均及P10买入完成率
退出完整率和隔夜残量
开盘/收盘基准覆盖率
买入、卖出和总滑点均值/P90
超过计划数量的异常成交
```

当前`capacity_review.enforce_live_gate=false`，容量状态只监控、不阻断实盘下单；达到样本门槛
也只是允许进入人工容量复核，必须确认报告为`PASS`后才可称为容量认证通过。

### 事务型执行事件镜像

执行审计继续以`positions.json`和`reports/execution_tracking/*.csv`为权威口径，同时把以下事件
镜像到`data/state/execution_events.sqlite3`：

```text
PLAN：开仓前冻结计划及状态修订
BUY：每一笔买入委托/成交片段及后续修订
SELL：每一笔卖出委托/成交片段及后续修订
```

SQLite使用WAL、`synchronous=FULL`和逐事件事务。同一事件相同内容重复写入保持幂等；成交数量、
价格或状态发生变化时追加revision，旧版本不覆盖。镜像延迟初始化，daemon中的记录调用已有异常
隔离：SQLite异常只告警，不改变下单、撤单、持仓回写或平仓结果。

以下命令会从现有CSV幂等重建镜像并写出完整性报告：

```text
python scripts/update_execution_completion.py --rebuild-only
```

应看到`integrity_check=ok`、`mirror_complete=true`、`missing_event_uids=[]`。账本允许保留已从当前
CSV视图移出的旧事件，因此`retained_history_head_count>0`不属于错误。

---

## 一、当前策略状态

当前组合以方案甲为基础，A 主池封单比例 0.1%～1%（E 于 2026-12-18 删除）。
方案甲使用 60 日影子净值均线、滞后 6 个交易日判定。明确判为停手时 ACE 基础目标降至 20%，
判定缺失、过期或无效时阻断 ACE 新买入。具体规则见[方案甲](equity_curve_stop.md)。
旧证书 `acde_plan_jia_stop_gate_20260919` 只锁定方案甲 v1 的历史回归口径。

V16历史标识：

```text
acde_c_third_branch_t2_22695_20260902_v16
```

历史操作台和报告文件名继续保留`a_strict_plus_c_hold3`前缀，以兼容既有账本读取；
策略身份以配置中的`strategy_label`和C的`release_id`为准，不能依据文件名前缀判断版本。

策略组成：

1. A 严格主策略优先。
2. B 已于 2026-07-22 删除，不再参与候选、买入或自动卖出。
3. A 无候选时直接检查 C。
4. C正式版本为`C_THIRD_BRANCH_T2_20260902_V16`，按三类逻辑分支任一命中：
   - 核心精修：`market_chain_count_bucket=15_30`、`segment_limit_up_count_bucket=40_80`、`first_time_detail_bucket=1100_1330`、`board_type=multi_open`；
   - 强势龙头：`limit_up_count_bucket=50_80`、`market_leader_rank_bucket=rank_4_10`、`fd_ratio_bucket=0_1pct_0_3pct`。
   - 收益扩展：`limit_up_count_bucket=30_50`、`market_leader_rank_bucket=rank_4_10`、`fd_ratio_bucket=0_1pct_0_3pct`，并显式排除连板15～30只及成交额倍率2～3。
5. C 使用自己的风险过滤：`封单/流通市值偏高`、`LOSS_OVERLAY_WATCH`，以及按板高分档的炸板次数限制。
6. C第1/2分支为T+3收盘，第3分支为T+2收盘；计划单必须携带分支编号、退出规则和计划平仓日，执行层不得按C统一默认周期。
7. A、C 都无计划时 ACE 不开仓。L 可与 ACE 不同票并行，M 仅在 ACE 无计划且无持仓时允许开仓。
8. 旧仓未确认清空前仍占用对应资金，保留原平仓和对账路径。仅人工退出的历史 B 仓继续按原限制处理。

当前C规则发布状态：

```text
C_THIRD_BRANCH_T2_20260902_V16
effective_from=20260902
```

V16 历史记录（组合证书已作废，仅供审计）在固定 `20230901~20260831` 窗口中，第 3 分支独立实际成交 14 笔、胜率
78.57%、平均每笔5.89%、中位每笔2.95%、复利2.100817倍；C整体为75笔、
37.653391倍，固定`A>C>E>D`组合为184笔、22695.892245倍、最大回撤-19.88%。
以上数字不代表当前 ACE + M + L 的回测或实盘结果。

发布边界：

```text
排序仍为profit_source_score、turnover_rate降序；
退出按profile解析：第1/2分支T+3，第3分支T+2；
风险过滤必须先于最终选股并允许下一名递补；
更早6个月和发布后前向账本不反向改写本次24个月选择；
历史机械复利不代表未来收益或真实资金容量。
```

详细删除范围、持仓处理和部署检查见：

```text
docs/strategy_b_removal_20260722.md
```

---

## 二、不要每天改策略

每天观察的作用不是改策略，而是检查执行链路：

1. 今天有没有候选。
2. 核对候选所属策略，发现退役策略的候选时排查旧进程和缓存文件。
3. 是否被持仓、风险过滤、停手判定或同票限制拦截。
4. 是否生成计划委托。
5. 是否需要人工复核。
6. 是否存在无法成交、无法卖出、滑点异常等执行问题。

运行期间禁止因为某一天亏损或没候选就改参数。

正确节奏：

```text
发布一个固定策略版本
运行一个周期
记录执行结果
按方案甲复核节奏评估冻结的规则及组合
验证通过再发布新版本
```

---

## 三、后续你让我读文档时，我应该先问什么

以后你说“读取文档，告诉我下一步”时，我应该先确认以下问题：

1. 当前是否已经开始模拟盘或小资金实盘？
2. 如果开始了，已经运行了多少个交易日？
3. 最近一次策略发布验证是什么日期？
4. 当前任务是继续执行冻结版本，还是进行指定研究？
5. C 的涨停排队买不到、跌停排队卖不出是否仍然按保守口径生效？
6. 最近是否出现连续亏损、无法成交、跌停无法卖出、滑点异常？
7. 当前目标是：
   - 继续执行固定策略
   - 跑发布验证
   - 重新寻找最佳策略
   - 做成交真实性验证
   - 准备小资金人工确认

如果你没有给这些信息，我应该先问你当前实盘 / 模拟盘运行状态，而不是直接改策略。

---

## 四、固定操作流程

### 1. 每天收盘后的固定操作

只运行当前固定策略版本，不改参数：

```bash
cd /Users/user/Desktop/A_System
.venv/bin/python -B scripts/run_paper_ab_filtered_daily_ops.py --top-n 10
```

看输出：

```text
reports/paper_trade/ab_filtered_daily_ops/
```

重点检查：

1. `checklist.csv`
2. `selected.csv`
3. `planned_orders.csv`
4. `manual_review.csv`
5. `c_rejected_by_filter.csv`
6. `execution_reference.csv`

判断规则：

```text
NO_SELECTED
    今天没有模拟买入计划。

REVIEW_REQUIRED_PLAN_ONLY
    有候选，但必须人工复核。
    只能进入模拟观察，不允许实盘。

C_SELECTED_HIT_RISK_REJECT_RULES
    C 有候选但被风险过滤拦截。
    不找替代标的。

HISTORICAL_SIM_FILLED
    只代表历史复盘里可形成闭环，不代表现实一定成交。
```

### 2. ACE 研究回放和历史审计

旧A+B验证器只保留为失效保护，运行时应明确拒绝：

```bash
cd /Users/user/Desktop/A_System
.venv/bin/python -B research/run_strategy_release_validation.py
```

复核 ACE 研究窗口的真实开仓日回放时，在隔离目录执行以下命令。

```bash
# 在隔离副本的项目根目录运行
python3 -B research/certify_strict_asof_portfolio.py
```

历史旧证书记录 A 独立 82 笔、94.3984428272 倍，E 独立 74 笔、11.7037898965 倍，
当时 A>C 依赖下 C 独立 54 笔、23.3966883341 倍。含 D 的旧组合共 143 笔、
2280.9020459698 倍，分腿 A53/C45/E35/D10。这些数字仅供追溯，不得作为现行回放通过条件。
ACE 回放只能核对其自身窗口及规则。整账户还需分别复核 M、L 及其资金占用，研究证书不能代替执行风控。

### 3. 什么时候重新找最新策略

只有以下情况才建议重新寻找最佳策略：

1. 到达方案甲规定的复核节点，或用户另有明确的研究任务。
2. 发布验证失败。
3. 样本外窗口明显衰减。
4. 最大回撤超过配置阈值。
5. 连续亏损超过可接受范围。
6. 市场制度或数据口径发生明显变化。
7. 成交真实性验证显示当前策略无法买入或无法卖出。

不因为单日亏损、单日无候选、单日错过上涨而改策略。

---

## 五、旧A+B验证阈值（仅历史兼容）

配置位置：

```text
config/strategy_config.json
```

字段：

```text
strategy_release_validation.gates
```

以下字段只属于已停用的A+B验证器，不能用来判断当前C版本：

| 指标 | 阈值 |
|---|---:|
| 最低资金倍数 | >= 1.05 |
| 最低胜率 | >= 60% |
| 最大回撤绝对值 | <= 12% |
| 最大单笔亏损绝对值 | <= 8% |
| 最少成交笔数 | >= 5 |
| 跌停阻塞卖出次数 | = 0 |

这些阈值不是收益承诺，也不是当前C双复利门槛。

---

## 六、历史 C 分支发布记录（不代表现行组合已通过认证）

2026-09-02 归档状态如下。

```text
C_THIRD_BRANCH_T2_20260902_V16_RULE_LANDED
STRICT_ASOF_REPLAY_PASSED
LOCKED_OOS_AND_CAPACITY_PENDING
```

旧A+B窗口结果继续归档，不得显示为当前PASS。当前C规则已进入正式配置和候选流水线，
最近三年真实action_date重放及31项认证检查通过；冻结版本从2026-09-02起积累前向样本外。全局自动BUY是否开放仍由
冻结清单、真实容量、模拟/小资金验证和执行风控单独决定，本次C规则替换不修改这些开关。

---

## 七、实盘前必须补齐的验证

当前还缺：

1. 涨停排队能否买入验证：当前 C 使用日线保守口径，T+1 开盘涨停直接视为买不到。
2. 跌停排队能否卖出验证：当前 C 使用日线保守口径，卖出日跌停视为排队卖不出并顺延。
3. 集合竞价成交验证。
4. 盘口五档买入卖出滑点验证。
5. 分钟 K 路径验证：C 当前不强制，但有数据后可作为更高精度复核。
6. 小资金人工确认交易验证。
7. 连续运行日志复盘。

在这些完成前，不得因为历史复利提高而自动扩大资金。进入小资金人工确认阶段前，
必须单独复核当前部署开关、冻结清单、账户和风控，且所有订单继续经过
`LiveOrderGateway`；本次C规则替换不修改任何交易开关。

---

## 八、以后让我继续时的判断规则

如果你说：

```text
按照文档继续下一步
```

我应该按下面顺序判断：

1. 先读取 `docs/strategy_release_playbook.md`。
2. 问你当前已经模拟 / 小资金运行多久。
3. 在隔离目录核对 ACE 逐笔计划和组合回放，整账户另核对 M、L 的同日资金占用。
4. 严格重放通过后，下一步是积累冻结版本前向账本并复核真实成交、容量和滑点。
5. 如果严格认证失败，先定位数据、代码或输入清单漂移，不直接放宽门槛。
6. 按既定复核周期评估结果，研究或复核不能自动切换实盘版本。
7. 如果只是单日观察异常，不直接改策略，先归类是数据问题、成交问题、风控问题还是策略衰减。

---

## 九、常用命令汇总

ACE 研究窗口严格回放（在隔离目录执行）：

```bash
# 在隔离副本的项目根目录运行
python3 -B research/certify_strict_asof_portfolio.py
```

旧A+B验证器失效保护：

```bash
cd /Users/user/Desktop/A_System
.venv/bin/python -B research/run_strategy_release_validation.py
```

单日 A/C filtered 操作台：

```bash
cd /Users/user/Desktop/A_System
.venv/bin/python -B scripts/run_paper_ab_filtered_daily_ops.py --top-n 10
```

旧 B 历史窗口回放（当前配置应拒绝运行，只保留审计代码）：

```bash
cd /Users/user/Desktop/A_System
.venv/bin/python -B research/run_paper_ab_filtered_observation_window.py --recent-days 120 --end-date 20260518
```

B 历史风险过滤压力测试（研究归档，不属于当前发布）：

```bash
cd /Users/user/Desktop/A_System
.venv/bin/python -B research/stress_test_ab_filtered_b_residual_filters.py --recent-days 120 --end-date 20260518
```

---

## 十、文件职责

**当前 A/C 与 B 退役相关文件：**

| 文件 | 作用 |
|---|---|
| `config/strategy_config.json` | A/C当前参数、B退役墓碑、失效的旧发布标记 |
| `research/run_strategy_release_validation.py` | 旧A+B发布验证失效保护；当前仍应拒绝运行 |
| `research/certify_plan_jia_release.py` | 方案甲 v1 历史计划、停手门禁和精确现金账本回归 |
| `scripts/run_paper_ab_filtered_daily_ops.py` | A/C filtered 每日操作台 |
| `research/run_paper_ab_filtered_observation_window.py` | B历史回放代码；当前配置拒绝运行 |
| `research/stress_test_ab_filtered_b_residual_filters.py` | B历史研究归档，不属于当前执行链 |
| `research/refine_backup_strategy_c_sort_exit.py` | C 备用策略排序和卖出规则精修 |
| `docs/strategy_b_removal_20260722.md` | B删除范围、验证和部署记录 |
| `docs/strategy_c.md` | C三类逻辑分支、分支级T+2/T+3退出、指标与发布边界 |
| `reports/strategy_release/` | 发布验证报告 |
| `reports/paper_trade/ab_filtered_daily_ops/` | 每日模拟盘操作台输出 |
| `reports/paper_trade/ab_filtered/` | 删除B前的历史窗口回放和压力测试报告 |
| `reports/paper_trade/backup_strategy_c/` | C 历史搜索与精修报告 |

**组合与执行**

| 文件 | 作用 |
|---|---|
| `src/combined_live_engine.py` | 按 A>C 生成冻结计划，阻断旧仓占用时的新开仓 |
| `src/portfolio_ace_m.py` | 组合资金、A/L 同日分仓及停手和连亏降仓规则 |
| `src/ace_m_replay.py` | 合并 ACE、M、L 回放，核对资金占用 |
| `scripts/trading_daemon.py` | 守护进程入口 |
| `src/broker_adapter.py`、`src/qmt_adapter.py` | 券商订单和撤单接口 |

---

## 十一、风险说明

本文档中的任何 PASS 都不是盈利保证。

PASS 的含义只是：

```text
在当前本地数据、当前成交模型、当前阈值下，通过发布前检查。
```

仍可能存在：

1. 数据偏差。
2. 样本不足。
3. 盘口真实成交失败。
4. 滑点扩大。
5. 市场环境变化。
6. 策略衰减。
7. 过拟合风险。

因此实盘前必须先小资金、人工确认、逐步验证。
