# A、C、M、L 的盘后成交复核

## 使用边界

本次新增盘后统计和离线研究工具。内部下单程序、选股、开平仓时点、仓位、停手、撤单、价笼和资金保护均不变。运行原有生产盘后任务时，才会写出新的审计文件。没有额外的常驻进程、定时器、手机推送或交易接口调用。离线回放必须由研究端提供分钟资料和资金证据。

| 文件与入口 | 新增或调整 | 核对目的 |
|---|---|---|
| `research/causality/auction.py` 的 `match`、`minute_rows` 和 `AuctionReplay.fill`，`research/causality/audit.py` 的 `checked_replay` | 保留基准，增加可选参数 `conservative=True` 及逐片价格、触价、穿价证据。拒绝非法开盘数据。 | 检查分钟线内时序、排队和价格改善假设对策略回放的影响。 |
| `qmt_native_phase0/qn_review_evidence.py` 的 `disk_snapshot`、`observations`、`parse_intents`、`auction_review` | 从校验后的已提交快照提取计划、意图、成交和账户，匹配当时版本及资金。仅解析导出文本，不执行其中的 SQL。 | 验证计划、重复意图、账户混用、请求额、未成交与拒单分类。 |
| `qmt_native_phase0/qn_execution_review.py` 的 `review`、`trade_row`、`selection_review`、`by_version` | 使用生产策略名单、已有正式规则检查结果、同日同策略同标的意图和成交。分开记录买卖版本、冻结预算、股数、成交价和未匹配项。 | 区分选股、仓位、成交偏差，防止跨版本拿两端结果评价一个版本。 |
| 同文件的 `close_values`、`after_close`、`write_account`、`save_review` | 用日线收盘和净持仓重建各策略市值，另存核对表，保留原值和更正额。 | 原始持仓、总账、账户快照、资金分配和下一交易日决策不接受任何回写。 |
| `qmt_native_phase0/qmt_external_checks.py` 的 `run`、`execution_review`、`_log_health` | 原正式对账结束后增加只读复核。原有健康日志原样提取为函数。复核失败单独留痕，`--no-push` 跳过新增例行写入。 | 沿用原盘后流程，避免重复跑影子账，不影响原日报及推送。 |
| `research/execution_review.py` 的 `align`、`auction`、`dual_match`、`export_tables`、`main` | 离线全外连接、同预算两情景、量价分解、中文明细导出。 | 重放时所有盘前申报先冻结，同日多策略分别扣除已确认金额。 |
| `tests/golden/project_metrics.py` 的 `import_edges` 和 `tests/golden/expected/production_modules.txt` | 补上虚拟机目录包内绝对导入识别，登记两个外部模块。 | 保持生产边界检查，不删除原有检查或修改历史收益标准。 |
| `tests/test_execution_review.py`、`tests/test_research_causality.py` | 新增合成快照完整性、委托、资金、收盘、版本、分片、异常隔离及双模型测试。 | 不连接真实交易终端。 |
| `reports/current_portfolio_alignment/return_first_live_certification.json` | 由正式认证脚本重建。 | 只证明证书定义的历史规则与对齐范围。 |

## 原始记录与复核结果

* 生产端使用现有的磁盘快照指针，离线端按北京时间读取镜像日志。要求截止日 15:05 之后有提交标志，检查清单、文件散列、长度、业务日期。缺当日记录不能用未来快照代替。读取盘前资金只接受第一笔申请时或之前的记录。已提交版本按同日委托创建前的最后证据归属，属于日志推断，不能当作券商认证版本。
* 交易意图按唯一 ID 读取一次，买卖按实际成交金额和股数分组核对。冻结目标仅认 `LIVE_FROZEN`，回填目标不参与达成率。股数差按实买股数减冻结目标股数，金额完成率按实买额除冻结目标金额。分版本加权完成率按合计金额相除。未平仓不填卖出收益，未知或跨版本单独列出。
* 复用正式选股检查的实际生效日和差异类别。没有跑完标为未覆盖。原正式检查不逐日认定 M 漏买。离线完整订单集才会单列所有只在回放出现的标的，时间错位、旧仓占款和版本差异均可能造成这种现象。
* 竞价申请合计按 09:15 至 09:25 前买入意图的限价乘股数汇总，含旧策略占款。历史资金日志取整到元，留出半元误差并另报资金缓冲。撤单、拒单可能使各笔冻结不同时发生，申请合计无法替代券商实际冻结流水。只留错误码或分类，不复制私密请求信息。
* 分策略市值校正需要有效收盘、逐笔净股数、持仓数、终态、账户总资产减可用现金同时成立，允许分位舍入误差。存在其他仓位、部分卖出未闭合、缺行情或无法对齐时保留原值并标明原因。金额使用当日实际交易价格，无长期收益用途。

生产盘后结果保存在 `reports/qmt_native/execution_review/execution_review_YYYYMMDD.json`，最新状态在同目录 `execution_review_latest.json`。异常时最新状态标记 ERROR，历史成功归档保留。核对表位于 `data/live_trades/account_daily_verified.csv`。消费时先核对最新状态和业务日期。历史日志元数据缓存位于外部检查运行目录，文件有变化即重读，当天快照始终重新取证。

## 离线复现

在已测试的导出副本内运行，替换路径为本机研究资料路径。同步项目只作输入，输出放在其外。

```sh
python -m research.execution_review --day 20261215 --root "$SOURCE" --out "$OUTPUT" \
  --bars "$BARS" --funds "$FUNDS" --orders "$ORDERS"
```

* `--orders` 可选。UTF-8 CSV 需要 action_date、leg、code、qty、gross、budget 六列，同一回放版本每个键仅一条。输入应包含未成交计划。数量和金额须同时为零或同时为正。
* `--bars` 可重复。JSON 的键为“日期|股票代码”，值含 signal、base、up、prev_close、prev_amt、op、m。盘前参考日期必须早于开仓日期。m 按 09:31 至 10:31 存开高低收、股数和金额元。独立竞价使用 --opening-auctions 指定盘后核验的 opening_auctions_YYYYMMDD.json，可重复传入。此时忽略 09:30 行。如使用旧格式的 09:30 行，必须在该票的外层标明 first_row_phase 为 09:25 且该行仅含竞价成交。没有独立证据则不作同日估算。详见 [多行情源复核](market_review.md)。冲突和不合法的行情会报错。
* `--funds` 可选。按 YYYYMMDD 存当日盘前 available 和 asset，必须与当天冻结预算配套。缺少时尝试盘前日志。缺依据、旧策略占款或同日还有未闭合开仓路径时不做同预算撮合。未提供分钟资料时只做账本核对。
* 复核输出保留全部原始精度的 JSON 和便于复查的 CSV。导出不含账户、意图 ID、密码或原始错误请求。计划股数和按开盘价估算的股数含义不同。

## 如何读回放

基准延续原先的分钟逻辑。保守情景不默认同价排队成交，首片阶梯挂单只看中间三个完整分钟，连续竞价要求价格严格穿过限价并具备相应成交量，按委托限价计价。其他分片使用原窗口并加穿价条件。两者均无法还原逐秒卖一、排队顺序、委托网络、临时废单及撤单时刻。压力情景是敏感性检验，不能当成严格下界。完整组合回放允许后续交易路径改变，逐笔同预算对照固定历史预算，两者分开展示。

闭合交易的毛差额按三个部分核对。股数影响等于股数差乘以参考卖价与模拟买入均价之差。买入影响等于实际股数乘以模拟与真实买入均价之差。卖出影响等于实际卖出额减去参考卖价对应的金额。三者相加必须等于实际毛盈亏减模拟毛盈亏。该分解隔离执行质量，未扣费用。不得与扣费滚动组合收益相加或拼接。

```sh
python -m pytest -q -p no:cacheprovider tests
python tests/golden/project_metrics.py
python research/certify_plan_jia_release.py
python tests/golden/golden_master.py check
```
