# 四策略滚动验证与复现实验

## 两种用途

日报的原 A、C 因子线、连续月数及中级警告保留。新对照对完整信号日应用质量过滤和入围条件，A 只在当天主池空时补位，C 按各分支对应的 T+2 或 T+3 计量。每月匹配组对同持有期未匹配组的前复权毛收益差按命中数加权，滚动期内各有效月等权。缺双端报价的股票不计算，缺整日文件、重复、缺复权等错误使检查失败并报警。样本不足时显示最近可判月或样本不足。两个月触线单列临时复核，不参与交易决策。条件池对照包含不一定能成交的标的，不能当作可交易收益。

用 `python -m research.ace_m_l_benchmark.profile_lines` 在冻结数据副本核对新线，按截至 2026-07 的各月末已到期标签独立计算。旧线沿用原来的等值条件和固定 T+2。生产链历史日报对照按各自日期截断收益，禁止借用最后一天的因子数值。

离线实验只消费已经按原规则生成的回放档案。它检验时间切分和复算一致性，无法替代对上游候选、可成交性、历史数据修订与参数选择过程的审计。历史反复用于选参，仍有过拟合风险。参数、成本必须先登记，程序不会自行更换资金、重算交易成本、优化参数或部署。

## 登记资料

- `calendar.csv` 含 cal_date 和 is_open，单一交易所日历，0 或 1，覆盖期初前一交易日到截止日。全部日期用 YYYYMMDD。
- `trades.csv` 每次开仓按股票合并。leg 取 A、C、M、L，另有 action_date、exit_date、ts_code、ret、weight。收益已扣费，仓位与收益用小数。日线 group 取 ACML 或独立的 A、C、M、L，分钟只用 ACML。只有已平仓流水时 opened 仅表示输入中的开仓记录，未结算头寸以每日盯市净值为准。
- `nav.csv` 含 day 和分钟组合 nav，或日线 A、C、M、L、ACML。包含期初前一交易日，逐交易日收盘盯市，保留跨期持仓。
- `factors.csv` 每腿每天一条配对对照，含 leg、factor、action_date、exit_date、hit、control。每腿预先固定一个定义，收益口径相同，exit_date 取双方最后结算日，无对手时留空该日记录。可附 signal_date，须早于 action_date。对照收益差单独报告。上游应冻结配对选择，不可用未来收益挑对照。
- `parameters.json` 是脱敏参数快照或包含完整参数摘要的来源清单。登记保存各文件内容指纹，源文件自行留档。不要传账户、密钥或凭据。

示例 plan.json 的 source_commit 须替换为实际回放提交全长，来源未知的四个日期明确填 null。first_validation 要晚于选股和门槛冻结。dataset_as_of 是归档实际可用数据上限，end 是本次评估上限。

```json
{
  "start":"20210801", "end":"20260731", "dataset_as_of":"20261215",
  "model":"minute", "capital":178029.32, "seed":763201,
  "hypothesis":"检验固定规则各腿近一年相对前三年的变化",
  "costs":"按归档已扣佣金、最低佣金、印花税、过户费、滑点，费率随参数留存",
  "source_commit":"508bdf39d26d40499476dc187f366f18ad18badf",
  "prior_use":"历史已经参与参数研究",
  "rules_frozen":null, "thresholds_frozen":null, "first_validation":null, "live_since":null
}
```

在独立开发副本使用 Python 3.10 及以上。目录放在项目外，登记前不得存在。先登记并审阅，再分别执行 run、verify。

```bash
base="$HOME/A_System_复核/冻结输入"
args=(--directory "$HOME/A_System_复核/本次验证" --plan "$base/plan.json"
      --nav "$base/nav.csv" --trades "$base/trades.csv" --calendar "$base/calendar.csv"
      --parameters "$base/parameters.json" --factors "$base/factors.csv")
python -m research.forward_experiment register "${args[@]}"
python -m research.forward_experiment run "${args[@]}"
python -m research.forward_experiment verify "${args[@]}"
python -m research.forward_experiment compare "$HOME/A_System_复核/上次验证" "$HOME/A_System_复核/本次验证"
```

registered.json 固定来源版本、分析代码与运行环境、方案和输入摘要。results.json 最后写入，核验时独立重算三个表的全部字节。compare 列出登记与输出差异，不能证明来源文件真实或不存在未来信息。

- folds.csv 每次看过去 36 个月，随后 3 个月不重叠验证，末尾不足一季标 partial。训练只见切分日前已退出记录，purged 是跨界排除数，pending 是该期未成熟标签数。空样本不填零收益。
- summary.csv 连续全期和验证段分别算复利倍数与最大回撤，跨季交易按完整连续区间重新统计。单腿在组合内只报逐笔表现，避免把单腿全仓连乘当作组合贡献。最长未盈利序列含零收益。
- decay.csv 近 12 个月对前 36 个月的均值差，按开仓月独立整组有放回抽取 15000 次。任一侧少于 30 笔或 6 个有效月只作描述。lower、upper 为 95% 区间，lower4、upper4 对同一口径四腿作 Bonferroni 调整。未覆盖其他实验与历史选参次数，也未消除跨月相关性。
