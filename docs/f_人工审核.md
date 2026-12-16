# 人工审核

本文记录问题、反例和待确认事项，沿用原问题编号。修复安排、状态与回执统一见[施工进度](g_施工进度.md)。评分、运行、供数与工件的合同分别见 c、b、d、e。

## 27. 全工程七轮审查（2026-12-16）

**整体验收未通过。** 终端留出评价器有三种误通过路径。在修复和隔离复验前，不能凭其结果确认历史收益或开启真实留出。另有收盘补冻、结算读回、财务续传、训练到期和选席反例。共 16 项，P0 三项、P1 六项、P2 六项、P3 一项。另查一次退出超时，原因待定位。按[修复计划](g_施工进度.md#32-12月16日全工程审查修复计划)先保护研究证据，A、B、C 可并行复现。

**取证范围。** 基线和被审提交均为 `Afuture@eaaaff32`。清点 2,076 个跟踪路径，含源码目录 873 个、脚本 205 个、测试 931 个、配置 22 个。按[现行需求](h_需求文档.md)和 b／c／d／e 查入口、关键分支、消费者和测试，逐项覆盖范围见下表。工作树另有 `config/runtime.json` 的 `disk_medium` 从 hdd 改为 ssd，未跟踪 `data/` 未取作输入。Linux x86-64、CPython 3.14.4、Firefox 154。使用仓库夹具、替身来源、临时 SQLite 和合成行，无可配对的真实发布、八组工件或盘中批次。以下生产文件相对 `src/trader/`，行号按该提交。

### 三个会误判历史验证通过的反例

均从 `tests/training/research/unit/domain/test_terminal_holdout.py::_rows` 取 200 个合成日期，每日 20 股。日期序号 d、股票序号 s 从 0 起，令 r = (s − d) mod 20。Tomorrow V2 概率为 (80 − r) / 100，排名分为概率乘 100。候选取 r 为 0–5 的六股，对照取 6–11 的六股。两侧逐股收益相同，默认 20 bp 成本后为 (90 − r) bp，50／100 bp 场景再扣 30／80 bp。直接调用 `EvaluateTerminalHoldout`，只改变下列条件。三个反例均返回 `historical_validated`，`production_authority` 仍为假。没有读取真实留出收益或改变开启标记。

| 问题与判定 | 触发、预期与实测 | 首次偏离与影响 |
| --- | --- | --- |
| 27.1 · P0 · R14/T09 净超额下界可以为负吗 | 前 100 日把 20 bp 场景改为 (440 − r) bp，后 100 日为 (−360 − r) bp。20／50 bp 六席均值为 +37.5／+7.5 bp，相对对照的配对增量下界均为 +6 bp。同样用种子 20260901、5 日区块和 10,000 次抽样，将每日净超额与零配对，95% 下界为 **−82.5／−112.5 bp**。按 c §15.5 两项都应拒绝 | [terminal_holdout.py:662–686、704–715](../src/trader/training/domain/evaluation/terminal_holdout.py#L662) 只对候选减固定对照做区块抽样。相对可交易总体的净超额只检查均值。两种下界须分别计算、报告和判定 |
| 27.2 · P0 · R14/T09 严重亏损标记可以违背数值吗 | 每天候选一席 MAE/ATR20 为 −1.5，其余五席 −0.01，对照六席 −0.3。全部标记为假时报告严重亏损率 0%。按阈值重算后候选 16.67%，对照 0%，结果变为 `historical_rejected`，原因为 `severe_loss_rate_worse` | [terminal_holdout_inputs.py:279–280](../src/trader/training/infra/research/terminal_holdout_inputs.py#L279) 分别接收标记和数值，[terminal_holdout.py:343–346、449–465](../src/trader/training/domain/evaluation/terminal_holdout.py#L449) 直接累计标记。两侧均须按策略核验，避免隐去尾部损失 |
| 27.3 · P0 · R08/R14/T09 跨日占比能否保证逐日板限 | 按 s 顺序把 20 股固定分到三个板，各 6、6、8 股。首日候选六股同板，对照六股也同板。全期候选最大单板占比 40%，仍获通过。六席同板同时超过现行每板四席和旧独立复核每板三席的限制 | [terminal_holdout.py:521–535、549–552、750–758](../src/trader/training/domain/evaluation/terminal_holdout.py#L521) 查逐日总席数、行业数及跨日板块占比，缺两侧逐日板限。须按登记身份核约束。此例仅证明评价器会采信非法席位，未发现生产榜六席同板 |

### 会影响业务结果的反例

| 问题与判定 | 最短复现和实际结果 | 依据、影响与待核 |
| --- | --- | --- |
| 27.4 · P1 · R02/R12 收盘行情恢复后仍缺榜 | 用 `test_close_recovery._close_runtime` 和 `BuildCycleFixture`，仅缺 Tomorrow V2。15:00:10 首次返回 14:59:59，之后可返回 15:00:00。每秒提交并等待空闲，至 15:01:10 共 61 次，市场和候选各只取一次，仍报 `tomorrow_closing_evidence_pending`。首取即合法可完成 | [close_control.py:106–143](../src/trader/recommendation/application/runtime/close_control.py#L106) 只按任务和日期复用输入，`source_router.py:880–904` 复用同批候选。选席 `freeze_projection.py:253–258、919–932` 拒绝后，`cycle_execution.py:326–332` 未使旧输入失效。缺榜应有界重取，已封存榜保持原样。未验证实盘持续时间 |
| 27.5 · P1 · R17/R20 结算错行仍计入命中 | 用 `test_tomorrow_probability._current` 和结算服务生成同股两日 +5% 命中、−5% 未中。仅在临时库把首日的 `record_hash` 和 `record_bytes` 一起移植到次日。次日变为 +5% 命中，汇总 1/2→2/2，重扫待结算数为 0 | [outcome_evidence_index.py:178–187、489–497、519–528、598–601](../src/trader/recommendation/infra/persistence/outcome_evidence_index.py#L489) 核摘要和预测目标，Tomorrow 读回与跨日汇总缺少正文与行身份的一致性检查。应报告冲突并隔离错误统计。D25 单条另有校验，汇总仍须核。未发现活动库已损坏的证据 |
| 27.6 · P1 · D04/D16 续传仍请求本轮已排除股 | `BuildCompanyRuntime` 两次运行共用临时账本和替身来源。首轮 600001、601002 合格，市场页 500/1,005 条后转定向。隔一分钟只保留 600001，仍向来源请求两股。最终可见观测只有 600001 | [company_sync_runtime.py:343–351、387–389](../src/trader/download/infra/company_sync_runtime.py#L343) 已算交集，`company_financial_producer.py:76–90` 只检查非空，`company_structured_source.py:280–283` 沿旧游标派发。目标股和见证股发出前均须符合本轮资格。已证实多发请求，未证实错误入榜 |
| 27.7 · P1 · D07/D12 市场页和定向页矛盾仍发布 | 以 `test_company_latest_financial_series.py:34–40` 为起点，市场页含 499 条三季报，末键为 2026-06-30、600999.SH。见证股 600001 一致，定向页新出现同报告日 600002.SH。按报告日降序、证券升序该股本应已读到。临时索引 `publish_financial_scoring` 返回真，正式读回两股 | [company_financial_series.py:174–187](../src/trader/download/infra/company_financial_series.py#L174) 只比较日期，未按 `company_source_records.py:165–168` 的完整键比对。`company_normalized_index.py:409–430` 可将矛盾观测交给 D25。应拒绝矛盾批次并保留上次有效发布 |
| 27.8 · P1 · T06/T10 D25 成熟价修订未触发到期 | 两份合成历史的源截止均为 9 月 15 日，末个成熟信号为 9 月 8 日。只修订 15 日，比较止于 8 日，得到 `revised_dates=()`、`not_due`。信号价 10，T+2 至 T+5 为 10、10、10、10.39，末价改 10.40，均值从 97.5 到 100 bp，按 100 bp 阈值标签从 0 变 1 | [history_training_due.py:144–149、234–242](../src/trader/training/infra/history/history_training_due.py#L234) 用信号截止截断价格比较，`training/domain/training_due.py:142–166` 反向只扩一天。应追到旧模型实际使用的退出价及依赖日。结论限 V2/V3/V5 到期提示与失效范围，未证明 V1 或实际拟合出错 |
| 27.9 · P1 · R07/R08/R16 换算概率改变末席 | 用 `BuildScoredLocal` 输入五只同板股 600001–600005，Tomorrow V2 概率依次为 0.9、0.8、0.7、0.32010267291462835、0.3201026729146284。末两值乘 100 后均为 32.01026729146284，按代码让 600004 占第四席，原概率较高的 600005 被排除 | [loaded_profile.py:117–119](../src/trader/recommendation/application/ports/loaded_profile.py#L117) 到选席 `freeze_projection.py:438–444`、`scored_fusion.py:638–648、737–739`。原始概率应决定顺序。只复现 V2 极近浮点值，V3/V5 共用路径，实际发生频率未知 |

### 局部故障、工程风险与疑点

| 问题与判定 | 最短复现和实际结果 | 依据、影响与待核 |
| --- | --- | --- |
| 27.10 · P2 · R02/R11 Long 收盘后仍报实时 | 按 `test_close_quote_freshness` 夹具向 `BuildLongRuntime` 提供三条 14:59:59 的报价，15:00:10 全为 `live`，年龄 11 秒，健康状态就绪，无降级 | [quote_freshness.py:63–70](../src/trader/recommendation/domain/market/quote_freshness.py#L63)、`long_runtime.py:203–212、273–282` 仅看有效年龄。按 b §3 须核来源已到收盘时点，未到只可保留并提示缺收盘价 |
| 27.11 · P2 · S01/R17 历史 GET 在请求线程连库 | 组合 `WebContractClock`、空的临时 `SQLiteFreezeRecords` 与 Flask 测试客户端。在请求上下文统计 `sqlite3.connect`。建应用和 current 为 0，D25 的 `dates?year=2026&month=08` 及连续两次 `history?date=2026-08-08` 每次各 1 | `product_handler.py:159–204` 调用只读用例，`bootstrap.py:1302`、`publication_persistence.py:29–52` 注入的 [read_only_queries.py:332–338、457–471](../src/trader/recommendation/application/pipeline/freeze_publish/read_only_queries.py#L332) 同步走到 `freeze_records.py:287–323`。按 AGENTS §2 应隔离请求线程的业务库读取。未见 GET 写库，也不能据此推断盘中评分有 SQL |
| 27.12 · P2 · S01 HTTP 投影依赖调度实现 | 两次执行 `tests/system/architecture/contract/test_architecture.py::test_product_dependency_direction` 均仅报此项。与运行时是否连库分属不同根因 | [status_projection.py:10、14、611](../src/trader/http_api/response/status_projection.py#L10) 为生成任务白名单引入 `recommendation.application.runtime.cadence.PipelineTask`。应从唯一的只读合同获得可公开的任务名，保留未知值过滤 |
| 27.13 · P2 · S10 非法 SSE 游标返回 500 | Flask 客户端请求 `/api/events?cursor=²`，`isdigit()` 为真而 `int()` 抛错。对照 `-1`、`x` 返回 400 | [product_handler.py:269–281、384–390](../src/trader/http_api/handlers/product_handler.py#L384) 同时处理查询参数和 `Last-Event-ID`。转换前须核字符和可表示范围，错误应统一返回 400，不能占订阅 |
| 27.14 · P2 · S01 Python 3.10 打包测试收集风险（静态） | [test_packaging_layout.py:9、79、86](../tests/system/packaging/contract/test_packaging_layout.py#L9) 在收集时直接导入 `tomllib`。本地 typeshed 的 `stdlib/VERSIONS` 标明从 3.11 提供，`pyproject.toml:10` 支持 3.10，未声明对应测试依赖 | 3.14 的安装测试可运行。需在全新 3.10 环境收集并执行该文件，处理测试依赖。未据此判定产品运行失败 |
| 27.15 · P2 · R03/R17 表格已无榜，详情仍可见 | Firefox 154，视口 1366×682，默认缩放，像素比 1。翻到上月，选夹具日期 2026-11-01 并打开 Tomorrow V2 的 600009。先模拟 `history_unavailable`，再返回空 `items` 和 `degraded_reasons=["formal_freeze_unavailable"]`。表格显示当天无荐股数据，抽屉仍显示该股、排名与分数，`aria-hidden=false` | [dashboard.js:602–611、1023–1040](../src/trader/web/static/dashboard.js#L602) 与 `status_view.js:60–95` 清掉数据和表格，未关闭详情。确认缺榜时须一并清空选中项，暂时失败时保留同日结果并提示。脱敏截图见[阶段415](g_施工进度.md#阶段415全工程审查与修复计划) |
| 27.16 · P3 · D16/S01 两套 ST 资格判断（静态） | [exchange_security_universe.py:98–117](../src/trader/download/infra/exchange_security_universe.py#L98) 的 `SelectStEligibleUniverse` 过滤 unknown。全仓引用仅剩 `test_exchange_security_universe.py:11、156、165` | 生产 [prepared_reference.py:13–29](../src/trader/download/domain/prepared_reference.py#L13) 放行 unknown 并保留标记。旧测试可能掩盖规则漂移。移除旧导出并把边界用例移到生产入口。未发现此旧函数导致线上误滤 |

**待定位的退出超时。** 首轮系统分组中 `test_service_failures_leave_no_unbounded_exit_tail_with_blocked_logging[web_start]` 子进程超过 3 秒，单独重跑同组五项通过。缺少失败时线程栈、退出阶段与负载，不能判定是资源争用或持续阻塞。该用例的 3 秒限时与真实忙时 30 秒退出预算分开验。

### 七轮覆盖与验收

| 轮次与需求 | 实查入口、消费者和样本 | 证据边界 |
| --- | --- | --- |
| 一 · S01/S03/S04/S07–09、R04/R05、D01、T01 | `pyproject.toml` → CLI／server → `bootstrap.py` → 下载、训练、推荐与只读入口。查配置传递、依赖方向、资源所有权、硬编码与旧入口，抽核字段字典 | 源码最长 `bootstrap.py` 1,500 行。依赖测试见 27.12。未逐字段穷尽所有配置与物理列 |
| 二 · D01–D05、D10/D11/D13/D15/D16 | `sync_data.py:68–133`、`history_download_flow.py:325–349、485–525、701–805` → ST、日历、raw/qfq 资格、单写入与断点 → `history_snapshot_reader.py:490`、训练读取和荐股预载 | 定向历史、市场与公司回归。续传见 27.6，旧测试见 27.16。缺真实同批股日分母、来源切换记录、扫描字节及介质对照 |
| 二 · D06–D09、D12/D14、D17–D21 | 公司同步与年度补采 → 公告和财务版本、365／180 日窗口、原件复用、字段恢复、事务凭据 → `company_facts_reader.py` 与 D25。抽查合同金额、年度收入和风险解除 | 27.7 证实发布校验缺口。未取得逐字段标注原文、OCR 留出、真实公告事件及必需字段应有／已交付／缺失／待核数 |
| 三 · T01–T11、R15 | `selected_training.py` 应用与基础设施实现 → 共用快照、Tomorrow 优先、D25 行业、`sample_builder.py:135–221、365`、两策略标签、工件与取消。抽核指标字典、调度、进度和留出防重开 | 27.1–3、27.8。未执行拟合、真实八组工件逐列重载、取消后整机资源回收或质量验收。V5 沿当前 10 轮，旧失败结论保留 |
| 四 · R01–R21 | 轮次、预载和资格 R01–06/R10/R18/R21，四档双策略评分、空榜和排序 R07–09/R15–16，Long、补冻和风险预算 R11–13，冻结、历史与价格 R17/R19–20，收益 R14 | 27.1–5、27.9–10。查 unknown 放行、缺价、失败档、D25 四期均值及隔离预算。未请求 DeepSeek，未用同一真实发布追完八榜的入选、落选、空榜、失败和走势 |
| 五 · R03/R09/R11/R17、S10 | Flask、ETag、SSE、Node 页面状态与 Firefox 夹具。四档切换、Long、预览、过滤计数和历史翻月 | 27.11–13、27.15。浏览器使用模拟 HTTP／SSE。缺真实断线恢复与逐段 P95 |
| 六 · S01/S03–10、T07 | 依赖、命名与重复职责抽查，入口退出、配置、打包、`scripts/core/cli.py:54–110` 和工具目录、错误报告及取消。活动源码和 `run.sh` 未检出独立 TODO／FIXME | 27.12、27.14、27.16 和退出超时。类型检查范围限源码。没有运行格式工具和无关脚本 |
| 七 · S02、D10、T05/T09、R01/R14 | 对照 b §10 查安装、平台、恢复、发布预算及既有回执的输入身份。隔离安装到目标目录及本机浏览器验证 | 缺独立干净环境 wheel 验收、其它目标平台、真实五时段、五轮、100 tick、低空间和忙时退出。历史回执未计为本次通过 |

| 目标与需求 | 样本和基线 | 实测差异及依据 | 结论 |
| --- | --- | --- | --- |
| 下载耗时 D01/D10 | 首次、增量、无变化、续传、年度补采分测。公司首次全量目标 8 小时 | 无同机相同输入从启动到退出的秒数、有效股日/分钟与正确字段/小时，见 d §7 | 证据不足 |
| 资料正确性 D04/D07/D12/D16 | 仅向合格股派发，矛盾批次不得发布 | 两股缩至一股仍请求两股，矛盾页可发布，见 27.6–7 | 未通过 |
| 资料完整度 D06/D17–20 | 历史股日、公告、必需字段分别正式读回 | 真实分母、缺口和逐字段精召均未知。不能从任务结束或夹具倒推 | 证据不足 |
| 训练速度 T03/T05 | 三负载，五对初训至少四对更快，中位比 ≤0.90，另两类 ≤1.05 | 未取本版八组作业墙钟、最慢组和峰值，见 e §7.5、§9 | 证据不足 |
| 训练质量 T02/T06/T09 | 两策略各 V1/V2/V3/V5 独立验证 | 缺同批标签、校准、覆盖和模型读回。到期提示另见 27.8 | 证据不足 |
| 荐股时效 R01/R04/R14 | 实盘连续五轮八榜各 <120 秒，正常轮零连接和 SQL | 未取得逐轮来源年龄、发布耗时和 P50/P95/最慢轮。27.11 属历史请求 | 证据不足 |
| 收益验收逻辑 R08/R14/T09 | c §15.5 的净超额、风险与约束均须满足 | 三个应拒绝的合成样本均被接受，见 27.1–3 | 未通过 |
| 真实收益与风险 R14/R19/R20 | Tomorrow、D25 各四档，按冻结及共同结算日独立对照 | 八组均缺可核验的冻结日、完整结算、候选总体及当时可交易证据。命中、空席、净超额、覆盖、回撤及严重亏损均未知 | 证据不足 |
| 交接与稳定性 D16/T10/R02/R12/R17 | 按当次资格、依赖日、真实收盘及冻结身份恢复 | 27.4–8、27.10。错行能改变命中统计，恢复后可能仍缺榜 | 未通过 |
| 资源和延迟 S02/R14 | 缓存 ≤512 MiB、RSS ≤3 GiB、忙时退出 ≤30 秒，API／SSE／绘制 P95 ≤200／100／100 毫秒 | 无可比负载记录，退出超时另列 | 证据不足 |
| 桌面基本路径 R03/R11 | 隔离夹具，1280×720、1440×900、1920×1080 | Firefox 主流程重跑、预览及过滤计数通过，限对应场景 | 通过 |
| 桌面降级与工程维护 R17/S01/S10 | 缺榜时表格和详情一致，非法输入受控，依赖检查无越界 | 27.11–15。架构测试连续两次失败 | 未通过 |
| Long 收益 R11 | 独立快照，无选席及冻结 | 按现行合同不进入收益验收 | 不适用 |

### 第 27 节原例复验（2026-12-16）

以下结论限对应反例。原审查表保留 `eaaaff32` 时的结果。各阶段的验证范围和未验条件见[修复计划与回执](g_施工进度.md#32-12月16日全工程审查修复计划)。

| 原问题 | 复验结论与边界 |
| --- | --- |
| 27.1–3 | 按阶段 213 的隔离回执，原三例均被拒绝。真实留出未开启。 |
| 27.4、27.10 | 61 次合成调度中，首取 14:59:59、次取 15:00:00 时仅补冻一次。旧价混有已收盘但被排除的 ST 股时，原先仍会卡在暂时无有效候选，现已能恢复。始终缺价不冻空榜。Long 三股首取和复用旧价均显示保留状态，实际收盘价到达后恢复。 |
| 27.5 | 临时库原始命中 1/2。移植正文与摘要后，错误日拒绝读回，跨日统计报冲突，首日仍为 +5%。D25 原价 100 改 101 并重算摘要仍被拒绝。冲突不补签，其余日期可继续。注入锁库错误时单独报读取失败，重试从原位置继续。 |
| 27.6–8、27.16 | 按阶段 332、344 的隔离回执，资格收缩、同日矛盾和四个退出日修订均能识别，旧 ST 入口已删除。 |
| 27.9 | Tomorrow V2/V3/V5 均由 600005 取得末席，原概率真正相等时为 600004。配对回放同步按原概率计算秩相关，五股例从误并列的约 0.97468 改为 0.9。未估计真实换席或收益。 |
| 27.11、27.13 | 组合根 HTTP 夹具验证日期与缺榜，另用临时库验证正式榜及结算。两组请求侧均为零连接、零 SQL。结算变化刷新 ETag。两种游标来源均在订阅前拒绝上标数字、空值和越界输入，合法边界可重同步并释放名额。 |
| 27.12、27.14 | 按阶段 353 回执，依赖测试和三种解释器的定向打包合同通过。原退出超时未复现，原因仍待定位。 |
| 27.15 | Firefox 隔离夹具复核 2026-11-01 的 600009，暂时失败时保留详情，确认缺榜后表格为零行、详情已清空、遮罩已隐藏、焦点回到日期按钮。Node 另验目录确认缺榜后迟到响应无效、轮询不打断手动重试。 |

### 收益改进假设

**收益改善证据不足。** 上述反例能改变验证结论、资料、末席或历史统计，无法推算真实增收幅度。原始概率排序是正确性修复。修正错误后再冻结同批现方案，逐个比较以下候选，验收顺序见[施工进度第 3.2 节](g_施工进度.md#32-12月16日全工程审查修复计划)。

- **数据。** 用最新行业或当前公司资料回放旧日，无法证明当时选股资格。可重构 `history` 年度 raw/qfq、日历、行业与 `company` 财报修订、公告事件、质押和解禁的点时索引。比较当时可见资料下的误拒、缺席和换席。原披露时刻、撤换前公告、旧行业截面及当时采集凭证可能无法重取，应先保全原件、摘要和时间，缺证留空。没有删库必要性证据，未删除或重建任何库。
- **训练与选席。** 达标概率没有直接衡量超过阈值后的收益和下行幅度。可独立试验以六席成本后净超额和尾部风险为目标的排序算法。固定当日总体、模型可用范围和板限，先只换排序，核换入、换出、未中损失和严重亏损，再独立评估过滤与风险规则。
- **架构。** 终端评价器接受外部选席及风险标记，当前读回也难仅凭摘要确认历史身份。可重构为同一决策输入驱动在线与回放，另用独立计算核对价格、资格、席位与风险。先逐日核同输入一致性，再判断减少错席或缺榜能否改善收益。实现一致仍需独立收益验证。

## 26. 全工程复核与四档启动（2026-12-12）

沿 `Afuture@c83c5e72` 检查入口、组合根、下载恢复、训练、荐股、冻结及 HTTP／Web 交付。架构用例检查依赖、外部 I/O、SQLite 及源码边界，人工复核聚焦故障与恢复路径。另查工作区中尚未提交的改动，以下单独标出。活动源码和 `run.sh` 未检出独立的 TODO 或 FIXME 标记。启动改动及实测见[阶段409](g_施工进度.md#阶段409四档服务启动到浏览器首榜)。

| 优先级与问题 | 证据和影响范围 | 待核与处理建议 |
| --- | --- | --- |
| P1 续传会把当前未核实的 ST 证据当成已核实吗？ | 阶段409隔离复现。周六发布前中断，周日一股由 `clear` 变为 `unknown`。原来只比较供应商合同末段，第一次续传把两股 `is_st` 都写成 `False`。改为核对完整批次身份，参考变化时仅重新绑定未发布批次。 | 两股三日 SQLite 夹具首次续传即读到 `None`、`False`。反向变化、只改核验日期或历史行业区间均能更新，不重取已确认价格。日历冲突仍拒绝。未证实活动数据存在误选。 |
| P1 公告父页自相矛盾时能否确认目录完整？ | 阶段332隔离 SQLite 复现。子查询已收一条，父页声明总数 1、无后页、列表为空，原核对会误认完整。现在解析、写入与中断恢复均先校验页长、总数、后页标志和重复关联。 | 矛盾样本拒收，保留已确认子页。父页逐项核公告编号、证券关联和内容摘要，同编号换件重收后旧正文与提取结果失效。未核对真实供应商回包。 |
| P1 盘后启动时正式榜首次读失败，行情缺失会否阻止再读？ | 阶段409隔离复现。原来有补算权限时可能一直等行情，无权限时可能先完成结算。补算产生的本地榜还会在持久确认前发出 SSE。现在按策略和当日读错状态先重读正式记录，保留本地审计，不推送补算临时榜。 | 模拟缺收盘行情、无补算权限或模型未就绪，连续两次读错后仍恢复原记录，无新增写入。持续读错最多重试五次，其它策略可独立补冻。HTTP 状态、单榜与整批在本地建榜及封存时均未就绪，正式提交后才可读。未验证真实盘后服务。 |
| P2 拆分公告查询后能否恢复最后一次父页确认？ | 阶段332隔离复现。首页接纳 30 条，总数从 2,999 变到 3,001 后拆分。旧计数进入父页请求摘要，并集落库后、回执确认前中断，恢复时无法认领原请求。现在父页从独立首页核对。 | 并集提交前后均可凭匹配的原响应恢复，未重发请求。父页仅核对并集时新增接纳为零，转回普通分页时按实际页行数接纳。子页未闭合或响应证据不符时拒绝确认。 |
| P2 离线逐日变换会用到未来标签是否缺失吗？ | 阶段402补验。原来先丢弃缺标签行，三股取值 1、2、3 时，第三股缺标签会把第二股当日标准分从 0 变为 1。现在离线 V1 两种逐日 Logistic 都保留可计算样本到变换完成，之后才筛选监督样本。 | 固定特征只移除一条标签，拟合输入其余行逐值一致，接纳 4→3 行。校准 240→239 行，其余原始分一致。合成样例验证评价行位置及整日缺标签拒绝，未验证真实收益。 |
| P2 训练预检与预读遇到读取失败怎么办？ | 阶段406补验。已缓存摘要时再次训练也要检查源码可读性。含中文、全角空格和无效字节的挂载样例原先报 `training_memory_limit_unavailable`，按文件系统编码解码后能读到真实限制。用量文件中途消失时终止可选预读，拟合仍拒绝无法核验的限制。 | 已用模拟的进程文件和权限变化验证。实机训练和性能沿原验收项。 |
| Tomorrow V5 为何相同输入会产生不同概率？ | 阶段380补验。训练样本写入时已按 `float32` 取值，原在线行以较高精度直接标准化。合成 63 日样本，以训练行作为中心，无偏置网络在原输入下偏离 0.5。 | 修正后 366 列逐值一致，网络按两种精度计算均得到 0.5。合成权重用于核对输入，真实模型概率、换席和收益另验。 |
| P2 残余备份会阻塞训练吗？ | 阶段409隔离复现。原来正式目录与旧备份并存时，复用失配仍能进入样本准备，最后发布才会拒绝。现在可复用的模型仍直接复用，需重训时在准备样本前持锁检查，按档位或策略报告冲突。 | Tomorrow、D25 V1 和 D25 V3 夹具覆盖复用与重训路径。原件和备份保留，相邻策略独立备份不拦截本策略。仅在隔离目录构造冲突，本机模型目录未见此类残余备份。 |

首读失败、丢失推送、收盘转未就绪、历史暂不可读及预览已完成仍显示计算中，均已补看板回归。训练源码不可读时，原来主档或副档均可阻止整个服务启动，现保留受影响策略的失败原因。源码恢复后需重启确认。上述隔离反例不代表活动数据已受影响。

## 25. 修复复查（2026-12-12）

按 `bf68fe23` 的反例复核，以下结论截至 `d12532d1`。测试批次、跳过项和真实验收缺口见[施工进度第 3.1 节](g_施工进度.md#31-12月12日复查修复计划)。

| 审核点 | 原反例 | 当前判断与证据边界 |
| --- | --- | --- |
| 52 个用例为何未通过 | 31 项启动初始化错误、9 项重打包替身缺参、1 项缺模型原因、6 项回放、4 项文档合同、1 项硬链接。阶段396前的 `6f81de50` 仅硬链接失败 | 共用夹具修正后，原清单逐项执行通过。公司正文改用共享的不可覆盖发布，竞争写入后仍核验摘要。用例数不能当作独立缺陷数 |
| 价格基准失效会不会入榜 | 前收减半时，Tomorrow V1/V2/V3 的模型入口各放行 12/12，选席仍拦截 | 八组回放验证错误基准不送模、不入席，恢复后可重新评分。未发现原来已错误入榜的证据 |
| 复制父凭据能否重开留出 | 原目录有开启标记时，复制到另一目录的相同父凭据仍通过预检 | 就绪凭据绑定登记路径。同档同策略的日期重叠即拒绝重开。换目录、双进程竞争与取消使用合成凭据验证，[预检与实际开启](c_评分设计.md#终端留出预检与防重开)分开判定 |
| 行业强度为何相反 | 三股样例中，过热过滤前为 100、0，过滤后重算变成 0、100 | V1 与普通因子共用过滤前总体。前置公司剔除单列，按股去重。仅不合资格股票有公告时保留未知。逐日列出换入、换出及共同覆盖 |
| 桌面切档是否验证了实际数据 | 夹具依赖第二次请求，切档仍等待旧的分档接口 | 预览共享事务锁，切档核对整批快照中的档位与证券。完整、预览、过滤计数均在真实 Chrome 中用构造快照验证，实盘另验 |
| 为什么还能看到 `artifact` | 单数形式曾漏出命名复核，父凭据目录和模型名含义含糊 | 命名审计同时提示单复数。内部使用 `parent_dir`、`output_dir` 及具体模型名。命令行参数、数据库字段、固定 JSON 键和已封存身份保留。新实现摘要随源码变化 |
| 能否据此采用 Kronos-mini | 原组合根没有装配编码器 | 已核对[离线试验入口](e_训练设计.md#kronos-mini-离线试验)和合成工件拒评路径。真实权重、资源实测及收益改善仍缺独立证据 |

## 24. 业务可靠性与模块复核（2026-12-12）

基线 `Afuture@1f321681`。以下复现采用隔离数据库、注入时钟与构造的看板快照。实施结果见[阶段391](g_施工进度.md#阶段391参考资料恢复跨时段行情与业务流程简化)。

| 问题 | 复核与处理 |
| --- | --- |
| 首次参考读取失败后能否恢复 | 首次抛出 OSError，三次初始化只读一次。将临时失败与终止失败分开，按已确认身份重试，预载不得提前固定空总体。与第23节的永久排除证据分属不同读取路径。 |
| 行业准备成功后为何不可读 | 距七日期限一秒开始补采，两秒后原实现报告成功，训练立即拒绝。补采及缓存复用均要核验完成时间。此反例不能单独证明此前某次合训失败的原因。 |
| 启动及休市是否使用正确日期和报价 | 上海凌晨直接取 UTC 日期可读到前一自然日。11:29:30 和14:59:30 报价分别在午休和收盘后仍显示实时。统一上海日期和来源时点，保持历史冻结不变。 |
| 空榜解释和动作测试是否一致 | 概率分92与本地门槛73直接比较产生矛盾提示，旧测试还在执行仅测试使用的另一套动作规则。改用实际评分尺度和生产动作链，覆盖相反跨线及否决。 |
| 六席、复核和配置上限各管什么 | `SelectFixedScoredSeats` 最多选6股，板块占比0.60时每板最多4股。`SelectScoredReviewCandidates` 只从固定席位中取符合复核条件的股票，最多6股。默认配置的 `default_top_k=6` 和 `maximum_top_k=12` 在冻结诊断中对应推荐和观察上限各6股，不能据此扩成12席。 |
| 运行资源是否有重复所有者 | 重复字段指向同一实例。共享冻结索引和资源从单一入口访问，保留历史专用读取。公司同步按职责分组注入。 |
| 性能瓶颈是否有证据 | 一次29股补缺用时375秒，原旧价读库累计258.427秒，原替换耗时还含读价。分开量取后再判断复用空间。四档发布分开统计就绪、等待、提交和通知。整机与盘中实测见进度4.5。 |

## 23. 全工程架构、业务边界、性能与命名复核（2026-12-11）

审查基线为 `Afuture@5806dfa8`。按三项业务、组合根、HTTP 与桌面看板追踪正常调用和失败路径。优先保留下载的已发布资料、训练的独立模型、荐股的冻结结果这三条边界。下面按对业务的影响排列，既有问题沿用原编号。

12月11日修复回查见[阶段389的改动与验证](g_施工进度.md#阶段389修复第23节全工程审查问题)。下表保留审查时的反例。ST 按变化证券写检查点的候选在两连接并发时改变了正式证据和供应商请求次数，已淘汰该版候选，生产沿用完整事务合并。[并发反例与裁决](g_施工进度.md#45-codexc后台承接原d全部性能实测)

### 优先修复的业务问题

| 优先级 | 当前行为和证据 | 建议与验收条件 |
| --- | --- | --- |
| P1 · 永久排除证据首次读取失败后，本进程持续漏用 | 读取前即设为已初始化。用一只静态名称正常、已有退市风险证据的股票，将读端设置为首次抛出 OSError、下次返回有效证据。连续三次调用真实资格视图与报价总体选择函数，来源只读一次，三次均将该股纳入报价总体，状态为完整性失败。相同输入首次读成功时，三次均排除。该反例验证到报价总体，后续选席另有独立条件。[资格读取](../src/trader/recommendation/infra/market_data/company_eligibility.py#L76) · [报价总体](../src/trader/recommendation/domain/market/eligibility.py#L375) | 由后台有界重试并一次发布完整资格快照，首次失败与有效空集分别表示。验证故障后恢复、恢复前保留最近有效证据，以及真正 unknown 仍带未核实标记通过 ST 门。 |
| P1 · 单策略模型发布硬退出恢复（原 385） | 正式策略目录移走与新目录就位之间有中断窗口。恢复检查档位父目录存在就返回，遗漏策略的唯一合法备份。重新核对当前代码仍命中该路径，硬退出的隔离复现见第 17 节。[策略切换](../src/trader/training/infra/model_bundles/profile_publication.py#L301) · [恢复](../src/trader/training/infra/model_bundles/profile_publication.py#L69) | 在发布锁内按策略检查和验证备份，验证此中断点重启后原模型可加载、相邻策略身份一致，并覆盖备份歧义。 |
| P2 · Long 展示名单与运行名单分离 | 页面按随包名单遍历，在线响应只用于按代码补值，分组也取随包数据。Node 夹具给生产展示函数传入仅有一只新增股票的响应，显示 166 只且缺少输入股票。输入空的 `not_ready` 响应也变为 `ready`。[展示函数](../src/trader/web/static/long_groups.js#L33) · [运行名单合同](b_系统设计.md#75-long_watchlistjson名单元素结构) | 正常响应按服务当前采用的名单、分组和就绪状态展示。分别验新增、删除、改组和离线展示时的来源标记。 |
| P2 · 历史榜单同一席位的状态分叉 | 内存历史夹具中，同一响应同一股票在 `items` 显示 `retained`、在 `top_scores` 显示 `live`。历史报价与结算分别只替换前一数组。另用生产页面的行刷新函数保持价格与时间不动，改为已命中、实际上涨 5% 和保留行情，函数报告处理成功，实际重绘零行。[历史读用例](../src/trader/recommendation/application/pipeline/freeze_publish/read_only_queries.py#L358) · [行更新](../src/trader/web/static/dashboard.js#L1014) | 同一席位的行情与结算只投影一次，两数组按各自顺序输出。历史表最多六席，可按行的完整展示内容更新。验收静价下结算、报价过期和两个数组的同股一致性。 |
| P2 · 冻结日期读失败显示为“本月没有冻结记录” | 读目录异常被转成空元组，HTTP 正常返回空日期，浏览器采用成功空月份文案，用户无法区分故障与确实无冻结。[日期查询](../src/trader/recommendation/application/pipeline/freeze_publish/read_only_queries.py#L433) · [日历展示](../src/trader/web/static/dashboard.js#L469) | 返回可识别的读取失败，复用页面暂不可用状态，验证真正空月份、暂时失败及恢复。 |
| P2 · 下载启动依赖全套训练配置 | `sync history` 调用全工程配置校验，第一步加载 V5 训练设置。配置隔离副本仅缺 `training.json`，保留真实 CLI 和配置解析，替代磁盘选择及下载执行，结果退出码 2、`configuration_invalid`、下载执行零次。[下载入口](../src/trader/entrypoints/cli.py#L189) · [全量校验](../src/trader/bootstrap.py#L392) | 下载入口按目标组装所需配置，显式 `validate-config` 继续检查全工程。分别验训练配置损坏时下载仍可启动、下载配置损坏时按项报错。 |

**P2 · 同一组公司公告事实可生成不同内容摘要。** 对同一股票、范围、原因和公告证据，数据库读回的标准说明与新采集的说明可以不同。领域归并按整个对象去重，再按不含说明的业务键排序，持久层则按业务键只留一行。将同一输入交给正式归并函数，五个独立进程只改变 Python 哈希种子，事实摘要出现两种结果。发布身份包含这组事实。建议归并、持久化和计算摘要统一使用业务键，保留首次发现时间，验证不同种子及落库读回的结果一致。本次复现的是领域事实摘要。[归并](../src/trader/download/domain/company_announcement_normalization.py#L71) · [唯一约束](../src/trader/download/infra/company_facts_schema.py#L111) · [发布身份输入](../src/trader/download/infra/company_facts_index.py#L303)

### 性能证据与测量优先级

- **历史页持续重复读库，优先测。** 活跃历史页每 3 秒轮询。每次查询所选冻结后又枚举最近最多 31 个日期，逐日打开只读连接、校验结构并解码冻结以生成摘要。按 31 日齐全、每分钟完成 20 次请求算，单标签约有 620 次摘要记录加载，另有所选日与结算读取。这是调用次数推算。建议按冻结与结算变动刷新摘要，在同份历史上比较连接数、解码次数、请求 p95 和 HDD I/O，并核对新结算及时可见。[页面轮询](../src/trader/web/static/dashboard.js#L227) · [摘要枚举](../src/trader/recommendation/infra/persistence/outcome_evidence_index.py#L435) · [单日读取](../src/trader/recommendation/infra/persistence/freeze_records.py#L279)
- **下载 ST 检查点已有组件成本基线。** 既有五组 1,024 股 SQLite 夹具中，冷查发生 17 次写事务、锁内核验 8,704 行，累计持写锁中位约 5.85 秒。同日热查供应商请求为零，仍有一次写事务核验 1,024 行。按变化键处理值得沿原队列对照，验最终证据和并发完成顺序，再看同介质整机收益。[原实测及待验项](g_施工进度.md#45-codexc后台承接原d全部性能实测)
- **训练内存准入应验证共享父级额度。** 当前用 cgroup 上限减预留量，未读取该层当前占用。当主机内存富余、父级上限 4 GiB、同组已占 3 GiB、预留 1.5 GiB 时，该项可放行 2.5 GiB，父级实际余量只有 1 GiB。此为公式反例。用隔离的 v1/v2 层级验证共享占用、避免与本进程已有预约重复扣减，再测内存压力。[容量计算](../src/trader/training/infra/memory_admission.py#L45)
- **多档服务重复创建 Web 应用。** 默认四档各构建一份 Flask 应用，组合后再创建一份对外应用。每次均读静态资源、计算摘要并加载模板。可使档位装配只返回业务服务，对外应用统一创建一次。影响范围是启动与常驻资源，尚无整机耗时或 RSS 对照。[档位装配](../src/trader/bootstrap.py#L934) · [对外应用](../src/trader/bootstrap.py#L1042) · [资源加载](../src/trader/web/app.py#L28)

### 命名、职责与验证边界

- `_rank_board_candidates` 检查评分输入与可靠性后按股票代码排序，`candidate_rank` 实际记录遍历序号。真正的板内本地分排名在 `_rank_local_candidates`。建议前者用 `_eligible_board_codes`，在追踪展示区分“候选处理顺序”和“板内排名”。[候选代码](../src/trader/recommendation/domain/selection/scored_selection.py#L678) · [板内排名](../src/trader/recommendation/domain/selection/scored_selection.py#L846)
- D25 的训练标签和历史收益字段都使用 `TomorrowCloseGain` 表示命中、未中、待结算。共享结果类型可称 `TargetOutcome`，两个策略继续分别计算各自的目标窗口。[D25 训练标签](../src/trader/training/infra/d25/labels.py#L30) · [历史字段](../src/trader/recommendation/application/pipeline/freeze_publish/read_only_queries.py#L173)
- 八项定向合同中，产品依赖方向、导入时无环、领域外部 I/O 与时钟、交付层供应商依赖、源码行数和公共类名唯一性通过。执行资源所有权检查发现两处 D25 构建 `ShanghaiClock`，宜在组合根统一注入已就绪的时钟。职责命名检查发现质押审计脚本的 `stored_ratio` 和 `archive`，可按其含义改为登记比例及 ZIP 文件对象。此类调整优先级低于上述业务恢复问题。[D25 时钟](../src/trader/training/infra/d25/training.py#L153) · [V1 时钟](../src/trader/training/infra/d25/v1/probability.py#L77) · [质押审计](../scripts/download/company/company_pledge_register_audit.py#L42)
- 本次采用静态调用追踪、定向合同和内存／临时配置夹具。全量回归、真实桌面、整机性能、正式训练和发布仍以各自既有专项证据为准。

## 21. 全工程架构、运行行为与桌面看板复核（2026-12-01）

审查基线为 `Afuture@9e03c00c`。从已提交源码的隔离副本核对下载、训练、荐股、组合根、HTTP、浏览器和验收工具。工作区另有并行的公司资料改动，本节结论针对上述提交。三大业务的依赖方向、导入时无环、领域层 I/O 与时钟约束、组合根与执行资源所有权、交付层供应商依赖、源码行数以及 Web 工厂共 9 项定向检查通过。现有业务划分可以保留，优先修复不同入口对“已发布”和“已完成”的判断。

### 21.1 会改变业务输入的两项 P1

| 问题 | 可复验的影响 | 修复与验收 |
| --- | --- | --- |
| 并发同步可让已有曾 ST 证据的股票重新进入正式参考 | 同日任务 A 先取到 `clear`，任务 B 得到 `ever_st` 并先发布，A 完成行业准备后再发布。两股临时 SQLite 样本中，永久证据表仍是 `ever_st`，当前参考和此后的按时点读取却都是 `clear`，该股重新进入合格总体。 | 在切换正式参考的写事务中核对该批所用的永久证据。源证据已变时重新准备受影响的资格和行业输入。回归覆盖并发相反完成顺序，原历史快照可按原身份读取，`unknown` 继续放行并保留未核实标记。[准备与发布](../src/trader/download/application/prepare_reference.py#L119) · [正式指针](../src/trader/download/infra/reference_index.py#L196) |
| 两个训练入口都能打开缺少 SHA-256 封签的历史控制库 | 在临时目录正式发布序号 1，仅移走 `catalog.sqlite3.sha256`。下载的正式快照读取器报 `history_control_invalid`，Tomorrow 和 D25 的正常训练输入读取器仍成功打开这一代。训练入口外层的加锁和重整检查没有补上验签。 | 让两个入口复用下载侧对控制库封签和正式序号的校验，继续沿用年度价格分区各自的校验。用同一代的完好、缺失和不匹配封签核对三个入口，拒收发生在拟合前。[正式快照读取](../src/trader/download/infra/history_snapshot_inspection.py#L60) · [Tomorrow](../src/trader/training/infra/tomorrow/training.py#L180) · [D25](../src/trader/training/infra/history/history_training_input.py#L148) |

### 21.2 功能与恢复

| 优先级 | 问题与证据 | 验收条件 |
| --- | --- | --- |
| P2 | 15:00 无合格快照时，真实冻结协调器返回 `no_eligible_freeze`，适配器正常返回。临时冻结库无正式记录，调度的正常返回分支却将该冻结点记为完成。 | 无合格快照应留下错过原因并保留合法盘后补冻机会。分别验证已有正式记录的幂等成功、Shadow 的预期跳过和索引冲突的失败原因。[结果转译](../src/trader/recommendation/application/pipeline/freeze_publish/runtime_adapters.py#L138) · [完成标记](../src/trader/recommendation/application/runtime/close_control.py#L196) |
| P2 | 15:10 只有 14:59 行情且没有到期收益目标时，结算夹具的日基准仍为空，适配器却因待重试目标数为零而正常返回。调度随后跳过当天已完成的收盘结算。 | 将“没有到期目标”和“已取得当日基准”分别表示。验证迟到有效收盘数据能补齐缺口，已有日基准按原身份保留。[基准计算](../src/trader/recommendation/application/outcome_settlement.py#L55) · [结算结果转译](../src/trader/recommendation/application/outcome_settlement.py#L161) · [调度](../src/trader/recommendation/application/runtime/close_control.py#L275) |
| P2 | 质押、解禁来源的总体外股票跨页重复时可以漏抓。临时 SQLite 第一页含 500 个键，第二页重复前页末尾的总体外键并挤掉一个合格股，系统确认 2/2 页、501/501 行并关闭游标。该股观测缺失。 | 在总体筛选前验证原始来源的跨页边界，同时保留总体外股票的正常过滤。重复页不得结清，重试拿到合法尾页后才关闭游标。[页接纳与恢复](../src/trader/download/infra/company_sync_inputs.py#L120) |
| P2 | 参考内容同日按 A、B、A 成功返回时，已有内容直接返回，当前和按时点读取仍指向 B。隔离样本中 09:00 无行业、11:00 有行业、14:00 行业准备失败，最后一次同步取得无行业参考，15:00 读回的仍是 11:00 参考。 | 明确行业失败时使用哪份参考，让调用方返回值、当前指针和按时点查询一致。内容去重仍可保留，连续重复与中间出现其它内容均应覆盖。[重复发布](../src/trader/download/infra/reference_index.py#L132) · [按时点读取](../src/trader/download/infra/reference_index.py#L220) |
| P2 | Tomorrow 模型已经无法按当前训练合同加载，看板仍可提示重启。在内存中将 V3 的 `fit_dates` 增加一天，启动读取器报 `tomorrow_probability_training_contract_mismatch`，发布观察器仍认定磁盘模型可用并得出 `restart_required=true`。 | 轻量状态读取与启动加载共用训练合同判定。在同一件旧工件上区分需要重训、需要重启、正在发布，状态轮询继续只读有界元数据。[启动校验](../src/trader/training/infra/tomorrow/probability_model.py#L255) · [轻量观察](../src/trader/training/infra/tomorrow/probability_model.py#L328) · [重启提示](../src/trader/training/domain/model_publication.py#L43) |

### 21.3 Web 展示与验收

- **P2，运行状态读取失败会中断仍可用的看板。** 让正式 Flask 路由的状态提供者抛出 `RuntimeError`，响应为 HTTP 200、`status=degraded`、`runtime_started=true`、`runtime_version=null`。把同一响应交给页面实际校验函数，得到 `status_shape_invalid`。页面随后显示“服务数据结构不一致，请刷新页面”，并关闭 SSE。应将状态暂不可读显示为降级，保留最近有效榜单和事件连接。用单次失败后恢复、真正结构错误两种响应分别验证。[HTTP 响应](../src/trader/http_api/handlers/product_handler.py#L274) · [页面校验](../src/trader/web/static/release_contract.js#L6) · [页面处理](../src/trader/web/static/dashboard.js#L1174)
- **P2，同股详情刷新会丢失公告。** 推荐整批或单次替换触发详情重绘。在 Chrome 中用生产详情渲染、取公告与重绘函数，保持股票和证据 ID 不变，在请求完成前重绘，原按钮脱离 DOM，成功响应被丢弃。请求完成后重绘，已经显示的公告也消失。应以档位、股票及证据身份保存读取状态，仅更新受影响的详情字段。同时覆盖切换股票或证据后旧响应迟到的场景。[推荐更新](../src/trader/web/static/dashboard.js#L1300) · [公告读取](../src/trader/web/static/dashboard.js#L1033) · [详情重绘](../src/trader/web/static/dashboard.js#L1080)
- **P3，桌面验收有两条失效的文案断言。** 在本机 Chrome 123 隔离夹具中，三种样本均渲染 11 列及详情。V1 同时显示“模型 97.00”和“本地 92.00”，诊断仍要求旧的“本地/模型”连写。无账本样本显示“加减分暂无”，诊断匹配“无加减分明细”。应分别断言模型分、本地分的标签和值，以及缺账本状态。保留原有列数、详情及几何检查。现有桌面诊断实际返回失败，Node 看板状态合同通过。[桌面诊断](../scripts/recommendation/web/company_ledger_browser.py#L99) · [分数渲染](../src/trader/web/static/render.js#L410)

### 21.4 性能、模块职责与命名

| 优先级 | 证据与改进方向 |
| --- | --- |
| P2 · 调度主锁 | 持久分配器每次申请一块默认 1,048,576 个发布号。重启后新发布号可能远高于新进程请求号，调度器在共享锁中逐次加 2 追赶。真实内存索引和请求生成函数的单次组件观测中，当前号为 10,485,761、104,857,601 时分别约 235 毫秒和 2.40 秒。可按差值直接算出严格大于当前号且奇偶性一致的下一个请求号。先验证两策略、相等、奇偶边界及重启，再沿原性能队列比较锁持有时间和整轮延迟。[持久号](../src/trader/recommendation/infra/persistence/publication_sequence.py#L35) · [调度主锁](../src/trader/recommendation/application/runtime/scheduler_runtime.py#L869) |
| 待测 · ST 检查点 | 分批检查点反复排序累计证据，写事务又读取和核验整份现存 ST 证据。同日热缓存命中也经过最终写入入口。应先在同规模总体比较冷、热命中时的校验行数、事务数和持锁时长，再决定是否只校验本批变化键。复用前必须通过 21.1 的永久证据并发反例。训练并行、缓存和整轮 CPU/RSS/I/O 继续沿既有 P 号在同介质、同输入上实测。[采集检查点](../src/trader/download/infra/history_st_source.py#L113) · [写事务](../src/trader/download/infra/reference_index.py#L86) · [原性能队列](g_施工进度.md#45-codexc后台承接原d全部性能实测) |
| P3 · 路由与展示职责 | `page_routes.py` 转出 `RegisterRoutes`，同时定义没有活动调用者的 `RegisterPageRoutes`。真正的注册函数和大部分状态投影均在 1,020 行的 `product_handler.py`，三处测试还引用转发文件路径。可让 Web 工厂直接调用唯一注册入口，公开状态字段投影归入现有 HTTP response 目录，并同步调整验证实际依赖边界的测试。保留 `bootstrap.py` 唯一组合根及 Web 工厂无副作用合同。[转发入口](https://github.com/373699756/trader/blob/9e03c00c/src/trader/http_api/routes/page_routes.py#L7) · [实际注册](../src/trader/http_api/handlers/product_handler.py#L49) · [路径断言](../tests/system/architecture/contract/test_business_boundaries.py#L383) |
| P3 · 命名 | 沪深交易所正式股票名单构造 `BaoStockSecurity`，实际源标识为 `exchange_security_master`。建议把共用证券身份命名为供应商中立的业务类型，将 BaoStock 的协议代码转换留在相应边界，核对内容摘要与历史身份后再改。D25 共用历史输入的类注释仍称 V3 专用，四档入口实际均可调用，可直接按真实消费者校正。[正式名单](../src/trader/download/infra/exchange_security_universe.py#L58) · [证券类型](../src/trader/download/domain/baostock_daily.py#L117) · [训练输入](../src/trader/training/infra/history/history_training_input.py#L118) |

本次使用静态调用链、隔离数据库、实际读写入口、Flask 测试客户端、Node 及本机 Chrome 组件夹具。未运行全仓功能回归、真实同步、模型拟合、完整交易时段桌面验收或整机性能作业。上述耗时仅说明序号差距对该循环的影响。建议先修 21.1 两处发布边界，再修收盘结果判定与 Web 降级。模块整理和候选性能实测可独立排期。

12月2日复验以上反例。并发 ST 更新、参考重复生效及锁等待跨截止、训练缺封签和序号不符、收盘漏冻与基准晚到、公司跨页漏股和看板刷新均有修复及定向回归。调度请求已按差值分配，ST 检查点已取得冷／热基线。现行实现、验证范围和性能待验项见[阶段387](g_施工进度.md#阶段387落实全仓工程审查)及[性能队列](g_施工进度.md#45-codexc后台承接原d全部性能实测)。

## 22. 九份文档与现行实现核对（2026-11-27）

基线 `fd39a3ec`，范围为导航及 a–h。已把下列问题改入对应正文。依据包括生产入口、本机八个模型的元数据、公司来源库和正式库的表结构，以及第4.2节已有的盘中与收盘记录。

| 原问题 | 已修正的口径与依据 |
| --- | --- |
| Tomorrow 与 D25 混用特征、成本门、排序和结算 | c、e 按策略说明。Tomorrow V1/V2/V3 使用信号日六项特征，V5 再用 60×6 个序列值，按本档次日达标概率选席。D25 先核独立收益预测的扣成本净超额，V1/V5 按模型百分位，V2/V3 按本地分。c 列出八个目标阈值。当前 D25 在第五个交易日取得四期证据后，每席写一条达标结果，旧逐期结算沿原身份读取。[Tomorrow 特征](../src/trader/recommendation/domain/market/tomorrow_probability.py) [结算写入](../src/trader/recommendation/infra/persistence/outcome_evidence_index.py) [目标配置](../config/selection.json) |
| V1 D25 排名分、概率和动作易混读 | b、c、e 说明同一原始分怎样产生排名百分位及校准概率，另列本地分和风险怎样决定动作。斜率无效时固定为 1 并重估截距。现有工件只保存最终系数，从页面或系数值无法单独确认某次训练是否触发该分支，须查对应训练日志。[校准](../src/trader/training/infra/d25/v1/probability.py) [模型输出](../src/trader/training/infra/d25/probability_model.py) [网页显示](../src/trader/web/static/render.js) |
| 单档失败被概括为整轮作废 | a、c、h 对齐 b 的发布行为。共享输入失败或整轮超时保留上一批，单档评分失败可与其它就绪结果一起发布其状态。有旧结果标 retained，缺结果标 unavailable，旧结果不能作为本轮新冻结。[发布路径](../src/trader/recommendation/application/runtime/cycle_execution.py) |
| 两策略的行业依赖、扫描次数和工件记录混写 | a、b、e、h 区分单训 Tomorrow、单训 D25 及合训。首次读取取决于样本组。e 区分正式与研究的实现摘要、D25 的 probability_publication 字段、V5 配置解析范围与生产 10 轮要求，以及旧实验 1 线程和随仓请求 2 线程。[训练入口](../src/trader/training/infra/selected_training.py) [工件身份](../src/trader/training/infra/implementation_identity.py) [D25 读取器](../src/trader/training/infra/d25/model_document.py) |
| 下载命令、字段及线程参数与普通同步不符 | 导航、a、b、d、h 区分历史、公司、年度公告补采和独立短窗诊断。d 修正正常财务请求的 15 个字段、财务观测三项主键、参考完成时间及索引、复权重建锚日和 67 个配置叶子。公司处理、OCR、批次和间隔按正常入口的实际消费者说明。[启动器](../run.sh) [财务来源](../src/trader/download/infra/company_structured_source.py) [财务主键](../src/trader/download/infra/company_financial_observations.py) [公司派发](../src/trader/download/application/company_sync.py) |
| 行情、API、页面和工具的排障说明有误 | b、c 标明东财分时使用 candidate_timeout_seconds。b 补入历史月份行情配置、公司公告查询和月份登记接口，说明榜单返回已发布席位、页面内更新保留选择、整页重载恢复默认视图。工具清单直接指向实际目录。[组合根](../src/trader/bootstrap.py) [HTTP 路由](../src/trader/http_api/handlers/product_handler.py) [页面初始化](../src/trader/web/static/dashboard.js) [工具目录](../scripts/core/catalog.py) |
| 导航指向旧审核，台账仍将本机 D25 四档入榜列为待验 | 导航改为人工审核入口。g 第4.2、4.3节注明 11月27日本机盘中八榜与 D25 四档收盘补冻已核。严格新鲜的连续五轮及成熟收益仍待实测。[施工证据](g_施工进度.md#42-任务a真实荐股采用与整链验收281) |

源码中 `EastmoneyCompanySource.financial_observations` 的方法注释仍称生产请求 11 列。同一方法实际用 `COMPANY_FINANCIAL_SOURCE_COLUMNS` 拼装 15 列请求，d 第5章已按实际请求修订。[方法与请求字段](../src/trader/download/infra/company_structured_source.py#L274)

## 20. 全仓业务边界与命名可读性（2026-11-27）

审查基线 `14f48830`。下载、训练、荐股已有独立目录和用例，Web 工厂及 HTTP 交付也有独立边界。定向检查通过了包的导入方向、导入时循环、领域层外部 I/O 与时钟、执行资源构造、交付层供应商依赖、训练应用边界、四档策略目录和源码 1,500 行上限。业务运行仍有下面可以复现的问题。

### 20.1 优先修复的业务与模块边界

| 优先级 | 问题与实际影响 | 证据和验收条件 |
| --- | --- | --- |
| P1 | 一条旧冻结记录能阻断后续交易日的结算。日期查询按升序返回全部已提交记录，逐日扫描调用严格的当前记录读取器。异常发生时整次扫描退出，游标也到不了下一天。 | 在临时目录用 SQLite 备份复制本机 V1 冻结库，分别调用 Tomorrow、D25 的待结算入口各两次，四次均因旧记录中的 `schema_version` 引发 `FreezeRecordUnavailableError`。11 月 27 日两条当前记录本身均可严格解码。需在历史身份与当前结算输入的边界处理：旧记录继续可追溯，其失败原因可见，合法的新日记录仍可进入结算。回归应混放两种日期，保护原冻结字节。[日期枚举](../src/trader/recommendation/infra/persistence/freeze_records.py#L323) [逐日扫描](../src/trader/recommendation/infra/persistence/outcome_evidence_index.py#L217) |
| P2 | 总结算成功可以把 D25 单独的失败标成“已恢复”，同时状态里仍留着 D25 错误码。单策略结算成功本身又缺少对应的恢复通知。页面可能同时给出相反的判断。 | 内存反例只登记 D25 错误，再按总结算成功路径调用 `resolve(strategy=None, stages={"settlement"})`，同一快照的最近错误为 `recovered`，策略错误码仍在。应区分“系统这一项”和“所有策略”，分别验证系统成功、同策略成功和其他策略成功。[结算回调](../src/trader/recommendation/application/runtime/close_control.py#L247) [恢复匹配](../src/trader/recommendation/application/runtime/runtime_issues.py#L75) |
| P2 | `validate-config` 的配置检查分散在入口和三个业务的具体加载器。入口只包住第一段配置读取，后续配置无效时会抛异常，命令调用方拿不到结构化失败结果。 | 配置隔离副本只缺 `training.json` 时，从公开 CLI 的 `Main` 进入，抛出未捕获的 `ConfigurationError`，标准输出为空。应经组合根调用统一校验用例，并让各业务配置失败都返回可解析的失败结果。需要同时验证无效运行配置、无效训练配置和有效配置。[入口异常范围](../src/trader/entrypoints/cli.py#L130) [跨业务加载](../src/trader/entrypoints/cli.py#L403) |

### 20.2 名称是否专业、简洁、易懂

判断顺序为业务含义准确、第一次看到能辨认职责、在当前上下文中消除多余词。项目的禁用词属于明确规则，表中的其余改名是审查建议。公开命令、HTTP 字段及已发布内容身份须按各自合同处理。

| 现名 | 读者会遇到什么问题 | 建议 |
| --- | --- | --- |
| `sync compnay fill` | 日常命令用 `company`，同一业务的年度补采却必须拼成 `compnay`。按正常英语输入 `sync company fill` 会被拒绝。Bash、PowerShell、CLI、文档和测试均采用了这一拼法。 | 从使用者角度推荐 `sync company fill`。现拼法是已发布的命令合同，更名需明确授权并一次切换全部入口和文档。[Bash](../run.sh#L58) [PowerShell](../run.ps1#L56) [CLI](../src/trader/entrypoints/cli.py#L107) |
| `StderrTomorrowTrainingProgress`、`TomorrowTrainingProgress` | 前者同样输出 `train d25` 进度，后者也携带 D25 策略。名称会让维护者误以为 D25 还有另一套实现。 | 共享终端输出器可称 `TrainingProgressPrinter`，共享事件可称 `TrainingProgress`。仅 Tomorrow 使用的模型和算法保留策略名。[入口](../src/trader/entrypoints/cli.py#L327) [进度对象](../src/trader/training/application/tomorrow_training.py#L135) |
| `history-automation-status` | 名称暗示历史下载自动化，实际调用 `ExecuteTrainingReminderStatus`，读取已保存的训练到期与提醒状态。用户难以按“训练提醒”找到它。 | 公开命令可考虑 `training-reminder-status`，帮助文字直说“查看训练到期与提醒状态”。[命令分派](../src/trader/entrypoints/cli.py#L141) [业务用例](../src/trader/training/domain/training_reminder.py#L140) |
| 公司源 `success_count`、`error_count` | 前者统计已读取证券行，后者统计这些行里带来源问题的证券，两者会重叠。本机曾同时报告 4,401 和 4,401。用户容易把它读成互斥的下载成功数和失败数。 | 首先在诊断展示中写“已读取证券数”和“其中带来源问题的证券数”，明确分母。若改变公共字段，再核对所有数据源和 API 消费者。[计数定义](../src/trader/recommendation/infra/market_data/published_company_research.py#L549) [HTTP 投影](../src/trader/http_api/handlers/product_handler.py#L566) |
| `CompanyDownloadStore`、`SQLiteCompanySyncInputStore`、`StoredCompanyFieldResults` | 均命中仓库禁用词，且三个“存储”含义不同，分别是库角色、SQLite 读写对象、正式事务读出的结果。 | 可分别命名为 `CompanyDatabaseRole`、`SQLiteCompanySyncInputs`、`PublishedCompanyFieldResults`。需同步更新 CLI、同步编排和字段准备消费者，并核对源码摘要参与字段重证的影响。[库角色](../src/trader/download/domain/company_evidence.py#L26) [同步输入](../src/trader/download/infra/company_sync_inputs.py#L32) [正式结果与规则摘要](../src/trader/download/infra/company_field_publication.py#L40) |
| `HistoryPartitionRepackPartitionEvidence` | 同一个类名写了两次 `Partition`。字段描述单个历史分区重整前后的行数与摘要。 | `HistoryRepackPartitionEvidence` 可保留“历史重整、分区、证据”三个必要含义。此项属于可读性建议。[类型定义](../src/trader/download/infra/history_partition_repack_state.py#L35) |

值得保留的名称包括 `SelectFixedScoredSeats`（固定评分席位）、`DeriveTrainingReminderStatus`（推导训练提醒状态）。它们直接表达动作与业务对象。`D25`、`V1/V2/V3/V5`、`SQLite`、`qfq` 各有确定身份或行业含义，适合保留在代码中，面向用户时可配中文释义。[选席实现](../src/trader/recommendation/domain/risk/scored_fusion.py#L631) [训练提醒](../src/trader/training/domain/training_reminder.py#L140)

### 20.3 范围与验证

11 月 27 日已按本节实施并复核。旧冻结与新日记录混放、分策略恢复、无效配置、命令拼写、公司计数及全仓命名的结果见[阶段 387](g_施工进度.md#阶段387落实全仓工程审查)。以上问题表和下列数字保留审查时的基线。

- 逐文件核对了 827 个产品 Python 文件、192 个脚本和 817 个测试 Python 文件的禁用词，按仓库分词规则排除了既有固定内容字段。共 60 处符号命中，分布在产品 14 个文件的 24 处、脚本 5 个文件的 10 处、测试 15 个文件的 26 处。计数单位是定义位置，同一名字可有多个位置。产品源码中经绝对 `from` 导入跨模块使用的顶层函数，未发现小写或私有前缀；该项未覆盖动态注册和经模块属性访问的调用。
- 15 项定向合同验证中 14 项通过，1 项失败，为仓库的职责命名测试，报告上述 60 处。通过项包括 Web 工厂、公司增量／年度命令路由、当前格式 D25 结算、公共类名唯一性及本节所列架构检查。隔离副本的历史混合结算和配置缺失反例单独核实。此次未执行全量功能回归、真实训练或发布验收。

## 19. 荐股模型、公司资料与看板链路复核（2026-11-26）

11月26日15:12只读核对本机正式公司库。4,401股有供应商财务观测，4,401条正式公司记录中，完整财务、质押、解禁窗口、公告覆盖四项各为0股。东财观测可按采用时点和字段条件进入D25价值、成长、质量子分；最新亏损和公司风险资格另看正式事实。该时点七组模型目录同时有模型和元数据，缺V1 D25。文件计数无法确认运行进程采用或本轮训练终态。服务按启动时的工件评分，后续发布由观察器提示重启。[财务采用](../src/trader/recommendation/domain/market/research.py#L350) [启动加载](../src/trader/bootstrap.py#L605) [发布观察](../src/trader/training/infra/history/history_training_due.py#L626)

| 优先级与问题 | 证据与待验收项 |
| --- | --- |
| P1 · D25盘后补冻可采用15:00后才可用的财务子分 | 固定15:00收盘报价、15:00:05评估及同一供应商报告，仅把进入缓存的时间从14:59:59移到15:00:03。两个夹具都采用质量分10，也都取得正式收盘输入凭据。补冻按请求时刻重读候选，评分按特征时刻选财务，收盘门核验正式公司事实和公告，漏查独立财务观测的可用时刻。应按15:00重选非行情输入，保留迟到的合法收盘报价；回归覆盖晚封签、晚采用和恰在边界三种情况。[候选重读](../src/trader/recommendation/application/pipeline/data_source/source_router.py#L892) [财务取值](../src/trader/recommendation/domain/scoring/scoring.py#L466) [收盘校验](../src/trader/recommendation/application/pipeline/final_selection/freeze_projection.py#L933) |
| P1 · Web重连可错过正式冻结 | 第17章已有草稿5与正式6的反例。当前HTTP请求期间任一档位的缓存引用变化，仍会丢弃整批HTTP响应。应逐头判断日期、正式状态和发布序号，再一次提交整批，并保留同序号的降级原因。[整批合并](../src/trader/web/static/dashboard.js#L683) |
| P2 · Tomorrow盘中概率缺少同时点校准依据 | 四档训练的当日价格和量来自完整日线，盘中推断使用截至当时的高低价、最新价和累计量。页面两种场景都显示“达标概率”。应区分盘中预估与收盘输出；若要解释盘中绝对概率，需用相同时点的历史输入分时段评价校准误差及同时段基线。[训练向量](../src/trader/training/infra/tomorrow/training.py#L460) [线上向量](../src/trader/recommendation/application/pipeline/local_score/tomorrow_probability.py#L145) [页面](../src/trader/web/static/render.js#L293) |
| P2 · 公司风险特征和展示有两处口径错位 | 常驻资料中的事件到期后，夹具按决策时点判断已失效，负面公告因子仍为3，因为它按启动加载时点求有效性。另一个夹具中质押35%、解禁10%均得到风险等级3，覆盖投影却同时为 `known_clear`，详情将其译为“已核：未见风险”。应给事件因子传入本轮决策时刻，并将资料覆盖和风险等级分别投影。复核默认硬门及详情的阈值内、边界、未知三类输入。[事件时钟](../src/trader/recommendation/domain/market/research.py#L576) [覆盖投影](../src/trader/recommendation/domain/market/research.py#L305) [展示文案](../src/trader/web/static/render.js#L755) |
| P2 · 模型加载与预测有可定位的重复工作 | 四档启动各登记一次模型维护，四个观察器都完整检查V2、V3的D25工件。V1 D25在生产预测中还运行旧收益排序树，事件头随后覆盖其排序值。优先复用同一发布代的验读结果，对照已有仅计算净效用与事件排序的回放实现，核候选概率、净效用、排名和席位一致，再计启动I/O与盘中预测耗时。[维护枚举](../src/trader/training/infra/history/history_training_due.py#L499) [档位范围](../src/trader/training/infra/history/history_training_due.py#L609) [V1预测](../src/trader/training/infra/d25/probability_model.py#L136) |
| P2 · 看板状态请求重复遍历全体公司 | 正常四档轮次共用原始市场报价。看板另每15秒请求状态，每次在请求线程重新核全体公司覆盖、解禁及财务时效，再多次汇总。应按资料身份和下个失效时点在轮外更新摘要，验证跨日、多标签页及正常评分并发时的状态一致性、接口延迟和整轮耗时。[共享采集](../src/trader/recommendation/infra/market_data/market_feature_service.py#L259) [页面轮询](../src/trader/web/static/dashboard.js#L222) [状态计算](../src/trader/recommendation/infra/market_data/published_company_research.py#L478) |

11月26日复验上述反例。D25 收盘财务采用覆盖晚封签、晚进入缓存及恰好 15:00。HTTP 与 SSE 乱序、跨日保留、预览重启和同序号重播已做定向回归。公司事件按决策时刻判断，覆盖与实际风险分别展示。四档 H1 点时审计各为 0 股、0 日，现有 H1 只覆盖 15:00。Tomorrow 已区分盘中预估和收盘概率，盘中校准仍需同时段样本。公司覆盖摘要、启动模型验读及 V1 单树候选的对照结果分别见[阶段387](g_施工进度.md#阶段387落实全仓工程审查)。真实六席、成熟收益和全负载性能另验。

## 17. 11月25日代码与问题闭合复核

11月26日核对688613的44条发行人目录项，关联公告标识均为空。编号1225435937的更正公告第1页明确指向4月29日披露的2025年报，列出受影响的毛利率披露。第4页说明其余内容保持。目录可定位说明及更正后年报，单份文件可证明该次更正的范围，截至目标日的完整版本链仍需核验。供应商的最新报告和空值按实际收到的版本记录。[更正公告](https://static.cninfo.com.cn/finalpage/2026-07-22/1225435937.PDF)

以 `1aa70f9e` 的已提交源码做隔离复现。P1–P3表示审查严重度。下表保留原始反例，复验结果另记于表后。

| 优先级及原问题 | 触发条件、实际结果和修复验收 |
| --- | --- |
| P1 · 单策略模型发布恢复（385） | 用可加载的V3 Tomorrow工件，在移走旧策略目录与移入新目录之间让发布子进程硬退出。旧文件仍在 `.v3.tomorrow.replaced.*`，恢复看到档位目录存在即返回，正式路径仍缺模型。D25共用该切换。应在发布锁内识别并验证唯一的策略备份，覆盖上述中断点并确认相邻策略身份。 [目录切换](../src/trader/training/infra/model_bundles/profile_publication.py#L304) [恢复](../src/trader/training/infra/model_bundles/profile_publication.py#L77) |
| P1 · 看板正式冻结与重连（387） | 缓存序号4时发起当前批HTTP请求，期间先收到重播草稿5，随后返回正式冻结6。浏览器因为缓存已变丢弃整个HTTP响应，仍显示草稿5。收盘无正式冻结时，HTTP返回 `not_ready` 后重播盘中草稿又能显示 `ready`。同序号重播还会抹掉HTTP的 `retained/scoring_failed` 提示。应核两种到达顺序、正式状态和失败提示，并保持整批一致。反例涉及页面显示，持久冻结记录未被写入。 [HTTP整批响应](../src/trader/web/static/dashboard.js#L684) [事件判断](../src/trader/web/static/dashboard_patches.js#L27) [收盘读用例](../src/trader/recommendation/application/pipeline/freeze_publish/read_only_queries.py#L449) |
| P1 · D25公司财务回放归因（380） | 固定行情、模型、公司风险和席位输入，只给600001增加当时可用的供应商财务三项评分。V3夹具中基线／风险／财务／组合四组的本地分依次为83.00／66.32／83.00／66.32。财务分随风险组变化，使两类贡献的解释颠倒。回放按是否启用风险选择整个公司上下文，而正式D25评分从该上下文取财务分。应按组独立选择财务来源，验收仅财务变更、仅风险变更及两者同时变更。 [回放](../src/trader/recommendation/application/pipeline/final_selection/company_replay.py#L341) [正式评分](../src/trader/recommendation/domain/scoring/scoring.py#L468) |
| P2 · D25模型重启提示（387） | 配置100bp而磁盘概率工件为200bp时，生产读取器拒绝加载，观察器仍报告磁盘概率就绪、需要重启。应在观察时核对D25目标，让重复重启能如实显示仍缺匹配工件。相同目标下变更概率及Tomorrow变更目标的现有回归通过。 [观察](../src/trader/training/infra/history/history_training_due.py#L699) [加载](../src/trader/training/infra/d25/probability_model.py#L225) |
| P2 · 非交易日预览重启（387） | 新预览进程从序号1开始。旧预览序号9、新预览时间更晚且序号1时，页面仍保留9。应使用已有预览运行身份区分序号所属进程，并复验旧进程迟到事件。 [预览分配](../src/trader/recommendation/application/runtime/run_scope.py#L95) [页面比较](../src/trader/web/static/dashboard_patches.js#L27) |
| P2 · 历史月行情的目录枚举（387） | 逐日冻结读取可跨轮恢复。枚举目录时，四档、双策略、双月的16次 `list_dates` 调用均在检查前执行。各调用推进注入时钟4秒时，10秒配置对应64秒模拟耗时。首个调用触发停止后仍调用15次。应给目录进度也设截止和取消检查。 [月份扫描](../src/trader/recommendation/application/history_quotes.py#L206) |
| P2 · 明确财报更正的目录保留（332／362） | 在同一发行人、保留窗口内放入季报和《关于更正合并利润表的公告》。普通清理后只剩季报。准入会把该标题认作更正并拦截，清理却删除了这条线索。应使明确报表更正经过清理后仍可追溯，并保持原准入结果。此次复现只验证目录丢失。 [保留与准入](../src/trader/download/infra/company_financial_publication.py#L38) |
| P2 · 第16章的ROE歧义 | 合法三行ROE后再放一条9.99的冲突行，仅将该行的“加权平均净资产收益率”标签拆成两行或插入空格，实际仍取11.66。完整连续标签的重复行已能拒绝。应让重复检查与字段解析识别相同的标签排版，并保留两份原三行样例的累计值回归。 [重复标签判断](../src/trader/download/domain/company_financial_report.py#L186) |
| P2 · 第16章的SQLite回执红测 | 测试以默认可写模式打开正式库，公共连接只在只读模式启用SQLite URI，本机在 `ATTACH file:…?mode=ro` 时报错。仅给审计传入按生产方式打开的只读连接，原用例后续断言全部通过。生产式只读组件用例也通过。阶段392已将写入准备与只读审计分开，保留原回执和边界断言。 [测试连接](../tests/download/company/unit/test_company_financial_admission.py#L162) [生产入口](../scripts/download/company/company_publication_audit.py#L212) |
| P3 · Company行业进度（387） | Company跳过行业网络刷新后返回缓存的全部证券，当期可投总体变化时仍按两组的行数相减。在1只当前证券、2条缓存记录的夹具中显示“准备完成 2/1 股，缺分类 -1 股”。应按当前证券代码交集计数。 [缓存回调](../src/trader/bootstrap.py#L311) [进度计算](../src/trader/download/application/prepare_reference.py#L94) |

11月26日复验了公司财报更正目录保留、跨行重复 ROE 标签拒收和发行人凭据只读 SQLite 审计。对应71项定向用例通过。D25回放已独立选择风险输入和财务输入，单独改变财务的夹具只在财务、组合两组改变席位。真实个股已验证生产子分，正式席位和成熟收益沿380继续核验。

## 15. 全仓工程审查（2026-11-25）

原审查基线 `309b7829`。第17章补充首批修复后的反例；以下为其它仍需核对的方向。

| 待核问题 | 判断与下一步 |
| --- | --- |
| Company字段复核与账本扫描 | 核单篇公告后的局部重证、覆盖／规则变化和原风险保全。账本索引的内存样本以33,280行得到同一512计数，SQLite每百条虚拟机指令回调1,003→16；待核实际读／写、体积及账本逐行保全。 [字段水位](../src/trader/download/infra/company_sync_runtime.py#L333) [账本预约](../src/trader/download/infra/company_sync_journal.py#L330) |
| 收盘结算与历史Web | 每头64日满六席时，仅已结算检查上限3,072次会话；核按窗批读及相同正式历史身份。历史轮询每3秒重算投影，复验冻结／结算缓存失效、独立行情刷新及新记录可见性。 [收盘调度](../src/trader/recommendation/application/runtime/close_control.py#L225) [历史读用例](../src/trader/recommendation/application/pipeline/freeze_publish/read_only_queries.py#L315) |
| 训练与启动维护 | 概率矩阵、目录封签和同代模型文件读取已有首批实现。核最大行业RSS、换页、真实概率拟合进度、重复维护验读及两策略训练重叠。核收益单头已落盘与概率未就绪分别报告。 [D25训练](../src/trader/training/infra/d25/training.py#L73) [训练编排](../src/trader/training/infra/selected_training.py#L205) |
| 组合根与剩余旧路径 | 多档已经共享解析后的运行／策略配置，独立 `sync company fill` 和闲置overlay已清。继续核具名装配职责、仅测试使用的 `QfqUpdateRunner`、显式研究训练分支用途及其消费者。收敛前保留严格工件摘要和实际仍有用途的测试入口。 [组合根](../src/trader/bootstrap.py) |
| 真实输入及质量 | 继续核29项财务的发行人版本、质押分母和总体、完整解禁窗口、八组实际工件采用、V5 D25概率质量及成熟收益。各项实际输入、断点和回执见[施工进度](g_施工进度.md#1-待完成任务)。 |

性能按原P号核同输入和整轮资源。各业务的确认条件见[唯一性能队列](g_施工进度.md#45-codexc后台承接原d全部性能实测)。

## 2. 按业务人工问答

| 复核问题 | 核对依据 |
| --- | --- |
| 荐股为何缺席、降级或回退？ | 对齐输入、模型、总体、资格、六席、动作、整批发布、API/SSE和页面。保留差异原因及来源年龄，盘中、预览和正式冻结按各自身份核对。 [评分设计](c_评分设计.md) |
| 公告正文完成后为何仍缺字段？ | 逐项核证券／主体、原件、时点、适用分母、单位、返回值和发布回执。区分未披露、缺原件、不适用、漏提、错绑及待核。 [下载设计](d_下载设计.md) |
| 训练是否真正复用、节省总耗时？ | 查每个头的封存样本、成熟日、输入及工件身份。固定算法与目标，分别核首次、重拟合、全工件命中和取消，V5沿10轮。 [训练设计](e_训练设计.md) |
| 修改能否采用？ | 列实际调用者、资源边界、现场资料与关闭证据。收益查独立点时及一次留出，性能查同介质同输入，平台查对应实机。 [系统设计](b_系统设计.md#10-性能与交付证据) |

## 已复核问题与历史入口

### 18. 八头标签、校准和排序复核（2026-11-26）

| 问题 | 代码结论与证据 |
| --- | --- |
| 两种达标要求用什么价格算？ | 默认 Tomorrow 比较下一市场交易日可比收盘是否上涨至少 5%。D25 比较 D+2 至 D+5 相对同一信号日收盘的四个累计涨跌幅均值是否至少 1%。恰到阈值两者均命中。[目标定义](c_评分设计.md) |
| 为何留最近 20 个成熟日？ | 生产 Tomorrow 先用完整拟合窗口学习排序或分类，再用这 20 日的最新已知标签把固定模型输出映射为概率。另一套诊断权重有自己的校准和评价窗口。校准是否改善真实收益仍待后续观察。[日期与工件](e_训练设计.md#1-输入固定双头独立) |
| D25 V1 如何判断训练学到的东西？ | 比较事件头与拟合期正例率在同一验证集上的 Brier 分数，并核覆盖、成熟标签和日期。当时入围使用独立收益预测扣成本，排序使用事件树。现行 V1 使用 Logistic 核验概率，按本地分选席。[评分与排序](c_评分设计.md#7-第6层达标预测与四档差异) |

### 15.4 接续复核回答（2026-11-25）

`10310df2` 的夹具复验覆盖SSE名额回收、已就绪批次拒绝较低序号、同目标下D25概率变动、Tomorrow目标变化及月份逐日扫描续传。阶段387还修复入口接线及严格模型实现识别。原生SQLite调用检查在晚间复核通过，原26处为旧基线。各问题的剩余边界见第17章。

### 16. 原有财报修改是否保留（2026-11-25）

`1aa70f9e` 单独交付季报跨行ROE支持，两份原夹具取得11.66及16.41。解析、准入和发布61项中60项通过，剩余发行人凭据SQLite审计在旧基线同样失败。晚间复现的断行重复标签与审计连接均见第17章。

### 14. 全仓旧格式和旧入口审查

阶段386已清理旧年库游标、旧Company路径、训练转发与检查点回退、旧命令、报价重映射和冻结字节入口。原历史记录、请求账本和当前发布校验保留自身含义。 [阶段386](g_施工进度.md#51-已交付索引)

### 13. 下载、训练字段到荐股准确性Review（2026-11-15）

374修复Q36 BaoStock百分点单位、Q37确认停牌qfq估值、Q38前20个完成日均额、Q39 V1行业总体及Q26旧reader。375补财报年龄与Tencent可核原始值。存量影响范围、活动采用和实际收益需各自取证。

### 12. 旧欠项当前验收（2026-11-10）

用户已验收history／qfq下载功能。281在同日核实八头scheduled冻结、冷恢复和三种盘后在途退出。旧风险24保留／44待核属于当期观察，其原报告后续不可取得。 [阶段记录](g_施工进度.md#51-已交付索引)

### 7. 实时荐股输入与准确性复核（2026-11-08）

Q29–Q35对应最新利润硬门、财报年龄、完成日窗口、硬门重放分母、停牌Amihud、训练到期及新资料提示。360、375和387分别保存实现和回执。

### 6.2 确认的代码缺口与新增反例

353原九条关闭／取消、IPC、材料、幂等、previous和历史ETag问题有对应交付证据。真实平台和资源范围查原回执。

### 1. 旧 TODO 与补充要求

| 原问题 | 判断、证据及复核依据 |
| --- | --- |
| Q01 哪些慢资料可提前准备？ | 证券、日历、行业、完成日历史、公司事实、模型和历史基础量可预备。报价、分钟及本轮横截面使用实际轮次输入。按P15/P28/P37检查真实调用和来源年龄。 |
| Q02 流程图是否正常显示？ | 阶段321曾用Chrome 123与Mermaid 10.9.3渲染11图。重画的评分主图有18节点、19边。变更后的图以实际渲染取证。 |
| Q03 V5为何没有六只推荐？ | 每个短线策略与档位独立选席，最多六席，动作可为推荐、关注或回避。资格门、板限和合法空榜见评分设计。Long独立。沿281/P26核实际名单与发布身份。 |
| Q04 能否移除当日过热线？ | 变更会改变资格总体和风险。沿P19/P31用同输入、同成本的独立对照评价净收益和严重亏损。 |
| Q05 亏损财报从哪里取？ | 荐股消费正式公司事实。最新披露利润与旧完整财务视图分别核对，见Q29。沿P20/P28/P36核实际来源、披露时点和消费者。 |
| Q06 公告风险和未来解禁从哪里取？ | 下载发布的目录、事件和解禁资料提供证据。风险需核同案持续状态，解禁核未来180日覆盖，沿P20/P35/P40逐项读回。 |
| Q07 公司字段增多后要重写两级过滤吗？ | 对照字段适用性、硬门、软扣、动作及缺失例子，判断重复、不可达和漏用。沿P19/P20/P25核对。 |
| Q08 评分缺字段怎么处理？ | 核模型与本地必需、缺失扣分、待核风险和仅展示字段各自的处理。模型必需缺失走资格门，未知风险保留未知。沿P21/P22/P24/P25核终态。 |
| Q09 拥挤扣分是否过重？ | 沿P25/P31拆分收益、风险及重复扣分贡献，用独立对照评价参数。 |
| Q10 评分优化讨论放在哪里？ | 原 `score.md` 六条主线已归入评分设计第15章。按原P31/P69核候选、成本和独立确认、留出、前瞻证据。 |
| Q11 公司资料一年窗口是否合适？ | 按最新财务、有效事件、未解除风险及未来日程确定适用资料集合。目录覆盖与逐篇正文获取分别核验，见P35/P39/P40。 |
| Q12 下载和解析失败怎样恢复？ | History与Company沿各自正常同步入口续传。核任务键、失败原因、来源身份、冷却及已提交资料，分别观察下载、入库和正式发布，见P33/P38/P41/P42。 |
| Q13 旧资料补采会覆盖最新事实吗？ | 以披露时间、同一报告期修订及同案关联判断。分公告、财报、更正、质押、解禁核精确正式回执，见P41/P43。 |
| Q14 发布校验结束为何仍显示 `pending`？ | 原回执历史子状态为 `completed`，同批仍有1个原因是 `tencent_qfq_invalid_price` 的未补单元。正式发布、业务缺口及命令终态分别核验，见P34/P46。 |
| Q15 旧日志4核为何只给拟合3线程？ | 旧运行留有协调和扫描资源。调高线程须同输入测全档结束墙钟、原生线程、等待和RSS，沿P53/P54裁决。 |
| Q16 原作业近2小时只提取953篇，怎么定位？ | 原速率8.7篇／分钟，原队列15,109篇。拆取件、文本、OCR、冷却、去重及发布成本，以有效字段吞吐核算。当前范围查332和P39/P40/P44的实际回执。 |
| Q17 隔离HTTP子进程为何报 `ConnectionResetError`？ | 原堆栈确认在接收请求时连接被关闭。父任务取消、超时及实际退出须按当时证据判断。完整IPC期限后续修复见353，复发时对齐进程身份、资源回收及业务终态。 |
| Q18 ST应在哪一层筛？ | 先读名单、名称和ST证据。unknown保留未核实，允许下载和通过荐股静态ST门，不计入阻断性的待补。当前明确ST、已知曾ST、退市及报价新增ST各按实际证据处理。沿359、P17/P19/P32/P33/P38复核续传与补采。 |
| Q19 如何看清字段和图的来源？ | 字段表标明数据库、物理表或配置字段组。实时值标供应商，派生值标输入、单位、缺失和消费者。图按上下流程核顺序与可读性，见P04–P07/P21/P36/P57。 |
| Q20 工具收口要核哪些入口？ | 按系统设计第9章及P61–P63核独立内存、代码质量、安装和生成物检查。有效功能、公开入口和调用者同批核对。 |
| Q21 公告正文已提取，为何所需字段仍为空？ | 正文处理、字段证据、正式回执与逐值读回分别核验。年度营收及部分股东变动、回购字段已有证据。全字段复核沿332／362，按适用分母区分未披露、不适用、失败、漏提和待核。 |
| Q22 `training/samples` 做什么，成功后是否保留？ | V2/V3/V5的样本库与完成凭据绑定发布、特征及切分身份。V1归单次作业管理。成功清理由原生命周期决定，显式诊断封存沿原身份。恢复及复用见训练设计、333/337及P49/P57/P59。 |
| Q23 泛化公告标题会将子公司合同填到发行人吗？ | 发行人保证语不能作为合同主体证据。来源键1225656231的2258字全文验证了主体守卫，旧正式事实的修订仍按原件和局部证据核查。沿332。[原公告](https://static.cninfo.com.cn/finalpage/2026-11-04/1225656231.PDF) |
| Q24 增量复权能否保持旧锚再追加新日？ | 原反例同源qfq旧锚100、新锚50，新收盘50，混合导致虚构跌幅50%。352在基准变化或缺真实锚时核同源完整窗口再发新序号。历史污染范围另按真实资料核查，旧快照沿原身份。 |
| Q25 实时raw报价能否直接比较旧qfq历史？ | 原除权反例历史10、实时和前收5，原计算误报负50%。352通过真实raw/qfq配对及报价前收统一基准，缺证返回 `history_price_basis_unavailable`。公开报价保留raw值，实际采用依据281。 |
| Q26 改训练代码是否证明已有工件已重训？ | 核各头成熟截止、实际拟合日期、模型摘要及服务采用。旧V3内存反例曾以无最终拟合、无诊断的工件取得生产能力，374已闭合顶层reader缺口。实际训练、采用与收益分别取证，见344／380。 |
| Q27 当前合同是否支持旧模型结构？ | 374使writer及公开reader、恢复、复用、身份观察和诊断只接受现行结构。内部合法近期诊断保留，历史工件身份查原记录。 |
| Q28 字段字典能否证明活动库结构合规？ | 字典记录源码结构。沿332、353及下载设计第8章核实际安装、正式reader、缺表拒绝和读回。旧资料处置以当前具体范围及授权为准。 |

原Q项完整反例、基线及历史原件入口见 `git show 32ba049e:docs/f_人工审核.md`。更早的合并前全文见 `git show 18cfc769:docs/f_人工审查.md` 和 `git show 18cfc769:docs/f_人工审核.md`。
