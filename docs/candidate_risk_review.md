# 候选公告风险复核

## 盘前没核完时持续重试并提醒（2026-12-23）

原来盘前每只票最多取证 3 次，公告网站在 08:33~08:36 左右短暂打不开，后面到 09:12 都不再试，当天这只票就不开仓，早盘通知看起来还像本来就没有计划。

| 情况 | 现在的做法 |
|---|---|
| 盘前整票没有凭据（索引、整轮取证失败） | 不受 3 次限制，每隔至少 90 秒重试，直到 09:12。加试只查没核成的票，已核成的沿用本时段结果 |
| 有凭据，只是正文或附件待核 | 不变，最多 3 次，照常可以开仓 |
| 09:00 还有会开仓的票没核完 | 推送“⚠️ 公告还没核完，今天可能不开仓”，写明股票和原因 |
| 之后核完 | 推送“✅ 候选公告已核完”，写明按计划执行还是核出风险 |
| 09:12 仍没核完，或核验当天没有运行 | 推送“⛔ 公告没核完，今天不开仓”。卖出不受影响 |
| 被红色排除，但公司之后又有结案、处罚决定、更正、撤销风险警示、重整完毕等公告 | 收盘后推送一次“可能已解除”。由 Claude 核对原件并登记，次日盘前生效；不核对就继续不开仓 |

M 递补票、ACE 已有计划时的 M 都不提醒。每种提醒一天一次，推送失败下一分钟再试，记录在当日目录的 `unfinished_alert.json`、`cleared_hint.json`。
08:50 早盘通知遇到没核完，标题写“候选公告还没核完，核完才开仓”。实现在 `qn_candidate_review.py` 的 `unfinished`、`run`、`alert_unfinished`、
`cleared_hints`、`alert_cleared`、`tick`，测试为 `tests/test_candidate_unfinished.py`。

登记解除依据：在 `candidate_verified_disclosures.json` 加一条，写原公告和解除公告的编号、日期、标题、正文摘要和判断依据，只登记核对过原件的事实，
经测试和用户说“提交”后发布。发布后转发程序下一轮核验自动读到，不用重启；文件不完整时沿用上一份有效登记，不会误放行。

## 逐笔对账（2026-12-23）

`src/live_alignment.py` 的 `candidate_red_codes` 读每个信号日的 `latest.json`，只认盘前凭据。ACE 首选判红时当天 A、C 都不再当成该开的单，
后面的资金占用也按没开仓重放；M、L 跳过判红股票不报错；实盘真买了判红股票会报。没核完不算排除，漏单照常报。凭据损坏时报“没有被检查”。
影子账、停手判定和三级警告的回放不含这层排除。

## 单轮取证提速与长年审报告补查

沿用收盘、夜间和盘前复核。候选、风险排除与解除、交易规则和重试安排不变。没有新增常驻线程或定时任务。旧版的完成标记不能跳过本版核验。

| 文件和方法 | 改动与限制 |
|---|---|
| `qn_candidate_review.collect`、`qn_candidate_evidence.inspect_candidate` 和 `filings` | 同一只股票的公告索引与基础数据同步取证。公开源用单独的无凭据会话。逐股处理，两路都结束后才汇总。保留每个来源的请求间隔、原时限和异常记录。 |
| `qn_candidate_evidence.ReviewSource.tushare` | 同一轮中，只有交易所、日期范围和请求字段等参数完全相同、逐日完整且信号日开市的日历可复用。缺日、重复、失败和跨轮重新查。 |
| `qn_candidate_documents.DocumentBatch.remember/reject/parsed_pdf`、`qn_candidate_pdf.read_pdf` | 成功重新下载后校验原件身份、时点、地址和文件摘要。仅在同批完整单份 PDF 与上次逐字节相同且解析记录校验通过时省掉重复解析。正文拼接、节选和多附件均不适用。每次重新计算风险。原有临时中断的处理规则不变。 |
| `ReviewSource._identify_audit`、`_audit_match`、`qn_candidate_pdf.extract/worker` | 正常全文处理仍限 60 页。仅对原来超限、身份核实且有同期标准无保留意见的独立年审报告补查。网页超过 8 页，单一附件 61 至 400 页，剩余至少 12 秒时，最多读前 12 页，仍限 6 MB 和 8 秒隔离解析。比较文号、主体、期间、意见段和签署年份。 |

补查摘要写在个股报告的 `audit_sections`。即便意见段一致，`complete` 仍为 `false`，保留全部原始待核原因。节选不进入完整原件缓存，也不能用来解除风险或证明全文安全。签署年份异常需要再查原件。

在隔离副本运行以下检查。新增的 `tests/test_candidate_review_speed.py` 覆盖两路同时取证、失败和超时、日历完整性、附件冲突及长年审节选边界。历史复核应固定输入资料，分别比对原始归档和补齐正文的归档。断网或超时模拟不能代替真实来源的可靠性验证。

```sh
python -m pytest -q -p no:cacheprovider tests/test_candidate_review_speed.py
python research/certify_plan_jia_release.py
python -m pytest -q -p no:cacheprovider tests
python tests/golden/golden_master.py check
```

## 同批原件复核与夜间新增公告

原来的收盘、夜间、08:32 盘前核验及重试照常执行。改动只在外部转发程序，沿用既有轮询。北京时间 08:15 开始，计划买入日的空闲夜间轮询按候选去重，补查信号日 21:00 后至查阅时已经公开的相关公告。覆盖跨周末披露及已验证的北交所旧代码。每只候选最多补查一次，每轮网络预算 90 秒、单股 30 秒，08:27 起不再启动补取。取证失败仍由盘前核验按当时的索引处理。没有额外推送、定时器、开仓凭据或独立的交易线程。

| 文件和方法 | 变动及核对方式 |
|---|---|
| qn_candidate_review.py 的 run、collect、prefetch、overnight | 增加按信号日和操作日切换的内存批次。升级核验版本，旧完成标记不能跳过新检查。预取不写结论，正式盘前报告的 overnight 记录尝试、补取编号和失败。 |
| qn_candidate_documents.py 的 DocumentBatch、issuer | 新增原件管理。每批最多 256 件、400 万字符，换批不沿用，重启失效。每份原文核对证券代码和别名、公告编号、落款、标题、索引与展示时间、原文及附件摘要。可靠发布时间缺失、同号冲突、摘要不符或资料尚未公开均不得复用。 |
| qn_c_risk_evidence.py 的 Source.fetch、interrupted 和 qn_candidate_pdf.py 的 read_pdf | 区分连接中断、超时和指定临时 HTTP 错误。禁止将权限、限流、TLS 验证、解析或身份错误当作临时断网。 |
| qn_candidate_evidence.py 的 ReviewSource.body、evidence_text、filings、inspect_candidate | 仍先查当前公告与附件。仅当两路均临时中断或取件前本轮预算已用尽，且当前索引与较早核实的同批原件一致才可复用。已收到冲突或不完整响应不得用随后的超时覆盖。重新计算本轮风险，保留重试。报告的 reused_documents 记录首次核验时间、摘要和故障类别，不写正文。 |
| tests/test_candidate_documents.py 和 tests/golden/expected/production_modules.txt | 增加模拟时钟、传输和原件冲突测试，生产模块清单仅增原件管理模块。未删除过滤条件或交易逻辑。 |

在隔离副本执行以下命令。正式认证只覆盖证书列出的组合规则。全量验证和生产链对照在副本提交后执行。

```sh
python -m pytest -q -p no:cacheprovider tests/test_candidate* tests/test_c_risk* tests/test_production_modules.py
python research/certify_plan_jia_release.py
sh tools/verify_dev_copy.sh .
```

历史验证需把冻结原档和补齐正文的资料分开比较。每组分别检查临时中断前后逐股准入、委托、逐笔和净值，不能把新增资料导致的分歧当作执行偏差。文字归档模拟不覆盖 Windows 实际网络、PDF 获取时延或未来成交。下次正式换版重载外部转发程序后，再由值守核对真实的补查与正式盘前报告。

## 新版候选准入

在 A、C、M、L 原始候选生成后，同股一次取证，确认红色即从本批可开仓名单排除。保留原始候选文件、排序和证据，以便更正和审计。橙色、黄色只作内部记录，不改变目标仓位。原有 C 公告核验、市场状态、持仓互斥、交易时段等条件仍分别生效。该检查不处置旧仓，不拦截卖出、撤单和已报委托的对账。

| 红色类别 | 适用边界 |
|---|---|
| 上市公司本身被证监会立案且未核到同案结案 | 需有公司主体和证券监管机关依据。仅股东、个人、子公司涉案或性质不明留档。 |
| 已披露的公司财务造假或重大财报虚假记载 | 需确切认定或已核事实。疑问、否认、一般处罚及公告保证条款不足以排除。 |
| 已公告实施或可能被实施 ST、*ST | 包括明确的风险警示公告和可见的名称状态，区分申请撤销与已解除。 |
| 已公告可能终止上市或明确终止上市 | 区分股票和债券，排除单纯规则说明和否认。 |
| 明确的股票停牌 | 识别在买入日或之后开始的已公告股票停牌，包括明确配股日程。停产、历史停牌、可能停牌不能单独判红。 |
| 财报审计否定或无法表示意见 | 区分财报与内控意见，保留意见只留档。 |
| 重大持续经营风险或破产重整 | 确认重大不确定性、法院受理等情形时排除并提示专项复核。仅有申请或预重整需要进一步核对。 |

原始第一名仍供取证。A 或 C 正式计划被挡后不另选一只。L 不递补。M 在原顺序中去掉红色，只有已核到的候选可参与递补，遇到暂未核实的顺位不能继续向后越位。已有未结承诺仍须正常核对。收盘名单初次形成、公告尚未返回时只展示待核状态，后续按最新凭据重算。晨间与正式开仓均须盘前轮，只有同信号日、同买入日、同股票、匹配策略且时点合格的凭据才有效。旧计划、POV 和重试在新买单交给券商前还会检查。

资料缺口与风险颜色分开。局部附件、财报或补充证据缺失会列入报告，不能推出无风险。整票未取证、主公告索引失败、凭据丢失、批次不符或校验失败，该股暂不进入可执行计划。不能因重查失败、名单更正、隔夜重启把同批次已确认的红色自动放行。本批次保留已核红色，只有匹配到明确同案终结的证据才能撤掉对应立案。下一信号日按届时可见的同案结案、公告解除和最新审计重新核验。

## 逐项解除后按原策略定仓

A、C、M、L 共用一份证据判断。恢复候选资格后仍由原来的排序、互斥、停手、连亏、资金占用和容量规则决定是否开仓及开仓金额。没有额外半仓期，不影响卖出和原有仓位。收盘、夜间、盘前三轮都按本轮可见信息重算。

- 立案终结只核销同一案件。处罚确认财报失实的，另须处罚披露满十二个自然月，最新年度审计是处罚披露之后公开的标准无保留意见，且有对应更正依据。审计和更正均不使用当日新披露来即时解禁。模塑科技评级机构转述的原立案与处罚决定书按两个公告的完整身份逐对核对。
- 新财报处罚可以由发行人正文自动匹配同一监管机关、年份和处罚决定文号及已经完成的会计更正与追溯调整。缺正文、只拟整改、文号有歧义、不能确认同案时继续拦截。复杂案件的跨文书结论经原件复核后登记在 `qmt_native_phase0/candidate_verified_disclosures.json`，每条包含原公告身份、对应证据的编号、日期、标题、文本摘要和判断依据。按公告编号可查 `https://pdf.dfcfw.com/pdf/H2_公告编号_1.pdf`。只登记已核事实，不录入候选日、历史收益或仓位。
- `qn_candidate_clearance.apply` 按证券代码、原公告编号、披露日、标题及风险类型逐件匹配。记录提及撤警的，还须在证券简称历史中核实正式生效日，仍有现行或待实施警示时不能解禁。重整需核实法院确认完成及对应警示消除。原件只有申请、部分撤销、旧审计意见未解决等情况不予登记。同股后续的新公告必须独立判断，明确停牌和退市风险继续拦截。
- `qn_candidate_evidence.summarize` 保留原始事实及逐项解除依据，`qn_candidate_rules.exclusions` 仅跳过已经核销的对应原因。`qn_candidate_gate.receipt` 按原公告承接同批红色，无法追溯来源的旧凭据不因新一轮缺失而放行。`qn_candidate_review.run` 规则升级后重新取证，不复用旧版已完成标记。
- 在开发副本运行 `python -m pytest -q tests/test_candidate_clearance.py tests/test_candidate_exclusions.py tests/test_candidate_effective_risk.py`，核对四策略准入、时序、未结新案、独立红色、凭据承接和缺资料保护。

## 识别、传递与核验

转发程序沿用原轮询。按公告索引核对时间、编号和标题。正文不全时查同公告 PDF，有额外附件时按同编号白名单核验。PDF 只接受固定 HTTPS 来源，禁止重定向，单件最多 6 MB、60 页、40 万字符，单次最多 4 件。解析使用独立限时子进程，检查证券代码。扫描件、主体不符或无法读取的附件保留待核提示。完整正文不写入报告。

外部程序在 Windows 当前用户的既有 QmtNative 键下单独写 CandidateRisk。单个值包含版本、日期、时段、核验时间、各策略覆盖、红色原因和校验摘要。校验摘要用于发现写入或传输损坏。新版内置宿主按需读这一项，不导入 PDF 库，不发网络请求。不会改写行情核验、C 凭据、原始信号或交易开关。影子宿主不读实盘注册表，历史工具应显式传入当时可见的凭据。原冻结收益基准不覆盖这套新增过滤，不能直接用作过滤后的收益。

| 文件与位置 | 本次修改及目的 |
|---|---|
| qmt_native_phase0/qn_candidate_rules.py | 新增 need_text、halt_date、findings、exclusions，从可见资料提取七类事实并处理时效。 |
| qmt_native_phase0/qn_candidate_pdf.py、requirements.txt | 新增 documents、read_pdf、worker、extract 与外部依赖 pypdf。校验原件并限时解析。 |
| qmt_native_phase0/qn_candidate_evidence.py | 在 ReviewSource.body 后增加 evidence_text，扩大 filings 的目标公告范围，summarize 增加独立 red 字段。 |
| qmt_native_phase0/qn_candidate_gate.py、qn_candidate_review.py | receipt 按公告跟踪各笔立案，publish 传递核验凭据。run、tick 继续归档，删除 notices、deliver 独立推送。 |
| qmt_native/inqmt/qn_host.py、src/candidate_risk.py | 在宿主启动处挂接 _qn_candidate_reader。新增 encode、decode、check、candidate_reason、filter_m，统一校验和顺位。 |
| src/combined_live_engine.py、src/daemon/plans.py | 在 _mode1_open_decisions 选定原腿后过滤，_select_unique_buy_order_for_action 复核缓存，_l_plan_signal 先核首选再计算分仓。 |
| src/daemon/buy_m.py、src/broker_execution_service.py | _m_signal_for_today、_m_pov_round 核原递补表及恢复状态，_execute_prepared 仅对新 BUY 增加发单前复核。 |
| src/daemon/reports.py、plan_notice.py、qmt_native_phase0/qmt_notify_forwarder.py | report_next_day_candidates、_log_final_decision_summary、_log_decision_chain_summary、_render_open_plan_notice、push_open_plan_notification、_m_plan_line、l_plan_line、l_plan_message 区分原始候选和可执行计划，过滤后不沿用旧分仓。 |
| tests/test_candidate_exclusions.py、tests/golden/expected/production_modules.txt | 新增七类正反例、附件、跨轮、模拟注册表、组合及模拟委托测试，登记 4 个新增模块。 |
| research/certify_plan_jia_release.py、reports/current_portfolio_alignment/return_first_live_certification.json | 在 NOT_COVERED 说明旧历史基准边界，刷新认证代码摘要和清单。没有删除原有校验或调整基准。 |

在独立副本执行 `python -m pytest -q tests/test_candidate_effective_risk.py tests/test_candidate_exclusions.py tests/test_candidate_review.py tests/test_candidate_finance.py tests/test_c_risk_execution.py`，随后走文末完整测试与生产链对照。核验红色无新买单、橙黄可保留、同股跨策略不绕过、缺凭据不直通、卖出可提交。只推送代码不会更换内置程序。下次换版需在外部转发程序使用的 Windows Python 3.11 隔离模式下确认 `py -3.11 -I -c "import pypdf"`，按 requirements.txt 准备依赖，重载转发程序并核对内置程序与盘前凭据。缺少解析库时会记录附件待核，不能声称已经核完附件。

## 检查对象与时段

所有时间按北京时间。接入点在 `qmt_native_phase0/qmt_notify_forwarder.py` 的 `main`，沿用现有转发程序的轮询。发布后，转发程序载入新版代码且处于 live 连续运行模式时才会自动执行。单次检查与模拟模式不触发本任务，不需要额外服务或定时器。

| 来源 | 读取范围 | 识别异常 |
|---|---|---|
| A、C | 同步策略日志中相同信号日与操作日的最后一段收盘计划，各取第一名 | 缺行、截断或无法解析的策略标为缺资料 |
| M | 已提交且校验摘要的状态快照，读取第一名和全部递补 | 拒绝过期快照、重复代码、顺位错误和日期错配 |
| L | 当前滚动计划中的唯一首选 | 首选更正后按新名单复查，重复信号和日期不符单独报告 |

收盘轮从信号日 15:00 开始，夜间轮从 21:00 开始，盘前轮从下个交易日 08:32 开始。盘前补查受理到 09:12 前，覆盖 L 截止前的更正，不延长交易使用的 C 核验窗口。日期来自本地交易日历。09:12 至 15:00 不启动新一轮。缺日历或无法确定下一个交易日时没有可用复核窗口。

同一股票多策略共用一份证据。每轮结束前再次读取名单，若名单已变更或跨时段则丢弃过期结果。一分钟内最多调度一次，无并发叠加。每轮取证预算 180 秒，每只股票最多分配 75 秒，网络超时和重试均在后台处理。相同名单每个时段首次检查后最多再取证两次（盘前整票没有凭据时不受此限，见本文开头），收盘和夜间间隔至少 10 分钟，盘前至少 90 秒。完成项在同一时段复用。未改变名单时，不连续轮询每一条新公告，前一轮结束后新增的公告可能要到下一轮才能看到。

## 依据与判断

1. 东方财富按证券代码核对近一年公告索引并跨年检索立案、行政处罚、结案和终止调查。按公开时间筛选，检索范围允许次一交易日落款。只给落款且尚未到次日的公告标为待核。索引缺页、时点不明、原文冲突、正文页数超限或缺页都会留下原因。
2. Tushare 提供北交所新旧代码、名称变更、审计意见、停复牌和交易日历。校验新旧代码一一对应，旧号补查公告、审计、简称和停牌。历史长停牌由连续交易日计算。缺少凭据时继续按现有代码检查公开公告。
3. 按主体和事由拆分公司、股东、董监高、子公司、中介和司法等其他事项。标题含糊时尝试核对证券案件正文。单独记录立案、处罚预告、处罚决定、结案及整改。只有同公司、同一原始立案号、后续日期明确结案才能关闭原立案。处罚和整改不会自行关闭立案。清水源两份已核原文另校验编号、代码、日期和标题。标题或正文不足以确认时保留待核。
4. 对已知风险警示、拟实施风险警示、退市、停复牌、重整、非标准审计意见及报表异常分别列示。对已复牌、已摘帽和已结案的情况保留历史证据。分级与资料完整度独立，缺资料时仍展示已找到的线索。

| 展示 | 示例 |
|---|---|
| 高风险 | 明确的股票停牌、风险警示、已核财报失实处罚或严重非标审计 |
| 待复核 | 公司立案、处罚事由待核、可能被实施警示、破产重整线索 |
| 关注 | 他方案件、既往长停牌或近期曾摘帽 |
| 资料不足 | 候选来源、索引、正文或基础数据无法核全 |
| 未发现所查线索 | 本次可核范围内没有仍需提示的条目 |

候选检查本身不推送。原始红色也须在开仓日核对盘前凭据，并确认该股原本可以进入正式计划，才在早盘计划中给出股票、原因和可核实的公告链接。已有持仓阻断、策略未启用、未轮到的备选和资料缺口都不触发本项风险通知。交易侧对缺凭据继续保守阻断。已有 C 风控和系统异常通知独立运行。

早盘计划发送后，沿用原有晨间任务复核新增排除，竞价调度结束再核一次。同一开仓日按股票和排除原因去重，附件链接、时间戳或缺失资料变化不会重发。渠道接受通知后才写入开仓计划回执。没有新增轮询或券商查询。

同一公司涉及多案时，仅同一组立案编号与明确的终局文书配对，或同时可见的两份逐项核准的公告配对，才解除原立案。人工核实的配对在 qn_disclosures.CHECKED_CLOSURES 中标明原件，要求证券、公告编号、日期、标题全部相符，终局文书晚于原案。财报虚假记载、其他未决立案和其余风险仍独立生效。

## 原有取证模块与全量验证

| 文件 | 方法及用途 |
|---|---|
| `qmt_native_phase0/qn_disclosures.py` | 新增 `available`、`subject`、`case_subject`、`classify`、`event`、`resolve`，识别主体、事件与结案关联 |
| `qmt_native_phase0/qn_candidate_evidence.py` | 新增 `ReviewSource`、`filings`、`fundamentals`、`inspect_candidate`、`summarize`，取证与分级 |
| `qmt_native_phase0/qn_candidate_review.py` | 新增 `roster`、`window`、`tick`、`run`、`collect`、`deliver` 等，处理时段、核对、去重和存档 |
| `qmt_native_phase0/qmt_notify_forwarder.py` | 在 `main` 既有 C 风控检查之后新增独立调用，新增 `review_candidates`、`candidate_push`，不替换或删除原任务 |
| `tests/test_candidate_review.py` | 新增离线测试，使用模拟时钟、临时路径和接口替身 |
| `.gitignore`、生产模块清单、正式认证记录 | 忽略运行输出，登记新增依赖，刷新认证时间，不更改对照标准和认证门槛 |

输出目录为 `reports/candidate_risk/<信号日>/`。每个时段按核验时间保存一份记录，`latest.json` 是最近一次完整写入的结果，旧 `notified.json` 仅供追溯，开仓计划回执中的 `excluded_day` 和 `excluded` 保存已通知的排除。可按 `stocks` 查看股票、`events` 查看公告编号、原文链接、核验时间、案号及关联结案，`issues` 和 `missing` 分列证据缺口与候选来源缺口。全文不进报告，取到的正文记录摘要。这个目录不会写入 C 的风控凭据或交易计划。新版报告的 receipt 字段包含本批判定。

在独立开发副本中执行下列命令。单元测试不连接券商，不发送手机通知。完整对照依赖项目已冻结的历史数据。

```sh
python -m pytest -q tests/test_candidate_review.py
python -m pytest -q -rs tests
python tests/golden/project_metrics.py
python tests/golden/golden_master.py check
python research/certify_plan_jia_release.py
```

分级只针对已经公开且能检索到的资料。标题规则、选择性正文核对及索引可能漏报或误报，无法预知尚未披露的造假和突发停牌。历史回放验证时序与解析能力，不能推断未来风险命中率或收益。

## 原只读版本的历史核验记录

在连续 10 个交易日的存档中，A、C、M、L 各 10 份状态均能解析，包含明确无候选的记录。北交所 920526.BJ 关联 831526.BJ 后，按 2023 年 12 月 1 日往前一年核对，最长连续停牌从只查新代码时的 0 个交易日补到 15 个交易日。清水源的同案公告在 2025 年 4 月 30 日北京时间 20:00 复核时仍有立案提示，22:00 复核时才匹配到已经公开的结案公告。

另用上一轮冻结的 40 对事件与同期对照测试公告标题和审计意见。剔除任一方无公告记录的 2 对，保留 38 对。只使用信号日前 90 天已披露的公告标题与当时的年审意见，不把单独的停复牌提示计入 ST 线索。共检查 2,175 条标题记录。

| 组别 | 待复核或更高 | 仅关注 | 未发现本项线索 |
|---|---:|---:|---:|
| 后续 ST 或 *ST 的 38 家 | 21 | 1 | 16 |
| 同期对照 38 家 | 0 | 4 | 34 |

样本按时期及后续连续下跌程度分层抽取，无法据此计算全市场的风险概率。这里仅验证标题和年审能提供多少线索，没有模拟完整的三轮取证和真实通知。对照组也可能确有其他风险，不能将所有关注项都解释成误报。

## 原六项只读预警的判定和复核

下列六项是原观察层的依据。新版排除按本文开头的七类事实独立判断。单独出现的提醒也不能用来断言公司将被 ST。

| 线索 | 判定方法 |
|---|---|
| 年报临近披露期限 | 按交易日历核实四月最后五个交易日。年报尚未核到，且年度预告较好端仍亏损，或预告未核实时三季报亏损，列入关注。上年亦亏损则升级复核。 |
| 净资产及预亏 | 分别检查归母净资产非正、年度预告较好端的亏损达到上年末归母净资产。预告万元换算为元，不把估算当成最终报表。 |
| 预告修正与年报延期 | 区分年度、季度、问询和例行说明。结合亏损证据分级，保留对应年度。 |
| 立案及结案 | 区分公司、股东等主体。需要能匹配具体案件的后续证据，避免一案结案清除其他案件。 |
| 风险时效 | 同年度的年报原文已可见、日期匹配标准无保留审计意见，且能核实先后关系时，旧预告修正和年报延期转历史，保留依据。 |
| 异动与经营中断 | 近十个交易日按不同异动日期计数，至少两天单独提示。区分生产停顿与股票停复牌，保留公告线索。 |

`qn_candidate_finance.review_financials` 与 `_history` 只使用信号日前公开的合并报表与预告，同日冲突、接口异常或缺资料单列待核。公告另按当轮可见时点处理。使用 `qn_disclosures` 的主体、案号和时效判断，`qn_candidate_evidence.inspect_candidate` 汇总证据，`qn_candidate_review` 处理存档和凭据，`src/daemon/plan_notice.py` 处理实际排除通知及去重。未检出线索不等于已排除风险。

在开发副本运行 `python -m pytest -q tests/test_candidate_finance.py tests/test_candidate_review.py` 可验证上述场景与不干预交易的边界。发布检查仍执行全文列出的全量测试与生产链对照。
