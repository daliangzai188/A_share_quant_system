# 成交证据核验

只用于盘后研究。所有输入来自本机，输出到新的独立目录。没有定时任务、行情下载、券商连接或发单入口。核对一次只用一个账户和同一区间，金额为元、数量为股、时间为北京时间。

## 运行

在项目根目录运行。将路径换成本机冻结输入，不要把个人数据提交到 Git。

```sh
python -m research.fill_audit --orders /path/委托核对.csv \
  --bars /path/分钟.json --out /path/新报告目录
```

- 最小输入为 research.execution_review 导出的委托核对表和分钟 JSON。日期、申请时间、策略、代码、方向组成匹配键。发现重复会停止，避免误合并同秒委托。
- 分钟表按 YYYYMMDD|证券代码 分组。每组的 m 以 HH:MM 为键，值为开、高、低、收、股数、元的数组。09:31 行表示开市第一分钟。09:30 行仅提供开盘价参考，不能据此确认竞价量。auction 为独立竞价的价格、股数、金额数组，或含 trade_date、ts_code、source、phase、price、shares、yuan 的完整对象。可用 --auction 加入独立空缺记录数组，每行含 trade_date、ts_code、price、vol、amount。禁止覆盖已存在记录。
- --mirror 接收另一份委托核对表或旧的委托逐条表，按字段名逐条核验。--trades 复核逐笔对账表的总股数和买卖均价。委托未终结或跨日拆分无法一一关联时，逐笔核验会停止。单独核验委托时，未知组的总量和金额留空。
- --history 读取历史回放逐日行情，键名同上，必须另有早于行动日的 signal 和开盘价 op。auction 使用完整对象。按原始竞价与 09:31 到 10:31 分钟两项逐单核对，有日总量时另核对 dayvol 和 dayamt。单价佐证和多价混合均不算独立竞价。
- 可重复提供 --ticks 指向含 YYYYMMDD/股票代码.csv.gz 的导出目录，同时用 --pairs 指定按日期、接口名、股票代码嵌套的 stk_auction 与 stk_auction_o 行。用 09:25 至 09:30 前最后一份有成交的快照核对独立量价，另查 09:30:10 和 14:55:02 附近的盘口。快照样本存在选样偏差，不外推成交概率。

## 读报告

先看核验摘要和分阶段误差，再按股票日汇总核对。成交股数和成交额仅使用委托终态，部分成交后撤单计已成交部分。重试次数不能当作独立交易数。委托逐条核验里的原估成交和复核估计均为行情假设，多算指假设成交而回报零成交，漏算指反向情形。待核验不进分母。平仓估价比较单列首价、均价和收盘价偏差。仅靠分钟数据无法证明队列位置、柜台拒单原因或委托存续的秒级顺序。

没有通道信息时，盘前卖单按项目止盈单归类。旧预挂、未覆盖时间段、缺证或非法分钟留待核验。补仓申报价与最高成交价推算的价格范围只做事后核对，不能作为实时交易信号。实际委托核对保留原观察窗口，单独的历史压力回放才排除首片边界。

## 历史回放接口

research.causality.auction 的 match 新增可选 policy，AuctionReplay 实例也可设置 evidence_policy。默认值为 None，沿用原研究结果。显式传入 research.fill_audit.windows.EvidencePolicy() 才开启申报价核对、严格穿价、买入限价内分钟均价和阶梯首片边界剔除。四个字段 check_price、through、use_vwap、inner 可分开做敏感性分析，不与旧 conservative 情景混用。尾盘由 windows.tail 按已有跌停价、分钟容量和交接时间估算。交易结果必须沿资金路径重放，不能将同一组成交结果直接替换到不同仓位路径。

```sh
python -m pytest -q tests/test_fill_audit.py tests/test_research_causality.py tests/test_execution_review.py tests/test_execution_data_quality.py
```

研究快照、账户导出、五年组合回放调用脚本和各情景结果留在本机。该工具不修改信号、仓位、交易时点、默认研究参数或实盘代码。
