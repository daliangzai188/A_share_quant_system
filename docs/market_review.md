# 多行情源复核

六项检查只读正式交易输入。盘后比较的对象是候选，成交、风险门禁、现金和旧仓还会影响最终下单。复核副本没有放行、覆盖或修正正式计划的权限。

| 项目 | 文件与入口 | 新增或替换的行为 |
|---|---|---|
| 股票基础资料 | `qmt_native_phase0/qn_market_review.py` 的 `refresh`，`src/market_data_quality.py` 的 `listing_review` | 用 Tushare 上市清单对照本地资料、日线、上榜股票和名称历史。另存核验副本并对照 M、L 原名单和复算名单。缺行、冲突和未来上市单列待核。禁止用首条日线猜上市日。 |
| 候选比较 | `qn_market_review.py` 的 `acm`、`l_checks`、`notice` 和同目录 `qn_market_replay.py` 的 `ac`、`m`、`l`、`board_gap` | 共用本地日线和每日基本指标，替换 QMT 已提交快照和 Tushare 的涨停池，在临时目录复算 A、C、A 优先的首选和 M。L 比较东财与 Tushare 的榜单、席位及排序。字段不同、首选不同、递补不同和缺源分别记录。 |
| 盘中行情 | `src/daemon/quote_watch.py` 的 `_targets`、`_watch_status`、`quote_watch_tick` | 替换仅用最新一只决定恢复的判断。沪深主板、创业板、科创板、北交所各两只参考股，另含本地持仓及早盘计划。仍每分钟一次批量读取。逐只持续两次超 120 秒、时间未知或停牌会提示。当前范围连续两次全部在 30 秒以内才报恢复，已退出范围单列。 |
| 独立竞价 | `qn_market_review.py` 的 `auctions`、`src/market_data_quality.py` 的 `opening_bar`、`research/causality/auction.py` 的 `minute_rows`、`research/execution_review.py` 的 `merge_opening`、`dual_match` | 替换默认把 09:30 整行当竞价的处理。独立竞价须核对日期、代码、阶段、价格、股数、金额及日线。缺证据时，同日共用预算的组不估算。 |
| 北交所历史边界 | `src/market_data_quality.py` 的 `market_scope`、`research/causality/signals.py` 的 `ListedBars.day` 和 `scan` | 复核及研究中的 L 历史和市场均值按当时上市日期隔离，区分早于上市和上市日未知。未删原始行情，未改正式 L 或既有缓存、影子账。 |
| 输入版本 | `qn_market_review.py` 的 `Inputs`、`snapshot`、`after_close`，`src/market_data_quality.py` 的 `unique_day`、`prices`、`pool` | 校验交易日、唯一键、非有限值、价格区间、涨停时间和量额。历史清单存在时校验行数、字节数和 SHA-256，清单缺失时标记并保留本次读到的摘要。完成前再读核验，中途变化不出一致结论。 |

## 接入和数据口径

`qmt_native_phase0/qmt_external_checks.py` 的 `run` 在既有盘后任务中调用 `market_review`。不新建定时器。跳过采集或关闭推送时不触发联网复核。复算改变首选或递补时才为此新增一项临时复核，复用原日报的单日推送标记。缺资料或子项报错写在同一份日报，不影响原有告警。

时间均为北京时间。收盘快照文件日期和行内日期必须相符，允许当日 15:05 起到次日 09:15 前保存的快照。样本仅能说明对应批次的复算结果。两套涨停池共用一份日线，不能据此断言盘中报价或日线有两份独立证据。北交所成交口径和量额均价异常只列待核。沪市龙虎榜成交额差在 50 元以内且东财为整百元时单列可能舍入，照常比较候选。

[Tushare 日线](https://tushare.pro/document/2?doc_id=27) 的量为手，金额为千元，比较时换算成股和元。收盘与竞价比较使用不复权交易价，复权因子单独检查。[上市资料](https://tushare.pro/document/2?doc_id=25) 按上市日核验。[独立开盘集合竞价](https://tushare.pro/document/2?doc_id=353) 的成交量为股，金额为元，要求对应权限。接口预计 20:00 更新。该接口不可用或尚未更新时，尝试研究使用的 stk_auction，仍未取到时标待核，下次原盘后任务对缺失的上一交易日另取一次。两种接口不混行。只有 stk_auction 的整元金额允许按历史精度检查（最多 0.5 元或金额的百万分之五，取较大值，价格偏差上限 0.000101 元且隐含成交均价偏差小于半分），保留原价、原额和金额差。回放用已核对的开盘价和原始股数。晚到数据只用于事后检查。

`reports/qmt_native/market_review/` 独立保存当日上市清单、有效竞价快照、核验明细、最新报告和按摘要保留的历史版本。当天是否核验成功以 `market_review_YYYYMMDD.json` 中的 `pending`、`changes` 和覆盖数为准，单独看到文件不能说明数据齐全。首次观测时间不代表提供方首次发布时间。上述数据不进 Git。

## 离线验证

在开发副本用项目虚拟环境执行。无需打开客户端或连接券商。

```sh
python -m pytest -q tests/test_market_review.py tests/test_quote_watch.py tests/test_research_causality.py tests/test_execution_review.py tests/test_external_daily_report_encoding.py tests/test_ace_m_l_review_monitoring.py tests/test_production_modules.py
```

核对错日、冲突重复、资料不全、首选及递补变化、零量、竞价混合、行情局部恢复、归档跨零点和核对中改版。生产清单只增加上述三个新模块。发布前另运行方案甲认证、全量测试及原生产链逐字节对照。盘中监测改动要到后续 QMT 换版才会进入运行中的内置程序。
