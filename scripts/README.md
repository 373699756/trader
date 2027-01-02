# Scripts

全部工具通过 `scripts/tools.py 业务 模块 动作 [选项]` 调用。依次使用 `--list`、`download --list`、`download company --list` 缩小范围，使用 `download company sources --help` 查看参数。原生命令的参数放在 `--` 之后。无参数只显示帮助，选择不完整时拒绝执行。内部文件只提供函数。

公开动作、副作用和执行方式以 [catalog](core/catalog.py) 为准。历史维护、公司同步计量和资源生成需要显式选择。

```bash
.venv/bin/python3 scripts/tools.py --list
.venv/bin/python3 scripts/tools.py infra disk profile
.venv/bin/python3 scripts/tools.py infra shared preview -- --shared-root /external/staging/share --build-manifest --cutoff 2027-01-04T09:00:00+08:00
.venv/bin/python3 scripts/tools.py infra shared preview -- --shared-root /external/staging/share
.venv/bin/python3 scripts/tools.py infra shared preview -- --shared-root /external/staging/share --previous-root /external/previous/share
.venv/bin/python3 scripts/tools.py infra shared preview --report /external/reader.json -- --shared-root /external/staging/share --previous-root /external/previous/share --read-rounds 20
.venv/bin/python3 scripts/tools.py recommendation web health --scoring-profile v3
.venv/bin/python3 scripts/tools.py download company coverage --company-database-audit
.venv/bin/python3 scripts/tools.py download company field-coverage
.venv/bin/python3 scripts/tools.py download company project -- --company-database /external/company_published.sqlite3 --shared-root /external/share
.venv/bin/python3 scripts/tools.py download reference project -- --reference-database /external/company_st.sqlite3 --shared-root /external/share --cutoff 2027-01-01T12:00:00+08:00
.venv/bin/python3 scripts/tools.py recommendation assets consistency
```

`infra shared preview` 在仓库外独立目录处理完整的 Company 五文件、成对的模型、`meta/` 下的证券、ST、行业与日历四文件，可按组组合。预览可只核验一个或多个完整模型对，独立交接命令仍核验八组。先用对应投影或模型交接命令准备业务文件，再以实际业务截止替换示例时间。仅显式加 `--build-manifest` 才会原子写入 `share/manifest.json`，相同内容不重写。清单记录相对路径、SHA-256、字节数、记录数、文件依赖、上海业务截止及参考观测身份。模型和日历按每件一个 JSON 对象计数。

默认只读，校验清单、目录、字段、时刻及模型。加 `--previous-root` 后分别核验两份隔离副本，按文件报告新增、修改和删除的记录数。预览不输出业务原文，不导入或切换运行数据。行业按代码、分类、缺失原因和生效日核验。此入口仍拒收正式历史。

`--read-rounds` 取 1 至 100，要求已生成清单。先在独立进程核验当前样本，按键预载全部 JSONL 行，每轮从内存读取并复核摘要。随后按文件重新核对大小、摘要并估算 gzip 6 级压缩体积。指定 `--previous-root` 时再独立核验上批并单列差异耗时。报告单列本进程 CPU 和峰值 RSS，Linux 另列子进程 CPU、最大单个子进程峰值及含已等待子进程的 I/O。未清除系统页缓存，轮读仅覆盖隔离读取器。没有跨机传输、生产预载或荐股轮次验收。

`download/company/field-coverage` 离线只读当前公司同步轮次的股票名单、来源库和正式库，以该轮股票数为分母，同时列出有值和缺值的股数与比例。Excel 按股票和报告期对照八项财务来源、保留财报与最新财报，分别列出多修订、整报原件回执、逐字段补证、D25 可读观测与同期冲突。只在同股同期比较数值。事件按适用证券和逐项状态统计，登记原因同时列出记录数与组内去重股数。另列财务缺值名单及正式库各物理列。财报、质押、解禁和年度公告风险均列出完整核验与至少部分覆盖，后者包含前者。公告来源按轮次截止前的年度窗口分别统计至少有一条目录记录和至少有一份留存正文的股票。默认写到配置的运行目录下的 `reports/`，终端打印文件路径。可追加 `-- --output /path/company-fields.xlsx` 指定新文件，或用 `--runtime-config` 选择配置。

工作簿核对原件回执时向本机系统临时目录复制来源库，大小上限为 1 GiB，需预留来源库两倍的可用空间。仅对副本执行 SQLite `ANALYZE`，结束后清理。数据库核对限时 600 秒，读取中发现任一库有新提交则拒绝出表。

`download/company/project` 用仓库外只读正式库副本、配套 `.sha256` 和封存时的非空 WAL 生成五文件样本。在已有的独立 `--shared-root` 下仅写 `company/`，重复运行按字节比较，未变化的文件不重写。输入与输出使用互不包含的绝对路径，拒绝软链接。输出含文件行数、字节、摘要和发布截止。不写清单、不上传、不启用。

`download/reference/project` 以仓库外当前结构的只读参考库副本为输入，按上海时间读取当日截止前最后完成的正式观测，在已有的独立 `--shared-root` 下暂存 `meta/` 下的 `securities.jsonl`、`st.jsonl`、`industry.jsonl` 和 `calendar.json`。证券、ST 与行业按代码对齐，曾 ST 留存原核对日，未知仍为未知。已绑定行业的观测要求同目录提供匹配的 `industry.sqlite3` 副本，逐份校验回执。未绑定时逐股标明 `reference_industry_unbound`。共同观测时间、原发布摘要、分类标准和行业刷新时间写入日历与清单的 `meta` 字段。原库没有下次核验时间时该项留空。重复运行不改写未变文件，仅供隔离核验。

财务、质押和覆盖按证券代码，风险按代码和事件键摘要，解禁按代码和日期排序。UTF-8 JSONL 使用固定键序和 LF，保留原始数值可往返精度。日期使用 ISO 格式，业务时刻带北京时间偏移。金额单位为人民币元、每股指标为元／股、比例使用百分点。保留财报、最新财报和可读 D25 观测只合并完全相同的报告。只保留已发布的证据摘要，不导出原文、回执或运行时间。质押分母没有独立正式字段，留空。覆盖状态按正式库保留，不推算无解禁、风险独立确认时刻或两机等价。

公司资料重下后的旧风险对照沿同一`download/company/coverage`动作，显式组合`--company-database-audit --company-risk-baseline /external/baseline-risks.json`，并用`--company-collection-database`、`--company-evidence-database`选定采集库和正式库。基线只读，上限4MiB、10000条风险、50000条证据及50000条匹配凭证；保存固定发布的摘要／提取身份／时点、全风险业务字段，以及每个来源依据对应的全部valid输入修订／正文hash／原提交时间／策略。当前结构必须包含publication、risks、evidence及每条依据的receipts，旧基线须重新显式导出，不提供兼容或迁移。比较忽略自增ID，分别报告精确保留、缺失及变化待审；同公告编号但原凭证丢失不能签保全，缺valid或正文hash则保留evidence_identity_confirmed=false。比较与原数据库审计共用总期限，公开报告只含发布身份、变更字段名和证据保全状态，不含凭证明细、案件正文或原字段值。缺失不等于解除，快照变化或无正式发布不能签稳定完成；匹配凭证保留不证明具体事件与修订的语义绑定、供应商原值、其它附表或全市场资料正确。此参数不能与隔离回放目录组合，也不会启动同步或初始化数据库。

普通`trader-cli sync company`由同一有限轮次推进六族资料，补缺和续传使用同一入口。stdout显示中文结果，stderr保留进度、缺证及详细失败。需要全量同步结果的工具可从`sync all`的JSON读取`processing_complete/business_complete/paused`及各族请求、缺口数据。固定来源额度跨恢复保留，纯本地规则及输入水位变化不重置请求。具体存储不兼容按文件报告，请求账本不属于资料删除重下范围。配置及恢复合同见下载设计5.15／第9章。显式live-sync计量仍受其自身来源与性能准入约束，普通有限轮次可运行不表示性能或来源全集验收通过。

公司正文错误复验仍用`download/company/coverage`：`--company-ocr-audit --company-replay-directory /external/new-ocr`覆盖低质量、超时及耗尽，优先复制hash一致的本地失败PDF，缺原件才下载。OCR 要求仓库外不存在的新目录，拒绝复用目录或链接，独占写出 `ocr-result.json`。`--company-document-audit`不加目录仍只做请求对照；显式加`--company-replay-directory /external/new-documents`改为复验容量失败的未核验正文，核对最近50条记录的当前来源版本，至多2篇走正常下载、解析及必要OCR。容量复验须用隔离新目录，报告只含有限身份、字符数及状态，不改活动公司库；超过抽样上限、未提取正文或版本失配不能签完整恢复。两种模式互斥，预算通过`--company-audit-budget-seconds`和更大的`--command-timeout-seconds`显式限制。

同入口`--company-database-audit`的`failure_objects`报告按当前object_id／revision去重的正文错误恢复状态，附总体、正式发布／提取及下载配置摘要；全部证券和当前正文的精确valid回执齐备才记published。缺失、修订、未处理、待发布和并发变化分别保留，未识别事件不被当作成功；仅在公开对象列表超过50条时截断列表，状态计数仍覆盖本次已保留的全部失败记录。`company_failure_audit.py`唯一负责该身份及精确回执核验，由库存与容量恢复诊断共同调用；不写活动库或清除错误历史。

同入口`field_audit.financial_sources`分别核对保留与最新报告八项、报告期及精确披露时点。`source_null`表示当前采集依据为空，`publication_missing`表示依据有值而正式值丢失，`source_revision_changed`另列未确认；不将来源空值认证为发行人未披露。汇总覆盖全部正式行，逐股缺项列表最多50条、每条最多8项；旧完整报告不能遮蔽最新报告缺项。`--company-field-replay-keys`也可选择减持依据，在隔离副本中核验正式字段证据及第二轮复用；来源并发变化、缺原文或仍有重复正文读取时保持degraded，不借用局部出证数签全库或性能通过。

在 `--company-source-qualification-audit` 后加 `--company-stock-fields /tmp/company-stock-fields.json`，可输出固定总体的全量逐股 JSON，另用 `--report` 指定汇总路径。明细列出各股供应商最近报告、披露日、八项值及缺项、正式发布和 D25 可读的财务评分观测，并逐项列出正式质押、解禁、公告风险和事件证据。当前轮截止与实际读回时点分别报告。目标文件使用新路径，审计只读，下载中的三库读取须通过稳定性检查。

`download/company/coverage --company-source-qualification-audit`只读取配置内的固定公司轮次、规范财务、比例观察、原公告目录和正式发布。该模式检查来源计划摘要、分页与总体身份，输出财务样本和最新缺项的逐股原报告候选、修订与留存正文检查，以及质押／解禁分母和范围覆盖缺口。它不联网或发布，分页核对与正式可用覆盖各自报告。有未合并WAL或读窗内库变化时拒绝签稳定结果。

同一`--company-database-audit`入口按实际配置的事件规则调用生产`SQLiteCompanyEvidenceReader`，将全部正式股票事实、事件字段结论／证据、正式公告链接和发布身份与固定SQL快照逐值比较，输出`publication.consumer_read`；`document_links/document_links_equal`分别记录实际链接数量和逐值一致性。未读完、规则不匹配、链接或发布身份不一致及预算到期不能计为一致。`http_checked=false`明确表示该审计未验HTTP接口；并发变更、未完成库存及来源质量继续独立报告。

只核正式库与生产reader一致性时，选择`download/company/coverage --company-consumer-audit`，可用`--company-evidence-database`指定正式库。该模式不打开采集库、不做dbstat或字段恢复规划，不需要回放目录；与其它company审计模式互斥，并拒绝回放目录和旧风险对照参数。输出`consumer_audit.scope=formal_reader_consistency_only`，事实、字段、正式链接和发布身份逐值一致且读窗未变、预算未耗尽才通过；`collection_checked/recovery_planned/field_correctness_verified/full_market_verified/http_checked`均为false。

同时核对真实HTTP文档链接时，增加`--company-consumer-http`并以`--runtime-config`指定待验收资料目录的真实配置；正式库必须与配置路径一致。`share/` 须包含同一公司发布的完整下载资料与清单，核验前后检查共享资料是否变化。唯一组合根按非运行owner构建，只初始化正式参考和公司研究预载，不启动调度器；仅绑定127.0.0.1临时端口，逐值核对全部正式链接及非法请求拒绝，随后停止服务器和资源。handler文件／SQL／网络尝试、任何外网或业务写尝试、身份漂移、资料变化、超时或未能停止均不得通过。公开输出仅白名单摘要，scope为`formal_reader_and_document_http`；HTTP通过仍不代表来源准入、同步全业务终态、生产采用、质量或性能通过。

仓库外wheel安装核验沿用`engineering/packaging/install`。若明确选择调用环境已有pip，可在原生参数中传`--use-environment-pip`；临时venv从既有依赖site读取该pip，不联网安装另一版本，依然执行实际wheel安装、配置／入口／资源核验和`pip check`，没有跳过检查或自动fallback。默认仍使用ensurepip；失败与不同pip提供者的结果分别保留，不相互改签。

按当前规则重证原正式verified字段时，选择`download/company/coverage --company-field-proof-audit`，可用`--company-collection-database`与`--company-evidence-database`指定当前资料。只读模式跳过旧证明／尝试缓存并沿原字段出证owner重读合法原文，来源时点不刷新、不写事实或凭据、不恢复／下载材料；拒绝其它审计及回放目录。`field_proof_audit`保存原发布／提取与实际规则内容摘要，分列目标、已核、重证、未重证及原文观察，公开待核项最多100条；全部目标重证且读窗稳定才通过，独立质量／覆盖／HTTP／活动采用仍为false。显式预算示例为`--company-audit-budget-seconds 180 --command-timeout-seconds 210`，后者须为收尾预留30秒；失败或预算中断不算通过。

只恢复已冻结原证明所需材料时，使用互斥的`--company-field-proof-recovery --company-field-proof-recovery-manifest <清单> --company-replay-directory <新隔离目录>`。首次必须为空目录；同一manifest可显式接续其检查点，已消耗的对象跳过，包括结果未知的请求，不重复下载。该模式有界联网，逐件核原目录／正文及已有PDF摘要，每个对象最多一次下载，最多52个对象、68字段；仅修改隔离副本，经原材料依赖和恢复owner后再按当前规则重证。下载数、原件吻合、恢复数和重证字段分列；不写活动资料、不补签旧证明，也不代表独立正确性或完整company准入通过。

财务单页可显式加`--financial-source-records`观察同一供应商行的八指标、证券／报告期、NOTICE_DATE、UPDATE_DATE及CURRENCY；须配`--structured-page financial`，不能与代码筛选／报告期键试验或修订过滤试验混用。仅该模式请求15个精确列、最多500行／1MiB，复用现八值decoder；缺元数据拒绝，不回退旧11列模式。NOTICE／UPDATE为供应商时点，observed_at为本地观察时点，业务复合键和内容摘要不冒充供应商记录号／真实更正身份；source_null不签未披露。原始行数与A股观察行数分列，公开最多5条安全身份／缺项摘要，不输出原行；默认生产fetch、正式库和来源准入均不变。

完整分页改用同一sources动作的`--structured-window financial|pledge|unlock --structured-start YYYY-MM-DD --structured-end YYYY-MM-DD`：财务可选允许的一年披露窗，质押须一个已知快照日，解禁须在未来180日内。最多256页，每页500条，逐页检查总数、重复键与截止；`pagination_verified`只签本次来源查询对账，不签市场覆盖、比率分母或正式采用。免费财务对比用互斥的`--financial-alternatives --codes 600600 000063`，每股新浪／同花顺各取最近两份累计报告，最多8股；保留各源原值与差异，不拼表、写库或使用Tushare。来源解码成功与发行人正确性分别报告；同花顺本协议缺披露时点及币种，继续明确未知。

`download/company/sources --official-financial-baseline <已有公司全库审计JSON> --official-financial-directory <仓库外原件目录>`只读查询该报告中最多50股的三季报来源空项，每股目录最多3页、每页30条，复用正式目录、下载、原件校验及解析封装，不写公司数据库。报告保留精确目录／PDF／正常正文摘要、实际提取方式与策略，以及前四页表格版式的独立摘要和有限引文，供逐列标注；不同范围的文本摘要分列，不混作正式字段证据。季度正常文本现沿版式提取，旧报告中的原生文本摘要仍保留原含义。缺页、失败、歧义或未完成标注保持待核，不将0、破折号及未披露混算，也不以此诊断自动替换财务值。

`company_financial_replay.AuditCompanyFinancialReplay`接收该来源报告、独立复核的逐值标注、已归档原件及全新仓库外目录，经正常季度版式解析／提交／发布链验证最多50股400项；显式注入实际配置、SQLite策略及下载器构造器。原始财务库只读，隔离副本中的供应商NULL输入再次刷新后，逐值核正式数值／非数值状态、原valid、发布身份、新增尝试和发布正文读取；不签生产采用、历史版本可得性或完整风险保全。普通全库审计的`official_fields`、`official_evidence`区分已采纳的官方季度证明与仍为NULL的结构化来源，非数值原因单列，不把官方可用零值再报为缺项。

同模块`AuditCompanyFinancialHoldout`在取件前冻结解析内容摘要，接受最多12股的明确三季报请求，归档输出到新的仓库外目录；使用普通官方目录和下载／提取owner，只交付各列、原文及口径观察，保持degraded，逐值正确性需独立标注。发现缺陷的材料转为回归证据，不再冒充修复后的独立留出；不能按打印精度强行将营业收入同比与营业总收入同比视为同义。

`AuditCompanyFinancialAdoption`只读核对同一复核标注与实际正式发布：逐项比数值／非数值状态、官方版本、原PDF摘要及精确回执，再调用生产reader比较该范围财务和发布身份。尚未采用、标注不符、正文版本不同或并发漂移均为degraded；不写活动库、不以字段数代签HTTP或全市场终态。

日常历史文件摘要通过`./run.sh sync history`及`./run.sh`服务启动路径核对。历史采用现有年度SQLite文件，bootstrap显式注入运行目录下的`sqlite-verification`缓存，四档共用。写入封存后保存文件凭据，跨运行复用未变化文件的凭据，首次无缓存或文件变化时读取全文件。数据库、WAL和发布回执分别核对，未变的旧年库不重算。缓存只记文件世代及验证证据，不扫描价格行，不代替业务快照身份。

`download history publication` 按发布时绑定的证券与交易日核对任务、缺口和修补记录。退出名单的保留任务单列在 `receipts.outside_universe_tasks`，当前证券跨批次待重放的候选仍会阻断。快审核对保留分区的累计行数，深扫只统计本次日历内的行情，窗口外保留的年库仍核文件和 SQLite 完整性。

真实价格字段与逐股日期深扫沿既有`download/history/publication`和`download/history/qfq`，显式加`--price-field-audit`；不加时保留原快审语义。两者只读数据库，分别报告实际选中行数、core NULL／非法类型／非有限数值／价格范围／OHLC次序／负量额、合法qfq辅助空值及raw原始辅助字段缺失。历史严格按正式快照各月的实际sequence选择观察，年度观察只提取一次到最多320万身份的内存SQLite索引，再顺序读年度修订，不逐行查询磁盘观察索引。manifest行数单列，不当作实际扫描数量；不会反推原始前收或把缺失涨幅填0。逐股日期按已发布本地参考的上市区间和交易日历核对，确认非交易、来源推定及未解释缺日分列；推定不作为明确停牌豁免。原始供应商报文和逐条修订hash未重算的界限在报告中保留，不以文件SHA正确代替字段正确。

```bash
.venv/bin/python3 scripts/tools.py download history publication \
  --history-root /external/frozen-data/history --price-field-audit \
  --audit-budget-seconds 3500 --command-timeout-seconds 3600 \
  --audit-checkpoint /external/history-audit-checkpoint.json --report /external/history-fields.json
.venv/bin/python3 scripts/tools.py download history qfq \
  --qfq-database /external/frozen-data/daily_window.sqlite3 --price-field-audit \
  --runtime-config /external/frozen/config/runtime.json \
  --audit-budget-seconds 3500 --command-timeout-seconds 3600 \
  --audit-checkpoint /external/market-audit-checkpoint.json --report /external/market-fields.json
```

以上完整字段深扫是显式诊断，不进入普通sync或服务启动。`--audit-budget-seconds`覆盖SQL、SHA、解析及本地循环，总期限须比公共命令至少少10秒；超时／取消返回非0和`complete=false`，未访问内容不签通过。其`--audit-checkpoint`仍只保存精确输入匹配的完整字段结果，源码、配置、正式发布身份及全部源文件／WAL摘要必须一致，空WAL存在与不存在分别核对；不迁移或清空源资料。日常文件核验缓存由运行流程自动管理，不依赖该诊断参数。

原入口`download/history/publication --percentage-unit-audit`只取已有明确BaoStock来源依据的最多512条价格，默认并限制15秒，不做整库hash／完整性／全字段扫描。按正式月发布序号读取年库，market可用`--market-path`指定共享窗口；比较已存涨幅与raw收盘／真实昨收的百分数关系，报告疑似缩小100倍、其它不一致和无法判断，换手率没有独立数值依据就不换算。该模式不联网、不修库、不写来源凭据，不能与`--price-field-audit`或检查点合用；未遍历范围和源文件前后变化分别报告，样本不能外推全库影响数量。

当前行业的批量协议核验沿同一`download/history/industry`动作，显式指定2–50个有序、不重复的六位代码、共同日期窗及全新仓库外目录。例如：

```bash
.venv/bin/python3 scripts/tools.py download history industry --cninfo-query-codes 002831 002832 --cninfo-query-from 2018-01-01 --cninfo-query-to 2026-11-07 --industry-work-root /tmp/industry-query-probe --source-timeout-seconds 15 --command-timeout-seconds 180 --report /tmp/industry-query-probe-report.json
```

该模式与`--official-announcements`互斥，比较GET查询参数、POST查询参数和POST表单，最多5股时再逐股取得同窗基线；超过5股明确报告未比较。原件、请求回执、收到时间和摘要保存在外部目录，完整记录多重集相等才报告与基线一致；失败的数据空值报告未知，接口200或空返回不代表覆盖完整。所有输出保持来源候选，不写活动行业库或历史，也不将单次耗时当作全市场性能。

根`--help`展示中立公共参数，选中动作的`--help`只加载所属业务解析器，并展示其参数和副作用。业务检查沿用原有具名参数和上限；不会因选择某项动作而运行其它业务。训练、真实网络、浏览器、性能探针、隔离样本构建及维护都需要明确选中并满足原授权和隔离要求。`recommendation/pipeline/snapshot`明确选择配置、维护状态、研究就绪和离线性能四项；配置失败后其它三项报告skipped。

BaoStock慢补缺沿既有`download/history/concurrency`诊断，不另建临时下载器。显式选择`--baostock-serial-only --baostock-sizes 1 --codes 000708 --baostock-sessions 800`，先取交易日历，再对精确800交易日分别计首响应、读取、尾部空页和日期一致性校验；`network_ms`不含节流，读取总耗时包含翻页，不能再次相加。加`--baostock-production`则使用当前`config/download.json`和真实供应商子进程／Gateway，核对完整配对及每日事实，命令中的SDK超时／候选间隔不覆盖生产配置；该模式只准一个样本规模、一轮及一个间隔。两种模式均只输出白名单计时、行数及安全供应商错误编号，不保存价格载荷或打开活动历史库；生产模式的证券上市日期是假定在窗口前的显式诊断元数据，不能签真实资格或全市场性能。

补缺落库的Linux分段诊断沿`download/history/repair`，显式选择`--history-root`、`--repair-profile-year 2026 --repair-profile-code 601699`及全新仓库外`--database-probe-directory`。它要求该股已有完整、未发布的恢复候选，源库须保持静止；仅只读备份所选年度完整文件，在副本调用现行替换方法，零网络，报告筛变／写入／提交／关闭、实际变更行数与I/O。年度文件上限700MiB且先核空间，源catalog／年度库及WAL的身份、大小、修改时间须前后一致，源变化明确失败。无目标年或零变更为empty，不签有效性能；备份不计业务耗时，嵌套阶段不可相加，复制后的缓存未经控制，不能冒充冷HDD基线。读取帮助时不加载可选计量依赖。

repair已移除手动补缺的联网导出／恢复模式和`--repair-codes`参数；仅保留上文显式年份／证券的隔离年度写入诊断，普通历史及行情的自动恢复仍由各自sync负责。

荐股公共原始因子复用候选只在显式连续回放中选择，默认`baseline`，不修改生产服务。D在冻结版本上使用相同配置、模型、股票数和tick数分别运行基线及下列候选；删去`--performance-factor-candidate raw_factor_reuse`即为基线。它使用现有共享`quote_factor_inputs`容量和`feature_batches`字节预算，合并完全相同的报价、日线、历史摘要、horizons和基础配置；命中后返回独立可变副本，风险/证据/分钟及模型组装仍走原流程。非有限输入不写此候选缓存，交原计算处理，原异常也继续传播。`raw_factor_computations`仅统计可规范序列化输入的候选原计算完成次数（包括缓存拒写），基线为null；不把缓存命中计数当作省下的函数调用。`feature_group_max_bytes`包含基础、候选和横截面的整个特征组，仍需另看实际RSS。

```bash
.venv/bin/python3 scripts/tools.py recommendation pipeline latency \
  --runtime-config /external/frozen/config/runtime.json --scoring-profile v1,v2,v3,v5 \
  --performance-replay-ticks 5 --performance-factor-candidate raw_factor_reuse \
  --command-timeout-seconds 1800 --report /external/raw-factor-candidate.json
```

先比较每档特征、输入版本及双头`result_hash`，再比较完整阶段耗时、原函数调用数、缓存占用、RSS及取消/恢复；CPU独立探针以`raw_factor_requests`计原算术owner调用、`raw_factor_cache_requests`计候选入口调用，后者仍有身份生成和查询成本。减少原始计算次数不代表总耗时改善。此回放使用合成报价和真实加载模型，不覆盖真实采集、盘中轮次、历史预载或Web；功能夹具预测器不算真实模型验收。候选未取得D同输入时延/资源证据前不接入生产。

连续回放用`timing_contract`区分候选质量检查的计时口径；旧口径报告不能直接用作新口径基线。每档`stage_ms`单列候选并集规划、共享刷新特征和逐头特征/质量检查，质量仍由生产`PrepareNativeQualityBatch`只计算一次。每头`candidate_preparation`投影动态过滤、候选规划和质量检查的实际计数及原阶段耗时；它们嵌套在对应外层操作中，不与`stage_ms`再次相加。共享刷新特征只在档位计一次，不重复分摊至双头；阶段3仍仅测已取得报价的因子组装，采集/分钟/研究I/O、预载、正式冻结和Web继续排除。

**收盘研究附件容量诊断。** 使用已经隔离的仓库外输入目录，内含完整 `config/`、`data/share/manifest.json` 及 `data/share/models/{v1,v2,v3,v5}/{tomorrow,d25}/{metadata,model}.json`。清单列出的文件须齐全，临时目录只取核验后的八组模型和配置。配置按项目相对路径指向 `data` 和同目录的 `strategy.json`。输出目录与报告均使用尚不存在的独立仓库外路径，父目录须存在。输入、输出和报告相互分离。

```bash
.venv/bin/python3 scripts/tools.py recommendation pipeline close-capture \
  --command-timeout-seconds 1800 --report /external/close-report.json -- \
  --inputs /external/close-inputs --output-dir /external/close-output
```

默认采用 `performance.json` 的市场规模。仅验证链路可在命令末尾加 `--rows 8`。配置与模型先复制到输出下的临时目录，复制限时 180 秒。正常模型读取器需接受全部八份工件，输入来源与训练质量另验。用同一套合成行情和历史夹具将观测及报价时刻设为模拟交易日上海 15:00。逐档生成双策略本地结果，再向四个观察队列集中投递八份研究记录，最多等待 300 秒排空。保留输出目录 `research/` 里的隔离研究事件和附件。失败或中断后使用新输出路径。

报告中 `checks[0].summary` 分列本地计算、审计准备、投递、投递至排空、读回和全程的墙钟、进程 CPU 时间和 RSS。峰值是进程启动至各次采样的累计峰值，含夹具构建、保留比对用原始输入和读回的开销。读写字节取 Linux `/proc/self/io` 增量，不可用时为空。投递已包含在投递至排空的计时中。另列队列完成、拒收和失败计数，各档附件及 SQLite 文件字节，逐榜原始与定向行情数量、附件大小和摘要。须无拒收或消费失败、排空停机成功、八份独立附件与本次输入逐项读回一致，且进程峰值在配置预算内才返回成功。

本诊断不联网，不启动交易时段调度或写入正式冻结。合成输入不含公司及证券参考凭证。读回成功仅表示本次合成规模的投递与留证通过，不能证明真实收盘可见性、行情延迟、公司回放收益或发布验收。

业务目录直接位于`scripts/`下，按recommendation、download、training、infra、engineering归属。`core/catalog.py`是选择关系的唯一可执行来源；`core`只持有中立选择、执行、报告和公共类型，不导入业务参数或默认值。各业务的`cli.py`解析和校验输入，`options.py`持有不可变业务类型，`commands.py`构造明确选中的命令；没有包含全部业务字段的全局Options对象。未选worker不导入，根帮助和清单不加载产品、下载或训练实现。

JSON输出为两空格缩进、中文直显；按当前字段及既有命令身份解析，不带额外格式版本标签。顶层selection保存business/module/action，逐项报告passed、degraded、failed、timed_out、cancelled、skipped、empty；超时和取消不能算通过。工程debt只记录退出码及输出字节数；显式transform/skills另保留受限的工具报告文本，供审阅命名清单、预览或评测比较，不转发行情与供应商原文。原生动作的`-- --help`或`-- -h`直接显示参数帮助，不运行业务。单个子进程默认180秒，公共超时上限沿业务校验；原生工程参数路径前使用`--`。捕获输出合计上限20 MiB；脚本与公告文档解析共用`infra.process_family.ProcessFamily`。POSIX在leader仍可等待、PID未回收时保留组身份；超时或取消先发SIGINT并最多留5秒让worker的finally回收session，再强制清理自有进程组并wait，正常完成同样清理后代。缺少WNOWAIT等能力会明确拒绝，不按旧PID发信号；Windows共用Job Object及启动门。平台代码与模拟验证不代表Windows实机已验收。

默认公共报告写标准输出，`--report`只接受`-`或显式仓库外绝对路径的新文件；现有文件、目录和链接均拒绝，最终写入也独占创建，避免覆盖配置、输入或旧报告。`--report-format`选择auto/json/text；auto在市场因子检查输出到终端时使用text，保存报告时使用json。业务原有`--output`保留工件含义，不是公共报告别名。公共报告必须与原生工件文件、skills输出目录及维护source/target/backup目录分离；相同路径及任一方向的祖先关系都在执行前拒绝。检查不写活动数据；样本、布局比较和修复演练只使用显式外部副本或既有隔离fixture。网络检查输出聚合计数、阶段耗时、失败类别及来源年龄，不输出行情、证券清单、密钥或供应商原文。磁盘profile是只读盘点，unknown不能当作SSD/HDD性能证据；两种介质分别记录，工具整理的启动耗时也不能充当硬盘吞吐结论。

历史发布分段沿用`download/history/write`，只有显式`--history-publication-profile`才安装进程内观测钩子。无`--history-root`时观察既有合成首建、增量、无变化和恢复；指定已发布历史时，先验证原凭据，再在系统临时目录逐年复制并重放封存，峰值副本为一个年库或catalog，不联网、不改源数据库/凭据。非空WAL、缺凭据或源文件变化拒绝本轮；临时目录应位于实际测量介质，复制会预热页缓存，报告不会声称冷盘或完整真实同步已验收。

```bash
.venv/bin/python3 scripts/tools.py download history write \
  --history-publication-profile --history-root /external/frozen-data/history \
  --runtime-config /external/frozen/config/runtime.json --command-timeout-seconds 3600 \
  --report /external/history-publication-profile.json
```

`publication.phases`分别列出变更探测、writer关闭、年度封存、catalog封存及文件摘要；`parent_id`表示包含关系，不能把父子耗时相加。`primitive_seconds`按底层execute/fetch、SQLite关闭、文件读取、SHA-256更新和fsync的自身耗时分类；fsync只计Python显式调用，SQLite内部同步仍包含在相应驱动调用中。`operation_calls`与逐文件摘要可识别重复封存。另记录进程CPU、实际/逻辑I/O和RSS，源核验/副本准备/副本复核均计入真实重放总墙钟；合成模式的`sync_seconds`与包含结果复核的`seconds`分列。cProfile开销已计入，`performance_acceptance=false`；需另以关闭profiler的同输入对照校准开销并验收收益，不把诊断轮次当作提速通过。

Python 3.14 使用解释器级性能探针。并行或嵌套阶段若具有相同的 `process_profile_owner_id`，只在该编号对应的阶段读取一次汇总计数，不能当作每个子阶段各自的独立耗时。

## 显式工程与资源检查

```bash
.venv/bin/python3 scripts/tools.py engineering quality debt
.venv/bin/python3 scripts/tools.py engineering quality transform -- --naming-audit --all --json
.venv/bin/python3 scripts/tools.py engineering packaging install -- --dist-dir /external/dist
.venv/bin/python3 scripts/tools.py engineering skills evaluate -- compare --before /external/before --after /external/after
.venv/bin/python3 scripts/tools.py training resources memory -- --help
.venv/bin/python3 scripts/tools.py training models baseline -- --model-root /external/model-copy
.venv/bin/python3 scripts/tools.py training models handoff -- --model-root /external/model-copy --shared-root /external/staging/share
.venv/bin/python3 scripts/tools.py training models handoff -- --shared-root /external/staging/share
```

quality/transform 保留明确的 `--format check|preview|write` 与 `--rename check|preview|write`，仍须用户单独授权，普通继续、验证和本次回归不会自动执行这些分支及触发用例。仅命名审计不写文件；改名要求绑定完整路径、内容摘要、基准提交的 manifest，拒绝猜测动态消费者。quality/debt 只运行 Ruff 规则检查及清点，不运行格式检查。

packaging/install 在隔离 venv 安装指定 wheel，验证资源、公开命令和依赖。需要明确选择，不在帮助、清单或默认回归中安装。skills/evaluate 的 compare 只读报告，run 会调用付费 Codex 推理、创建新外部合成仓库，不能由普通测试或质量门禁间接触发。停用的 trader-delivery 不纳入自动 skill 输入，也不会被复制或执行。

`training models baseline` 只读仓库外的八组模型副本，目录结构为 `<档位>/<策略>/{model,metadata}.json`。逐组在临时目录按当前配置调用正式加载器，核对目标、日期、有序特征摘要和成对文件摘要。缺件或错配逐组记录原因，任一拒收会返回非零。全部加载只说明工件可用，质量准入单独标记为未评估。此命令不读 History、不训练、不发布。

`training models handoff` 默认只读核验。指定 `--model-root` 时，向已有的仓库外独占暂存目录 `--shared-root` 导出 `models/<档位>/<策略>/{model,metadata}.json`。请只用独立的工作副本，整批切换和正式发布由共享资料流程负责。工具先用两个新进程分别执行 `baseline --probe`，核对原字节摘要、特征顺序、目标阈值和同一合成输入的三类概率，D25 V3 另核排序原值。任一组不符拒绝整批，仅改动校验通过且字节变化的文件。不导出过程文件、History 或探针报告。

只读核验可追加 `--adoption-record /external/record.json --trade-date YYYY-MM-DD`，用一份独立的正式冻结原文核对模型身份与实际采用时间。可加 `--expected-adopted-at` 比较带时区的预期时刻。已有模型跨日沿用时保留首次采用时间。未提供原文时只报告隔离进程核验结果，正式采用记为未观测。

`training resources memory` 在隔离目录实际训练 D25 V3，核对重复拟合的模型值和峰值内存。历史输入及同级的 `metadata`、`.history.lock` 与训练、样本、输出路径必须分离。原生 `--output` 必须是新文件，和公共 `--report` 分开。发布结果使用同目录硬链接，文件系统不支持时明确失败，已有文件不覆盖。

运行 `training models d25-market-recency` 前，用对应命令的 `-- --help` 核对参数。需要实时查看进度时，在 `--` 后传入 `--progress-file` 和仓库外的新文件绝对路径。公共入口不转发工作进程的原始标准错误。JSON 工作进程参数解析失败且只返回用法时报告 `command_arguments_invalid`，非零退出且没有结果时报告 `command_failed_without_output`。中断会跳过余下诊断，损坏的 JSON 另报 `invalid_json`。

isolated比较可读取明确指定的旧checkout；只在隔离演练内处理旧持久化格式，不给产品增加双读或兼容层。数据库和样本比较使用当前绝对路径工具入口及明确的旧产品PYTHONPATH，避免调用旧checkout中的入口；不尝试旧命令fallback。

公司coverage原生用途已公开为具名业务参数：`--company-pacing-audit`比较真实PDF/目录的共享与分源限速，`--company-material-keys <源键...>`核对1至6个唯一材料键。两者与既有审计模式互斥；pacing模式必须提供`--company-replay-directory`仓库外绝对目录，材料事实由显式`--company-evidence-database`或所选runtime正式facts路径提供，不用空数据回退。`--company-audit-budget-seconds`范围30至10800秒，子进程deadline至少多留30秒回收，例如预算120秒时配置`--command-timeout-seconds 150`。公司I/O候选及其新增消费者由B独立交付，不纳入本批候选或功能验收。

公司`--company-database-audit`在本次期限回调已触发，并由SQLite报告`interrupted`或本机库存循环抛出专用预算异常时，输出`failed`和`company_database_audit_budget_exhausted`，保留`complete=false`及质量未验证标记，原生与公共入口均非0退出，不继续压实。仅时间已过、其它SQL错误或来源／文件／网络普通TimeoutError不改判为此预算类别；该报告不代表全库审计完成，预算与dbstat检查均不因此放宽或跳过。

字段格式升级模式及`--company-field-migration-audit`参数已删除。程序不兼容或转换旧下载数据库；结构不匹配时删除相关下载资料后重新下载，诊断不自动清库，也不将模型、正式冻结记录或请求预算当作可重下资料。

已有原文的发布复查也走coverage，选择`--company-field-replay-keys <1至6个cninfo材料键> --company-replay-directory <新仓库外目录>`，与其它专用模式互斥。工具只接受当前结构及合法凭据，直接备份采集与正式库、核验并复制有界保留文本，再两次启动真实发布者及字段reader，不转换格式；报告分别核对备份代际、正文读取、字段尝试、原有效回执和发布身份。缺材料或来源文件变化明确降级，原始文件/WAL/凭据hash按实际比较，不以空WAL差异归一化为通过；不联网、不改源库、不签全市场质量或性能。

固定快照复验可显式加`--company-replay-observed-at <带时区ISO时间>`，仅适用于上述字段隔离回放，拒绝未来时点并转为Asia/Shanghai；省略时仍使用当前时钟，不自动借用旧快照日期。应使用该快照实际核验时点，来源披露不得晚于它，原一年覆盖起点仍须匹配，日期不符继续拒绝。原生与公共报告均保留`observed_at`，它表示回放业务时点，公共`collected_at`表示本次工具采集时点；历史时点通过不表示当前覆盖、活动补库或服务已采用。例：在已有字段回放命令后加`--company-replay-observed-at 2026-11-13T20:56:36.590084+08:00`。

对单个仍必需的缺失原文，可再显式指定`--company-recovered-text /external/recovered.txt`，只在隔离副本经当前目录版本、唯一证券、必要材料依赖、精确有效回执及原正文hash核验后接纳。采用现有文字owner、容量和取消边界，正常编译／正式发布负责后续字段结论；不接受另一版本或无关材料，也不新增下载／提取成功回执。报告区分`initial_missing_texts`与最终`missing_texts`，并单列`recovered_required_text`；第二轮来源变化、未解决缺项和实际正文读取仍按原规则降级。合同派生字段的金额、年度依据和披露时间分别保留有界证据，结构化线索未核实官方事件身份时不写成正式事实。

公司sources的普通与字段模式均检查全市场来源，不按证券清单过滤；另以`--field-sources-only`选择字段观测，`--field-source-rows`限定样本，`--field-source-schema`和`--field-source-identities`仅在字段模式明确选择。`--annual-income-period`查询单个年末期间，必须配合单个`--codes`，不能与字段模式混用；证券清单仅用于具名年度营收、财务修订、ST名称历史及下述财务批量键核验模式。每种模式都消费所选`--runtime-config`并报告`runtime_configuration_sha256`，身份摘要不表示字段质量、覆盖或生产采用已合格。

单页结构化路径用`--structured-page financial|pledge|unlock --structured-start YYYY-MM-DD --structured-end YYYY-MM-DD`，与其它sources模式互斥；仅第1页、最多500行／16MiB，复用生产decoder且不翻页、不取详情／PDF或写库。财务为允许年窗内最多7日，质押为明确已知的单日快照（不含正常路径的`pledge_day`发现），解禁为本次至未来180日内的显式范围。报告区分实际HTTP次数／响应字节、接收／解码行及未跟随分页；单页成功不签最新、修订、完整覆盖、字段正确性或生产采用，公共结果保持降级。示例：`.venv/bin/python3 scripts/tools.py download company sources --structured-page financial --structured-start 2026-11-13 --structured-end 2026-11-13 --source-timeout-seconds 5 --market-task-seconds 15 --command-timeout-seconds 40 --report /tmp/company-structured-page.json`；日期须按实际核验时点选择，报告须使用新的仓库外路径。

财务批量键核验在上述显式财务模式中增加`--structured-report-date 2026-09-30 --codes 600900 688012`，披露窗应选包含已知披露日的允许范围，例如`--structured-start 2026-10-31 --structured-end 2026-10-31`，并选择新的仓库外报告路径。需2至8个不同A股代码及一个季末报告期，最多完整集合和排除末键的子集两次请求，每次只取第1页、上限1MiB；缺参数或请求失败直接停止，不回退到广范围采集。共用生产财务纯decoder，精确键、报告期、披露窗、字段列和子集值全部吻合才记局部`sample_verified`，仍不签通用按键／日期过滤／最新能力或生产准入。本批实调未取得通过结果，不能据示例推断供应商已支持；生产请求参数保持原样。

该实验键路径实际请求`APP_F10_MAINFINADATA`模板，本地仍只核必需11列；报告的`request_style`、`remote_column_projection_requested=false`、空`requested_fields`与`required_fields`明确区分两者。固定样本的列清单与模板对照均收到`code=9501/success=false`，没有执行子集，具体原因待核；不自动换参数或接口，普通生产fetch和普通单页请求不随实验更改。

Web health支持可重复的`--strategy tomorrow|d25`，连续空结果阈值`--consecutive-zero-threshold`须在样本数以内，默认min(3,样本数)。浏览器动作另支持`--strategy`与带时区ISO时间`--simulated-start`；Long admission的`--strategy`表示策略JSON路径，`--workers`范围1至8。这些参数只属于各自选中的动作，不能跨动作隐式生效。

`recommendation web health --web-complete-rounds 5` 按同一盘中会话的连续发布、SSE、原子 API 与报价来源年龄判定。只认同一运行、同一序号、四档齐全且已完成发布的调度记录。后续轮询可补前轮，若末轮收尾前观察已结束，相应证据留空。每轮另列总时长、清理时长及数据库连接、语句、在途和峰值计数。

`summary.target_zero_connections_and_sql` 要求目标连续轮的连接、语句和在途工作都为零。`summary.target_within_round_deadline` 要求各轮严格小于 180,000 毫秒，不扣除清理时间。已取得目标连续轮时，任一明确违反即为 false，全部满足才为 true，其余为 null。没有达成连续轮次时两项均为 null。两项与原判定分列，不代签浏览器和性能验收。

`recommendation/web/shutdown`在前台观测显式`--pid`、`--birth-ticks`及已有普通文件`--shutdown-log`，默认只读；只有显式`--send-sigterm`才通过pidfd向该身份发送一次SIGTERM。每次启动都须重新核对当前boot及进程出生身份，不能跨重启复用旧参数。等待默认40秒、最多60秒，30秒退出门不变；外部PID模式超时只结束观测，不强杀目标。报告区分发送、Python处理器、业务返回和pidfd退出观测时间，缺失或冲突不签完整时轴；pidfd就绪不是精确内核退出时间。外部PID模式仍无法取得非子进程退出码，`runtime_shutdown_acceptance`保持false。当前解释器或内核缺少pidfd能力时明确报告unsupported，不自动换解释器或退回PID信号。

显式`--launch-run --runtime-config <配置> --send-sigterm`改为启动并拥有一个真实`run.sh`子进程，不接收外部PID参数。必须使用独立runtime、训练维护及推荐／研究输出，解析后与活动输出冲突或位于仓库内时明确拒绝，日志为仓库外新文件，不覆盖已有日志；既有服务端口占用时在启动前拒绝。组合根仍由原run.sh入口创建，工具把解析后的host／port显式传给子进程。`--trigger acquisition`等到物理报价请求未结束，`model`读取实际预测器调用区间的`prediction_inflight_count`，`publication`等到真实发布操作未结束；`serving`只证明服务就绪后的退出，不签繁忙专项。`--profiles v5`可限制自有实例的档位，默认仍为四档；启用V5时模型观察只轮询其状态，避免跨档轮询错过短暂的预测区间，不改变生产调度。启动／触发等待默认600秒、最多900秒，独立于不变的30秒退出门。

自有模式复用原ProcessFamily的非回收waitid取得实际退出码（正常SIGTERM为143），在清理进程组前检查存活成员，并逐个复核启动前已有正式冻结记录的完整规范化字节摘要。完整时轴≤30秒、正常退出语义、资源完整且未forced、无存活成员、既有记录不变，且实际捕获采集、模型或发布在途时，才签`runtime_shutdown_acceptance=true`。观察失败或超时仍失败，随后只回收本动作创建的进程族；清理后的进程消失不能倒签通过。`--trigger frozen`等待本次全部启用档位两头均正式就绪，随后复核八头持久记录及既有摘要，单列`freeze_recovery_acceptance`，不当作繁忙退出。模型、价格和公司资料沿正式只读reader；新输出不允许覆盖原正式资料，不启动下载或训练。

采集触发只读取来源的`physical_fetch_inflight_count`，由原gateway在实际fetcher调用前后维护，异常与取消也归零。计划数包含缓存／合并路径，不能相减后充当物理请求证据。

```bash
.venv/bin/python3 scripts/tools.py recommendation web shutdown --report /tmp/shutdown-acquisition.json -- --launch-run --runtime-config /var/tmp/isolated-run/config/runtime.json --shutdown-log /var/tmp/isolated-run/shutdown.log --trigger acquisition --send-sigterm
```

```bash
.venv/bin/python3 scripts/tools.py recommendation web shutdown -- --help
```

`download/company/daily-replay` 只读重放日更在查目录和派发正文之前的财报用途判断。输入为仓库外静止副本的资料根，`company/` 下需有完成检查点的 `company_sync.sqlite3`、`company_sources.sqlite3`、`company_published.sqlite3` 和正式库对应的 `.sha256`。保留原始目录覆盖、登记需求、已核正文和断点状态。非空 WAL 或回滚日志、正式封签不符、采集库与正式库缺同代发布回执、增量窗口缺失、最新财务批次未闭合时拒绝重放。仅在该诊断中比较现行规则与候选，日更和年度补采继续使用现行规则。

```bash
.venv/bin/python3 scripts/tools.py download company daily-replay -- --data-root /var/tmp/company-frozen
.venv/bin/python3 scripts/tools.py download company daily-replay -- --data-root /var/tmp/company-frozen --expect-input-sha256 "$INPUT_SHA256"
```

第二次运行将 `INPUT_SHA256` 设为首次结果的 `input_sha256`。两次可对照正式发布、固定增量窗、财务分页凭据、空字段、年度目录覆盖及两组判定摘要。库存中尚未核查的正文须按是否为纯财报和是否在增量窗内区分。该入口不发起请求、提取或发布，输出的暂缓数不能换算成实际下载字节或耗时。真实日更性能、断点恢复及年度补采仍需另行验证。

`download/company/live-sync` 是前台真实同步计量入口，当前来源准入未解除，保留 `company_structured_source_admission_pending`。以下命令只显示帮助。

```bash
.venv/bin/python3 scripts/tools.py download company live-sync -- --help
```

计量工件每30秒由定时线程刷新，长操作尚未返回时也报告在途调用数和最长持续时间；`calls`及累计耗时只统计已结束调用，两者不可相加。固定操作类别和开始时点有内存上限，超限时显式报告持续时间不完整。运行中数据库统计只读计数器和进程I/O，不查询业务库或扫描目录；区分连接建立、语句、取数、提交及关闭等待。连接建立计量覆盖`SQLiteSession`调用的唯一模块owner，不覆盖其它模块预先导入的连接函数别名。运行中`database_statistics_final=false`，正常收尾先停止并等待心跳，再写最终报告；写报告失败不改变同步结果。等待已开始的文件写入仍可能受磁盘争用影响，此工具不证明取消收尾时限。

所有分段耗时包含嵌套和并发，不能累加为总墙钟；物理I/O包含计量报告自身写入。CLI成功不证明各字段最新或覆盖完整，须另核来源修订、逐字段结论与正式采用凭证。

`download/company/sources --codes 000001 --financial-revision-period 2026-09-30`只读探测生产八指标接口的单股单报告期，支持季度末。该模式与年度营收及其它来源模式互斥，最多3次物理请求、每次最多1MiB，并沿用同一任务期限。供应商`NOTICE_DATE`与`UPDATE_DATE`分别投影，以包含和排除UPDATE_DATE边界的查询互证过滤；过滤样本成功也保持`issuer_revision_verified=false`与`original_disclosure_verified=false`，不将供应商更新日认作发行人正式更正或首次披露。供应商拒绝含修订列的请求时，最多补一次明确标记的原生产11列对照；对照结果不提供修订时间，不升级失败或改用对照值发布。成功样本仍为`degraded`，不验证单行排序、全市场最新、字段语义或历史修订完整性。外层命令超时而未得到原生报告时，实际请求次数未知，只能按上限保守计数。

## 显式生成与维护动作

全部生成和维护能力也由统一入口选择。以下仅展示帮助，不执行写入：

```bash
.venv/bin/python3 scripts/tools.py recommendation assets generate -- --help
.venv/bin/python3 scripts/tools.py download history repack-build -- --help
```

`assets/consistency` 只读核对打包资源，`assets/generate` 显式重建。公司账本浏览器验收使用 `recommendation/web/company-ledger`。历史 `repack-build`、`repack-activate`、`repack-rollback` 和 `repack-finalize` 使用历史协调器与训练证据校验。维护动作在前台运行，各动作按自己的完成状态返回结果。

历史重组的公共报告应放在源目录、目标目录和备份目录之外。即使尚未创建，入口也会为 `history-before-repack`、`history-repack-state.json` 和 `history-repack-activation.json` 保留位置。可省略 `--report`，直接从标准输出读取结果。

## Retained tools

| Tool | Owner | Network | Writes | Output | Resource boundary |
| --- | --- | --- | --- | --- | --- |
| `tools.py` | 公共选择、执行与报告；所属业务实现动作 | 仅显式选中的来源/浏览器/skill run | 标准输出或`--report`指定的仓库外报告 | 白名单聚合JSON | 普通诊断默认180秒；20MiB子输出；限定进程生命周期 |

## 全量文件去留与消费者清点

脚本路径相对 `scripts/`，测试路径相对 `tests/`。下表列出各模块的职责、读写范围和直接消费者。动作以 `core/catalog.py` 为准，统一入口仅加载选中的业务。资源生成归 `recommendation/assets/`，历史重排归 `download/history/repack.py`。

| 当前文件 | 用途 | I/O边界 | 直接消费者 |
| --- | --- | --- | --- |
| `core/__init__.py` | Internal checks selected by scripts/tools.py. | 包初始化；导入不执行动作 | 所属包导入 |
| `core/catalog.py` | Immutable public actions and private worker allowlisting. | 中立路由/类型/校验/投影 | `core/cli.py`、`core/projections.py`、`download/company/commands.py`、`download/company/unit/test_company_document_download_audit.py`、`download/company/unit/test_company_resume_diagnostic.py`、`download/company/unit/test_company_risk_comparison.py`、`download/history/commands.py`、`download/history/unit/test_baostock_request_timings.py`、`download/history/unit/test_baostock_serial_diagnostic.py`、`download/history/unit/test_history_diagnostic_options.py`、`download/history/unit/test_history_publication_audit.py`、`download/history/unit/test_price_field_audit.py`、`download/history/unit/test_price_percentage_units.py`、`download/history/unit/test_price_repair_write_profile.py`、`download/history/unit/test_qfq_sqlite.py`、`download/market/commands.py`、`download/market/unit/test_market_factor_compare.py`、`helpers/shared/tool_cli.py`、`infra/database/commands.py`、`infra/database/unit/test_database_baseline.py`、`infra/disk/commands.py`、`infra/filesystem/unit/test_disk_diagnostic.py`、`recommendation/long/commands.py`、`recommendation/long/unit/test_long_watchlist.py`、`recommendation/pipeline/commands.py`、`recommendation/runtime/unit/test_pipeline_diagnostic_options.py`、`recommendation/web/commands.py`、`recommendation/web/unit/test_company_ledger_tool.py`、`recommendation/web/unit/test_complete_round_observation.py`、`recommendation/web/unit/test_web_diagnostic_options.py`、`system/architecture/contract/test_reusable_diagnostics_contract.py`、`tooling/cli/unit/test_check_entrypoint.py`、`tooling/cli/unit/test_diagnostic_selection.py`、`tooling/execution/unit/test_tools_maintenance.py`、`training/commands.py`、`training/execution/unit/test_training_alignment.py`、`training/execution/unit/test_training_execution_options.py`、`training/execution/unit/test_training_performance.py`、`training/models/unit/test_v5_diagnostic.py`、`training/models/unit/test_v5_lite.py`、`training/resources/unit/test_training_resources.py`、`training/samples/unit/test_v5_samples.py` |
| `core/cli.py` | Route one explicit tool action; unselected business modules stay unloaded. | 中立路由/类型/校验/投影 | `download/company/unit/test_company_database_budget.py`、`download/company/unit/test_company_live_sync_tool.py`、`download/history/unit/test_price_field_audit.py`、`helpers/shared/tool_cli.py`、`recommendation/web/unit/test_shutdown_observation.py`、`tooling/cli/unit/test_check_entrypoint.py`、`tooling/execution/unit/test_tools_maintenance.py`、`tools.py` |
| `core/contracts.py` | Immutable execution and output values for the common tool router. | 中立路由/类型/校验/投影 | `core/cli.py`、`core/execution.py`、`core/projection_values.py`、`core/projections.py`、`download/company/commands.py`、`download/company/company_field_coverage.py`、`download/company/financial_reporting.py`、`download/company/live_sync.py`、`download/company/material_reporting.py`、`download/company/projections.py`、`download/company/reporting.py`、`download/company/source_reporting.py`、`download/company/st_reporting.py`、`download/company/unit/test_company_consumer_audit.py`、`download/company/unit/test_company_database_structure.py`、`download/company/unit/test_company_document_download_audit.py`、`download/company/unit/test_company_field_delivery_tool.py`、`download/company/unit/test_company_field_proof_audit.py`、`download/company/unit/test_company_field_proof_recovery_cli.py`、`download/company/unit/test_company_financial_source_records.py`、`download/company/unit/test_company_material_reporting.py`、`download/company/unit/test_company_pipeline_projection.py`、`download/company/unit/test_company_resume_diagnostic.py`、`download/company/unit/test_company_risk_comparison.py`、`download/company/unit/test_company_source_reporting.py`、`download/company/unit/test_company_st_source_reporting.py`、`download/company/unit/test_company_structured_window.py`、`download/company/unit/test_research_source_report.py`、`download/history/commands.py`、`download/history/repack.py`、`download/history/reporting.py`、`download/history/unit/test_baostock_request_timings.py`、`download/history/unit/test_baostock_serial_diagnostic.py`、`download/history/unit/test_history_diagnostic_options.py`、`download/history/unit/test_history_publication_audit.py`、`download/history/unit/test_qfq_sqlite.py`、`download/market/commands.py`、`download/market/reporting.py`、`download/market/unit/test_market_factor_compare.py`、`engineering/packaging/reporting.py`、`helpers/shared/tool_cli.py`、`helpers/training/scripts/training_execution_performance.py`、`infra/database/commands.py`、`infra/database/database_workspace.py`、`infra/database/reporting.py`、`infra/database/unit/test_database_baseline.py`、`infra/disk/commands.py`、`infra/disk/reporting.py`、`infra/filesystem/unit/test_disk_diagnostic.py`、`recommendation/assets/cli.py`、`recommendation/long/commands.py`、`recommendation/long/reporting.py`、`recommendation/pipeline/commands.py`、`recommendation/pipeline/reporting.py`、`recommendation/runtime/unit/test_pipeline_diagnostic_options.py`、`recommendation/runtime/unit/test_research_readiness.py`、`recommendation/web/commands.py`、`recommendation/web/reporting.py`、`recommendation/web/shutdown.py`、`recommendation/web/shutdown_runtime.py`、`recommendation/web/unit/test_complete_round_reporting.py`、`tooling/cli/unit/test_check_entrypoint.py`、`tooling/execution/unit/test_diagnostic_execution.py`、`tooling/execution/unit/test_tools_maintenance.py`、`tooling/reporting/unit/test_diagnostic_report_limits.py`、`training/commands.py`、`training/execution/unit/test_training_execution_options.py`、`training/execution/unit/test_training_execution_selection_cli.py`、`training/execution/unit/test_training_performance.py`、`training/jobs/benchmark_records.py`、`training/jobs/training_performance.py`、`training/reporting.py`、`training/resources/unit/test_training_resources.py` |
| `core/execution.py` | Execute selected commands with explicit preparation and dependency contracts. | 显式所选命令；中立prepare钩子 | `core/cli.py`、`download/company/unit/test_company_database_budget.py`、`infra/database/unit/test_database_baseline.py`、`recommendation/runtime/unit/test_pipeline_diagnostic_options.py`、`tooling/cli/unit/test_check_entrypoint.py`、`tooling/execution/unit/test_diagnostic_execution.py`、`tooling/execution/unit/test_tools_maintenance.py` |
| `core/paths.py` | Paths owned by the tool checkout, independent of the selected product. | 中立路由/类型/校验/投影 | `core/catalog.py`、`core/cli.py`、`core/process.py`、`download/company/cli.py`、`download/company/commands.py`、`download/company/company_document_download_audit.py`、`download/company/company_field_audit.py`、`download/company/company_field_coverage.py`、`download/company/company_field_proof_audit.py`、`download/company/company_field_replay.py`、`download/company/company_financial_replay.py`、`download/company/company_ocr_audit.py`、`download/company/company_pagination_audit.py`、`download/company/company_pipeline_audit.py`、`download/company/company_query_audit.py`、`download/company/company_resume.py`、`download/company/live_sync.py`、`download/company/options.py`、`download/company/unit/test_company_live_sync_tool.py`、`download/company/unit/test_company_official_financial_audit.py`、`download/company/unit/test_company_source_runtime.py`、`download/history/baostock_concurrency.py`、`download/history/baostock_qfq_shadow.py`、`download/history/cli.py`、`download/history/cninfo_industry_probe.py`、`download/history/download_performance.py`、`download/history/history_daily_capability.py`、`download/history/history_publication_audit.py`、`download/history/history_source_compare.py`、`download/history/history_sources.py`、`download/history/history_sqlite_performance.py`、`download/history/history_write_benchmark.py`、`download/history/industry_cache_measurement.py`、`download/history/official_industry.py`、`download/history/options.py`、`download/history/price_repair_audit.py`、`download/history/repack.py`、`download/history/tencent_download.py`、`download/history/unit/test_history_diagnostic_options.py`、`download/history/unit/test_history_publication_measurement.py`、`download/history/unit/test_official_industry_sources.py`、`download/market/cli.py`、`download/market/exchange_security_master.py`、`download/market/options.py`、`download/market/tencent_quotes.py`、`download/market/tushare_daily.py`、`engineering/packaging/cli.py`、`engineering/quality/cli.py`、`engineering/quality/debt.py`、`engineering/skills/cli.py`、`engineering/skills/workspace.py`、`infra/database/cli.py`、`infra/database/database_baseline.py`、`infra/database/database_layout_comparison.py`、`infra/database/database_workspace.py`、`infra/database/options.py`、`infra/database/unit/test_database_baseline.py`、`infra/disk/cli.py`、`infra/disk/disk_profile.py`、`infra/disk/options.py`、`recommendation/assets/generation.py`、`recommendation/long/cli.py`、`recommendation/long/long_watchlist.py`、`recommendation/long/options.py`、`recommendation/pipeline/cli.py`、`recommendation/pipeline/options.py`、`recommendation/runtime/unit/test_pipeline_diagnostic_options.py`、`recommendation/runtime/unit/test_research_readiness.py`、`recommendation/web/browser_refresh.py`、`recommendation/web/cli.py`、`recommendation/web/company_ledger_browser.py`、`recommendation/web/options.py`、`recommendation/web/shutdown_runtime.py`、`recommendation/web/unit/test_shutdown_observation.py`、`tooling/cli/unit/test_diagnostic_selection.py`、`tooling/execution/unit/test_tools_maintenance.py`、`training/cli.py`、`training/jobs/history_inputs.py`、`training/jobs/training_alignment.py`、`training/jobs/training_performance.py`、`training/models/v5_lite.py`、`training/models/v5_training.py`、`training/options.py`、`training/resources/memory.py`、`training/resources/training_resources.py`、`training/samples/sample_comparison_worker.py`、`training/samples/training_read_comparison.py`、`training/samples/training_samples.py`、`training/samples/v5_samples.py` |
| `core/process.py` | Bounded child processes shared by tools; no business imports. | 限定子进程、超时和20MiB输出 | `core/execution.py`、`infra/database/unit/test_database_baseline.py`、`recommendation/web/unit/test_complete_round_observation.py`、`recommendation/web/unit/test_desktop_dashboard.py`、`recommendation/web/unit/test_shutdown_observation.py`、`tooling/cli/unit/test_check_entrypoint.py`、`tooling/execution/unit/test_tools_maintenance.py` |
| `core/projection_values.py` | 所属包初始化 | 中立路由/类型/校验/投影 | `core/execution.py`、`core/projections.py`、`download/company/company_field_audit.py`、`download/company/company_official_financial_audit.py`、`download/company/company_source_qualification.py`、`download/company/financial_reporting.py`、`download/company/live_sync.py`、`download/company/material_reporting.py`、`download/company/projections.py`、`download/company/reporting.py`、`download/company/source_reporting.py`、`download/history/reporting.py`、`download/market/reporting.py`、`infra/database/reporting.py`、`infra/disk/reporting.py`、`recommendation/long/reporting.py`、`recommendation/pipeline/reporting.py`、`recommendation/web/reporting.py`、`training/reporting.py` |
| `core/projections.py` | Generic result classification and selected-owner report composition. | 中立状态归一与所选报告组装 | `core/cli.py`、`core/execution.py`、`download/company/unit/test_company_consumer_audit.py`、`download/company/unit/test_company_database_structure.py`、`download/company/unit/test_company_document_download_audit.py`、`download/company/unit/test_company_field_delivery_tool.py`、`download/company/unit/test_company_field_proof_audit.py`、`download/company/unit/test_company_field_proof_recovery_cli.py`、`download/company/unit/test_company_financial_source_records.py`、`download/company/unit/test_company_material_reporting.py`、`download/company/unit/test_company_pipeline_projection.py`、`download/company/unit/test_company_resume_diagnostic.py`、`download/company/unit/test_company_risk_comparison.py`、`download/company/unit/test_company_source_reporting.py`、`download/company/unit/test_company_st_source_reporting.py`、`download/company/unit/test_research_source_report.py`、`download/history/unit/test_baostock_request_timings.py`、`download/history/unit/test_baostock_serial_diagnostic.py`、`download/history/unit/test_history_diagnostic_options.py`、`download/history/unit/test_history_publication_audit.py`、`download/history/unit/test_qfq_sqlite.py`、`download/market/unit/test_market_factor_compare.py`、`infra/filesystem/unit/test_disk_diagnostic.py`、`recommendation/pipeline/reporting.py`、`recommendation/runtime/unit/test_pipeline_diagnostic_options.py`、`recommendation/runtime/unit/test_research_readiness.py`、`tooling/cli/unit/test_check_entrypoint.py`、`tooling/reporting/unit/test_diagnostic_report_limits.py`、`training/execution/unit/test_training_performance.py`、`training/resources/unit/test_training_resources.py` |
| `core/reporting.py` | Shared output and measurement helpers for internal runtime diagnostics. | 中立状态归一与所选报告组装 | `core/cli.py`、`download/history/baostock_concurrency.py`、`download/history/baostock_qfq_shadow.py`、`download/history/download_performance.py`、`download/history/history_daily_capability.py`、`download/history/history_industry_preparation.py`、`download/history/history_publication_audit.py`、`download/history/history_source_compare.py`、`download/history/history_sources.py`、`download/history/history_sqlite_performance.py`、`download/history/history_write_benchmark.py`、`download/history/price_repair_audit.py`、`download/history/qfq_sqlite.py`、`download/history/tencent_download.py`、`download/market/exchange_security_master.py`、`download/market/market_factor_compare.py`、`download/market/market_factor_industry.py`、`download/market/tencent_quotes.py`、`download/market/tushare_daily.py`、`infra/database/database_baseline.py`、`recommendation/long/long_watchlist.py`、`recommendation/web/browser_refresh.py`、`recommendation/web/company_ledger_browser.py`、`recommendation/web/web_health.py`、`tooling/reporting/unit/test_runtime_diagnostics_reporting.py`、`training/execution/unit/test_execution_timing.py`、`training/execution/unit/test_selected_training.py`、`training/execution/unit/test_selected_training_shutdown.py`、`training/jobs/training_alignment.py`、`training/jobs/workload_measurement.py`、`training/models/v5_training.py`、`training/resources/training_resources.py`、`training/samples/training_coverage.py` |
| `download/__init__.py` | Internal checks selected by scripts/tools.py. | 包初始化；导入不执行动作 | 所属包导入 |
| `download/company/__init__.py` | Internal checks selected by scripts/tools.py. | 包初始化；导入不执行动作 | 所属包导入 |
| `download/company/cli.py` | Parse only the selected download/company action and validate its inputs. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`download/company/company_resume.py`、`download/company/unit/test_company_field_delivery_tool.py`、`download/company/unit/test_company_financial_alternatives.py`、`download/company/unit/test_company_financial_source_records.py`、`download/company/unit/test_company_official_financial_audit.py`、`download/company/unit/test_company_resume_options.py`、`download/company/unit/test_company_source_options.py`、`download/company/unit/test_company_structured_window.py`、`helpers/shared/tool_cli.py` |
| `download/company/commands.py` | Build only the selected download/company invocation. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`download/company/unit/test_company_field_delivery_tool.py`、`download/company/unit/test_company_financial_alternatives.py`、`download/company/unit/test_company_financial_source_records.py`、`download/company/unit/test_company_official_financial_audit.py`、`download/company/unit/test_company_output_isolation.py`、`download/company/unit/test_company_resume_options.py`、`download/company/unit/test_company_source_options.py`、`download/company/unit/test_company_structured_window.py`、`helpers/shared/tool_cli.py` |
| `download/company/company_column_coverage.py` | Physical column presence across a caller's stock population and published snapshot. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/company_field_coverage.py` |
| `download/company/company_daily_replay.py` | 只读重放冻结日更财报派发前的用途判定。 | 外部三库封签、范围与候选差异 | `core/catalog.py`、`download/company/component/test_company_daily_replay.py` |
| `download/company/company_document_download_audit.py` | Compare bounded requests for recorded failed PDFs without parsing or active writes. | 显式受限来源请求/外部副本或只读审计 | `download/company/company_resume.py`、`download/company/unit/test_company_document_download_audit.py`、`download/company/unit/test_company_field_proof_recovery.py` |
| `download/company/company_failure_audit.py` | Read-only recovery evidence for current company failure identities. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/company_document_download_audit.py`、`download/company/company_query_audit.py`、`download/company/unit/test_company_publication_audit.py` |
| `download/company/company_field_audit.py` | Read-only field population, source agreement and saved query-union diagnostics. | 显式受限来源请求/外部副本或只读审计 | `download/company/company_publication_audit.py`、`download/company/company_resume.py`、`download/company/component/test_company_source_qualification.py`、`download/company/projections.py`、`download/company/unit/test_company_field_delivery_tool.py`、`download/company/unit/test_company_field_diagnostics.py`、`download/company/unit/test_company_financial_admission.py`、`download/company/unit/test_company_publication_audit.py` |
| `download/company/company_field_coverage.py` | Report per-stock field coverage from local company databases and export an Excel workbook. | 只读公司快照，显式输出 Excel | `core/catalog.py`、`download/company/company_field_workbook.py`、`download/company/component/test_company_source_qualification.py` |
| `download/company/company_field_proof_audit.py` | Reprove published field values with current rules and exact local evidence, without writes. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/company_resume.py`、`download/company/unit/test_company_field_proof_audit.py` |
| `download/company/company_field_replay.py` | Replay local company field publication on new external SQLite and text copies. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/company_document_download_audit.py`、`download/company/company_resume.py`、`download/company/company_sync_round_audit.py`、`download/company/component/test_company_new_announcements.py`、`download/company/unit/test_company_field_replay.py` |
| `download/company/company_field_workbook.py` | Render company field coverage for the supplied snapshot as a filterable Excel workbook. | 只读公司快照，显式输出 Excel | `download/company/company_field_coverage.py`、`download/company/component/test_company_source_qualification.py` |
| `download/company/company_financial_alternatives.py` | Bounded Sina/THS report comparisons, without production source admission. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/research_source_compare.py`、`download/company/unit/test_company_financial_alternatives.py` |
| `download/company/company_financial_replay.py` | Replay real financial inputs and reviewed official PDFs in a new isolated publication. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/component/test_company_normalized_round.py`、`download/company/unit/test_company_financial_admission.py` |
| `download/company/company_http_audit.py` | Exercise published company links through the real, locally bound HTTP application. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/company_publication_audit.py`、`download/company/unit/test_company_http_audit.py` |
| `download/company/company_ocr_audit.py` | Compare OCR candidates on seven failed PDFs without changing the source database. | 显式受限来源请求/外部副本或只读审计 | `download/company/company_resume.py`、`download/company/unit/test_company_resume_diagnostic.py` |
| `download/company/company_official_directory_audit.py` | Official metadata replay and one explicitly injected, bounded static transport probe. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/unit/test_company_official_directory.py` |
| `download/company/company_official_financial_audit.py` | Read official same-period material for the existing bounded financial-null audit. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/research_source_compare.py`、`download/company/source_reporting.py`、`download/company/unit/test_company_official_financial_audit.py` |
| `download/company/company_pagination_audit.py` | Compare complete CNInfo record sets at different page sizes without database writes. | 显式受限来源请求/外部副本或只读审计 | `download/company/company_resume.py` |
| `download/company/company_pipeline_audit.py` | Same-document serial/parallel probe with real PDFs and disposable company indexes. | 显式真实sync计量或外部PDF对照；不自动启动 | `download/company/company_resume.py`、`download/company/live_sync.py`、`download/company/unit/test_company_live_sync_tool.py`、`download/company/unit/test_company_resume_diagnostic.py`、`download/company/unit/test_company_sync_measurement.py` |
| `download/company/company_pledge_register_audit.py` | Cross-check a frozen pledge snapshot against supplied ChinaClear and Eastmoney source files. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/company_field_coverage.py`、`download/company/component/test_company_source_qualification.py` |
| `download/company/company_projection.py` | Stage five deterministic JSONL files from a sealed Company publication. | 只读仓库外正式库副本，仅写隔离暂存目录 | `core/catalog.py`、`download/company/component/test_company_shared_projection.py` |
| `download/projection.py` | Validate paths for isolated download projections. | 核验隔离副本和导出路径 | `download/company/company_projection.py`、`download/market/reference_projection.py`、`download/company/company_daily_replay.py` |
| `download/market/reference_projection.py` | Stage a completed reference observation. | 只读仓库外参考库副本，仅写隔离暂存目录 | `core/catalog.py`、`download/market/unit/test_reference_shared_projection.py` |
| `download/company/company_publication_audit.py` | Aggregate local company output and receipt evidence without reading document bodies. | 显式受限来源请求/外部副本或只读审计 | `download/company/company_query_audit.py`、`download/company/company_resume.py`、`download/company/unit/test_company_consumer_audit.py`、`download/company/unit/test_company_database_budget.py`、`download/company/unit/test_company_publication_audit.py` |
| `download/company/company_query_audit.py` | Bounded real CNInfo count/filter audit; local databases are strictly read-only. | 显式受限来源请求/外部副本或只读审计 | `download/company/company_resume.py`、`download/company/unit/test_company_database_budget.py`、`download/company/unit/test_company_database_structure.py`、`download/company/unit/test_company_publication_audit.py`、`download/company/unit/test_company_resume_diagnostic.py`、`download/company/unit/test_company_risk_comparison.py` |
| `download/company/company_repurchase_quality.py` | Compare frozen independent statement annotations with current pure field extraction. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/unit/test_company_repurchase_quality.py` |
| `download/company/company_research_baseline.py` | Explicit current-source codec to typed research baseline; no database admission or migration. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/company_field_replay.py`、`download/company/company_financial_replay.py`、`download/company/component/test_company_new_announcements.py` |
| `download/company/company_resume.py` | Read-only or isolated company audits; live sync has its own foreground action. | 显式受限来源请求/外部副本或只读审计 | `core/catalog.py`、`download/company/commands.py`、`download/company/unit/test_company_consumer_audit.py`、`download/company/unit/test_company_database_budget.py`、`download/company/unit/test_company_field_replay.py`、`download/company/unit/test_company_resume_diagnostic.py`、`download/company/unit/test_company_sync_measurement.py` |
| `download/company/company_risk_comparison.py` | Compare a bounded prior risk baseline with one read-only formal snapshot. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/company_field_replay.py`、`download/company/company_query_audit.py`、`download/company/unit/test_company_risk_comparison.py` |
| `download/company/company_source_qualification.py` | Review frozen company inputs and locate exact local materials before source admission. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/company_field_coverage.py`、`download/company/company_resume.py`、`download/company/component/test_company_source_qualification.py`、`download/company/projections.py` |
| `download/company/company_st_source_audit.py` | Read-only, bounded name-history comparisons; never qualify production ST records. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/research_source_compare.py`、`download/company/unit/test_company_st_source_audit.py`、`download/company/unit/test_company_st_source_reporting.py` |
| `download/company/company_stock_fields.py` | Project one fixed company population from source observations and sealed production reads. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/company_resume.py`、`download/company/company_source_qualification.py`、`download/company/component/test_company_source_qualification.py` |
| `download/company/company_structured_field_audit.py` | Bounded, read-only samples of structured alternatives to company PDF extraction. | 显式受限来源请求/外部副本或只读审计 | `download/company/research_source_compare.py`、`download/company/unit/test_company_field_diagnostics.py`、`download/company/unit/test_company_financial_source_records.py`、`download/company/unit/test_company_structured_field_audit.py` |
| `download/company/company_structured_window_audit.py` | Read-only whole-window reconciliation through the production source decoder. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/research_source_compare.py`、`download/company/unit/test_company_structured_window.py` |
| `download/company/company_sync_round_audit.py` | Exercise normal composition and cancellation recovery in a new external data root. | 按所选动作核实本地凭据、隔离回放或受限查询 | `download/company/unit/test_company_sync_round_audit.py` |
| `download/company/financial_reporting.py` | Validate and project annual income and financial revision probes. | 解析、校验或投影，不执行外部 I/O | `download/company/reporting.py`、`download/company/source_reporting.py`、`download/company/unit/test_company_financial_alternatives.py` |
| `download/company/live_sync.py` | Explicit foreground measurement of the existing company sync against current data. | 显式真实同步及外部计量工件；不自动启动 | `core/catalog.py`、`download/company/unit/test_company_live_sync_tool.py` |
| `download/company/material_reporting.py` | Validate isolated replay evidence and project bounded material excerpts. | 解析、校验或投影，不执行外部 I/O | `download/company/reporting.py` |
| `download/company/options.py` | Immutable inputs owned by the download/company diagnostic adapter. | 业务参数/类型/命令；所选动作持有副作用 | `download/company/cli.py`、`download/company/commands.py`、`download/company/research_source_compare.py`、`download/company/source_queries.py`、`download/company/unit/test_company_output_isolation.py`、`download/company/unit/test_company_source_options.py`、`helpers/shared/tool_cli.py` |
| `download/company/output_paths.py` | Reject company replay outputs that overlap protected runtime locations. | 路径隔离预检；不创建或清理目录 | `download/company/cli.py`、`download/company/commands.py`、`download/company/company_document_download_audit.py`、`download/company/company_field_replay.py`、`download/company/company_financial_replay.py`、`download/company/company_official_directory_audit.py`、`download/company/company_pipeline_audit.py`、`download/company/company_resume.py`、`download/company/company_sync_round_audit.py`、`download/company/research_source_compare.py`、`download/company/unit/test_company_output_isolation.py` |
| `download/company/projections.py` | 核验并投影公司发布、风险对照及恢复证据 | 所选业务状态/字段投影；无独立I/O | `download/company/material_reporting.py`、`download/company/reporting.py` |
| `download/company/report_values.py` | Scalar bounds shared by company source and publication reports. | 解析、校验或投影，不执行外部 I/O | `download/company/financial_reporting.py`、`download/company/material_reporting.py`、`download/company/source_reporting.py`、`download/company/st_reporting.py` |
| `download/company/reporting.py` | Company source and publication diagnostic projections. | 所选业务状态/字段投影；无独立I/O | `core/catalog.py`、`download/company/unit/test_company_st_source_reporting.py`、`download/company/unit/test_company_structured_window.py` |
| `download/company/research_source_compare.py` | Read-only qualification of production company evidence source adapters. | 显式受限来源请求/外部副本或只读审计 | `core/catalog.py`、`download/company/commands.py`、`download/company/unit/test_company_financial_source_records.py`、`download/company/unit/test_company_source_runtime.py`、`download/company/unit/test_company_structured_field_audit.py` |
| `download/company/source_queries.py` | Bound company source requests before loading the audit and HTTP implementations. | 解析、校验或投影，不执行外部 I/O | `download/company/cli.py`、`download/company/commands.py`、`download/company/company_financial_alternatives.py`、`download/company/company_structured_field_audit.py`、`download/company/company_structured_window_audit.py`、`download/company/financial_reporting.py`、`download/company/research_source_compare.py`、`download/company/source_reporting.py`、`download/company/unit/test_company_financial_alternatives.py`、`download/company/unit/test_company_structured_field_audit.py`、`download/company/unit/test_company_structured_window.py` |
| `download/company/source_reporting.py` | Validate structured source queries and project field-level evidence. | 解析、校验或投影，不执行外部 I/O | `download/company/reporting.py` |
| `download/company/st_reporting.py` | Validate and project bounded ST name-history comparisons. | 解析、校验或投影，不执行外部 I/O | `download/company/reporting.py` |
| `download/history/__init__.py` | Internal checks selected by scripts/tools.py. | 包初始化；导入不执行动作 | 所属包导入 |
| `download/history/baostock_concurrency.py` | Run an isolated BaoStock serial rate-limit experiment. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py`、`download/history/unit/test_baostock_request_timings.py`、`download/history/unit/test_baostock_serial_diagnostic.py` |
| `download/history/baostock_qfq_shadow.py` | Read-only BaoStock qfq reuse shadow report for the active history snapshot. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py`、`download/history/unit/test_baostock_qfq_shadow.py` |
| `download/history/cli.py` | Parse only the selected download/history action and validate its inputs. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`download/history/unit/test_cninfo_industry_probe.py`、`download/history/unit/test_history_tool_options.py`、`download/history/unit/test_industry_cache_measurement.py`、`download/history/unit/test_official_industry_sources.py`、`download/history/unit/test_price_percentage_units.py`、`helpers/shared/tool_cli.py`、`tooling/cli/unit/test_tools_control_options.py` |
| `download/history/cninfo_industry_probe.py` | 比较巨潮多代码请求的三种编码与逐股完整记录 | 仅显式网络／外部原件，不发布行业；空返回与失败分别报告 | `download/history/history_industry_preparation.py`、`download/history/unit/test_cninfo_industry_probe.py` |
| `download/history/commands.py` | Build only the selected download/history invocation. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`download/history/unit/test_cninfo_industry_probe.py`、`download/history/unit/test_history_tool_options.py`、`download/history/unit/test_industry_cache_measurement.py`、`download/history/unit/test_official_industry_sources.py`、`helpers/shared/tool_cli.py` |
| `download/history/download_performance.py` | Offline download persistence measurements on disposable, synthetic databases. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py` |
| `download/history/history_daily_capability.py` | Audit the configured daily-history sources without writing an archive. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py`、`download/history/unit/test_history_daily_capability.py` |
| `download/history/history_fallback.py` | Remote daily-history fallback for the standalone source diagnostic. | 显式受限来源/只读发布或外部fixture | `download/history/history_sources.py`、`helpers/recommendation/market_data.py` |
| `download/history/history_industry_preparation.py` | 行业来源／批量协议／缓存分段计量的显式分派 | 候选只写显式仓库外原件、投影或测量库，不发布行业／历史 | `core/catalog.py`、`download/history/commands.py`、`download/history/unit/test_cninfo_industry_probe.py`、`download/history/unit/test_official_industry_sources.py` |
| `download/history/history_parquet.py` | Offline Parquet candidate, derived exclusively from a pinned SQLite publication. | 显式受限来源/只读发布或外部fixture | `download/history/unit/test_history_parquet.py`、`training/samples/training_read_comparison.py` |
| `download/history/history_publication_audit.py` | Read-only verification of published history and durable download receipts. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py`、`download/history/price_percentage_units.py`、`download/history/qfq_sqlite.py`、`download/history/unit/test_history_publication_audit.py`、`download/history/unit/test_price_field_audit.py`、`download/history/unit/test_price_percentage_units.py` |
| `download/history/history_publication_measurement.py` | Scoped publication profiling in an isolated diagnostic worker; never installed in the product. | 显式受限来源/只读发布或外部fixture | `download/history/history_write_benchmark.py`、`download/history/price_repair_audit.py`、`download/history/unit/test_publication_measurement.py`、`download/history/unit/test_history_publication_measurement.py`、`download/history/unit/test_price_repair_write_profile.py` |
| `download/history/history_source_compare.py` | Bounded same-input history pipelines; network and temporary output only. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py` |
| `download/history/history_sources.py` | Sample feature and raw/qfq outcome histories in bounded worker waves. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py`、`download/history/unit/test_history_sources.py` |
| `download/history/history_sqlite_performance.py` | Read-only physical layout summary for the published monthly history SQLite databases. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py`、`download/history/unit/test_history_diagnostic_options.py`、`download/history/unit/test_history_preload_reporting.py`、`training/research/unit/infra/test_history_training_input.py` |
| `download/history/history_write_benchmark.py` | Repeatable offline first-build and incremental-write measurements outside active data. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py`、`download/history/unit/test_publication_measurement.py`、`download/history/unit/test_history_publication_measurement.py`、`helpers/training/scripts/benchmark_history.py`、`infra/database/database_baseline.py`、`infra/database/database_layout_comparison.py`、`training/samples/sample_comparison_worker.py`、`training/samples/training_read_comparison.py` |
| `download/history/industry_cache_measurement.py` | 在真实原件及全新HDD库上测量逐份与合批保存 | 零网络；固定五轮或五对，原件／源码守卫和精确读回；不签全市场性能 | `download/history/history_industry_preparation.py`、`download/history/unit/test_industry_cache_measurement.py` |
| `download/history/official_industry.py` | Collect immutable official source candidates outside product data; never publish industry facts. | 读取隔离资料或显式采集候选，禁止发布 | `download/history/history_industry_preparation.py`、`download/history/unit/test_official_industry_sources.py` |
| `download/history/options.py` | Immutable inputs owned by the download/history diagnostic adapter. | 业务参数/类型/命令；所选动作持有副作用 | `download/history/cli.py`、`download/history/commands.py`、`helpers/shared/tool_cli.py` |
| `download/history/price_audit_sources.py` | 历史价格审计共用的停止预算、主库与 WAL 文件核验。 | 只读显式输入，无独立入口 | `download/history/history_publication_audit.py`、`download/history/price_percentage_units.py`、`download/history/qfq_sqlite.py`、`download/history/unit/test_price_field_audit.py`、`download/history/unit/test_price_percentage_units.py` |
| `download/history/price_percentage_units.py` | Bounded, source-evidenced percentage diagnostics; never a repair or full price audit. | 读取隔离资料或显式采集候选，禁止发布 | `download/history/history_publication_audit.py`、`download/history/unit/test_price_percentage_units.py` |
| `download/history/price_repair_audit.py` | Profile an existing automatic repair journal on an isolated annual SQLite copy. | 源资料只读／隔离年度库写入，不联网 | `core/catalog.py`、`download/history/commands.py`、`download/history/unit/test_price_repair_write_profile.py` |
| `download/history/qfq_sqlite.py` | Read-only integrity and paired-publication audit of the shared daily window. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py`、`download/history/unit/test_history_diagnostic_options.py`、`download/history/unit/test_price_field_audit.py`、`download/history/unit/test_qfq_sqlite.py` |
| `download/history/repack.py` | Explicit foreground actions for the fixed-path history partition repack. | 前台维护；保留隔离与训练证据围栏 | `core/catalog.py`、`download/history/unit/test_history_repack_options.py`、`tooling/execution/unit/test_tools_maintenance.py` |
| `download/history/reporting.py` | History diagnostic evidence projections. | 所选业务状态/字段投影；无独立I/O | `core/catalog.py` |
| `download/history/st_checkpoint_comparison.py` | Compare ST checkpoint reads and writes on disposable databases with fixed name histories. | 读取隔离资料或显式采集候选，禁止发布 | `download/history/download_performance.py`、`download/history/unit/test_history_reference_codec.py` |
| `download/history/tencent_download.py` | Measure the actual Tencent qfq updater and compare history tails without publication. | 显式受限来源/只读发布或外部fixture | `core/catalog.py`、`download/history/commands.py`、`download/history/component/test_qfq_progress.py`、`download/history/unit/test_history_diagnostic_options.py`、`download/history/unit/test_tencent_history_coverage.py` |
| `download/market/__init__.py` | Internal checks selected by scripts/tools.py. | 包初始化；导入不执行动作 | 所属包导入 |
| `download/market/cli.py` | Parse only the selected download/market action and validate its inputs. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`download/market/unit/test_market_tool_options.py`、`helpers/shared/tool_cli.py`、`tooling/cli/unit/test_tools_control_options.py` |
| `download/market/commands.py` | Build only the selected download/market invocation. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`download/market/unit/test_market_tool_options.py`、`helpers/shared/tool_cli.py` |
| `download/market/exchange_security_master.py` | Probe the official SSE/SZSE security-master snapshot and report bounded coverage counts. | 显式受限来源请求/只读输入；不发布 | `core/catalog.py`、`download/market/commands.py`、`download/market/unit/test_security_master_probe.py` |
| `download/market/market_factor_audit.py` | Field-level completeness projections for supplier/factor diagnostics. | 显式受限来源请求/只读输入；不发布 | `download/market/market_factor_compare.py`、`download/market/unit/test_market_factor_compare.py` |
| `download/market/market_factor_auxiliary.py` | Bounded, read-only probes for inputs unavailable from spot quote endpoints. | 显式受限来源请求/只读输入；不发布 | `download/market/market_factor_compare.py`、`download/market/unit/test_market_factor_compare.py` |
| `download/market/market_factor_budget.py` | Hard wall-clock budgets for live market-factor diagnostics. | 显式受限来源请求/只读输入；不发布 | `download/company/cli.py`、`download/company/source_queries.py`、`download/market/cli.py`、`download/market/market_factor_compare.py`、`download/market/unit/test_market_factor_compare.py` |
| `download/market/market_factor_compare.py` | Bounded live quote comparisons with fixed qfq inputs and isolated production scoring. | 显式受限来源请求/只读输入；不发布 | `core/catalog.py`、`download/market/commands.py`、`download/market/unit/test_market_factor_compare.py` |
| `download/market/market_factor_eastmoney.py` | Diagnostic-only Eastmoney spot probe; this endpoint has no production lane. | 显式受限来源请求/只读输入；不发布 | `download/market/market_factor_compare.py`、`download/market/unit/test_market_factor_compare.py` |
| `download/market/market_factor_industry.py` | Current CNINFO industry-reference capability for market-factor comparisons. | 显式受限来源请求/只读输入；不发布 | `download/market/market_factor_compare.py`、`download/market/unit/test_market_factor_compare.py` |
| `download/market/market_factor_inputs.py` | Read-only, fixed local inputs for real supplier comparisons. | 显式受限来源请求/只读输入；不发布 | `download/market/market_factor_audit.py`、`download/market/market_factor_compare.py`、`download/market/tencent_quotes.py`、`download/market/unit/test_market_factor_compare.py`、`download/market/unit/test_tencent_quotes.py` |
| `download/market/market_factor_routes.py` | Route plans for the live market-factor comparison. | 显式受限来源请求/只读输入；不发布 | `download/market/market_factor_compare.py` |
| `download/market/market_factor_text.py` | Human-readable terminal projection for the market factor comparison. | 显式受限来源请求/只读输入；不发布 | `download/market/reporting.py`、`download/market/unit/test_market_factor_compare.py` |
| `download/market/options.py` | Immutable inputs owned by the download/market diagnostic adapter. | 业务参数/类型/命令；所选动作持有副作用 | `download/market/cli.py`、`download/market/commands.py`、`helpers/shared/tool_cli.py` |
| `download/market/reporting.py` | Market diagnostics, source evidence and the explicitly selected text view. | 所选业务状态/字段投影；无独立I/O | `core/catalog.py` |
| `download/market/tencent_quotes.py` | Sample Tencent quotes repeatedly and report source-version stability and request latency. | 显式受限来源请求/只读输入；不发布 | `core/catalog.py`、`download/market/commands.py`、`download/market/unit/test_tencent_quotes.py` |
| `download/market/tushare_daily.py` | Probe the configured Tushare daily capability without exposing credentials or prices. | 显式受限来源请求/只读输入；不发布 | `core/catalog.py`、`download/market/commands.py`、`download/market/unit/test_tushare_daily.py` |
| `engineering/__init__.py` | Internal checks selected by scripts/tools.py. | 包初始化；导入不执行动作 | 所属包导入 |
| `engineering/packaging/__init__.py` | Repository tool package. | 包初始化；导入不执行动作 | 所属包导入 |
| `engineering/packaging/cli.py` | Install the built wheel outside the repository and verify public entrypoints and resources. | 显式隔离venv安装；不切换活动环境 | `core/catalog.py` |
| `engineering/packaging/reporting.py` | Installed-wheel public evidence projection. | 所选业务状态/字段投影；无独立I/O | `core/catalog.py` |
| `engineering/quality/__init__.py` | Opt-in source transformations; importing this package performs no work. | 包初始化；导入不执行动作 | 所属包导入 |
| `engineering/quality/cli.py` | Explicit opt-in commands; the existing no-argument gate is unchanged. | 审计只读；format/rename另需授权 | `core/catalog.py`、`tooling/quality/unit/test_code_quality_tools.py` |
| `engineering/quality/debt.py` | Keep refactor naming and complexity debt from changing without review. | 审计只读；format/rename另需授权 | `core/catalog.py`、`system/architecture/contract/test_refactor_quality_gate.py` |
| `engineering/quality/files.py` | Bounded source selection and optimistic, per-file replacement. | 审计只读；format/rename另需授权 | `engineering/quality/cli.py`、`engineering/quality/formatting.py`、`engineering/quality/naming.py`、`system/architecture/contract/test_professional_naming_contract.py`、`tooling/quality/unit/test_code_quality_tools.py` |
| `engineering/quality/formatting.py` | Deterministic comma policy followed by the pinned Ruff formatter. | 审计只读；format/rename另需授权 | `engineering/quality/cli.py`、`tooling/quality/unit/test_code_quality_tools.py` |
| `engineering/quality/manifest.py` | Strict JSON boundary for reviewable, content-bound rename batches. | 审计只读；format/rename另需授权 | `engineering/quality/cli.py`、`engineering/quality/rename_worker.py`、`tooling/quality/unit/test_code_quality_tools.py` |
| `engineering/quality/naming.py` | Single machine rule set for opt-in naming audits and rename admission. | 审计只读；format/rename另需授权 | `engineering/quality/cli.py`、`engineering/quality/rename_worker.py`、`system/architecture/contract/test_professional_naming_contract.py`、`tooling/quality/unit/test_code_quality_tools.py` |
| `engineering/quality/rename_worker.py` | Rope runs only in a disposable source copy under a parent-enforced timeout. | 审计只读；format/rename另需授权 | `core/catalog.py`、`engineering/quality/cli.py`、`tooling/quality/unit/test_code_quality_tools.py` |
| `engineering/skills/__init__.py` | Opt-in, isolated behavioral evaluation of the repository skills. | 包初始化；导入不执行动作 | 所属包导入 |
| `engineering/skills/cases.py` | Small synthetic tasks; acceptance rules remain outside the agent workspace. | compare只读；run为显式付费推理与外部合成目录 | `engineering/skills/cli.py`、`tooling/quality/unit/test_skill_evaluation.py` |
| `engineering/skills/cli.py` | Opt-in CLI; no model requests occur when imported or when running tests/help. | compare只读；run为显式付费推理与外部合成目录 | `core/catalog.py`、`tooling/cli/unit/test_check_entrypoint.py` |
| `engineering/skills/contracts.py` | Immutable inputs and evidence; JSON is decoded only by trace/report adapters. | compare只读；run为显式付费推理与外部合成目录 | `engineering/skills/cases.py`、`engineering/skills/cli.py`、`engineering/skills/process.py`、`engineering/skills/reports.py`、`engineering/skills/scoring.py`、`engineering/skills/trace.py`、`engineering/skills/workspace.py`、`tooling/quality/unit/test_skill_evaluation.py` |
| `engineering/skills/process.py` | Bounded subprocess lifetime, including descendants and combined output. | compare只读；run为显式付费推理与外部合成目录 | `engineering/skills/cli.py`、`tooling/quality/unit/test_skill_evaluation.py` |
| `engineering/skills/reports.py` | Explicit JSON/Markdown projection and bounded report comparison. | compare只读；run为显式付费推理与外部合成目录 | `engineering/skills/cli.py`、`tooling/quality/unit/test_skill_evaluation.py` |
| `engineering/skills/scoring.py` | Independent static and Git acceptance checks; never execute generated Python. | compare只读；run为显式付费推理与外部合成目录 | `engineering/skills/cli.py`、`tooling/quality/unit/test_skill_evaluation.py` |
| `engineering/skills/trace.py` | Decode Codex exec JSONL conservatively; unknown events never prove a pass. | compare只读；run为显式付费推理与外部合成目录 | `engineering/skills/cli.py`、`tooling/quality/unit/test_skill_evaluation.py` |
| `engineering/skills/workspace.py` | Disposable repositories, with no production files or original remote copied. | compare只读；run为显式付费推理与外部合成目录 | `engineering/skills/cli.py`、`engineering/skills/scoring.py`、`tooling/quality/unit/test_skill_evaluation.py` |
| `infra/__init__.py` | Internal checks selected by scripts/tools.py. | 包初始化；导入不执行动作 | 所属包导入 |
| `infra/shared_preview.py` | 仓库外核验 Company、证券参考和指定的完整模型对，预览文件和记录差异。 | 默认只读，显式生成隔离清单 | `core/catalog.py`、`infra/filesystem/unit/test_shared_preview.py` |
| `infra/shared_read.py` | 测量隔离读取器预载、内存轮读和压缩估算。 | 仓库外样本只读 | `infra/shared_preview.py`、`infra/filesystem/unit/test_shared_preview.py` |
| `infra/database/__init__.py` | Repository tool package. | 包初始化；导入不执行动作 | 所属包导入 |
| `infra/database/cli.py` | Parse only the selected infra/database action and validate its inputs. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py` |
| `infra/database/commands.py` | Build only the selected infra/database invocation. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py` |
| `infra/database/company_measurement_inputs.py` | Explicit synthetic normalized inputs shared by isolated persistence measurements. | 解析、校验或投影，不执行外部 I/O | `download/company/performance/test_company_evidence_sqlite.py`、`download/history/download_performance.py`、`infra/database/database_baseline.py`、`infra/database/database_layout_comparison.py`、`infra/database/unit/test_company_measurement_inputs.py` |
| `infra/database/database_baseline.py` | Offline joint/single sync and startup-input baselines on disposable databases. | 显式外部fixture；有界SQLite与子进程 | `core/catalog.py`、`infra/database/commands.py`、`infra/database/unit/test_database_baseline.py` |
| `infra/database/database_layout_comparison.py` | Isolated, alternating measurements of the retired and current persistence layouts. | 显式外部fixture；有界SQLite与子进程 | `core/catalog.py`、`download/history/history_write_benchmark.py`、`infra/database/unit/test_database_layout_options.py` |
| `infra/database/database_measurement.py` | Scoped SQLite instrumentation for isolated diagnostic workers only. | 显式外部fixture；有界SQLite与子进程 | `download/history/history_publication_measurement.py`、`download/history/history_sqlite_performance.py`、`download/history/history_write_benchmark.py`、`download/history/industry_cache_measurement.py`、`download/history/price_repair_audit.py`、`download/history/st_checkpoint_comparison.py`、`download/history/unit/test_price_repair_write_profile.py`、`infra/database/database_baseline.py`、`infra/database/unit/test_database_baseline.py` |
| `infra/database/database_workspace.py` | Explicit external database workspaces and truthful filesystem evidence. | 显式外部fixture；有界SQLite与子进程 | `download/history/commands.py`、`infra/database/commands.py`、`infra/database/unit/test_database_baseline.py`、`training/samples/training_samples.py`、`training/samples/unit/test_training_sample_options.py` |
| `infra/database/options.py` | Immutable inputs owned by the infra/database diagnostic adapter. | 业务参数/类型/命令；所选动作持有副作用 | `helpers/shared/tool_cli.py`、`infra/database/cli.py`、`infra/database/commands.py` |
| `infra/database/reporting.py` | Technical diagnostic result projection for this owner. | 所选业务状态/字段投影；无独立I/O | `core/catalog.py` |
| `infra/disk/__init__.py` | Repository tool package. | 包初始化；导入不执行动作 | 所属包导入 |
| `infra/disk/cli.py` | Parse only the selected infra/disk action and validate its inputs. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py` |
| `infra/disk/commands.py` | Build only the selected infra/disk invocation. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py` |
| `infra/disk/disk_policy_audit.py` | Read-only source inventory of the shared SQLite policy injection boundary. | 只读介质/策略盘点；不作性能通过证据 | `infra/disk/disk_profile.py`、`infra/filesystem/unit/test_disk_diagnostic.py` |
| `infra/disk/disk_profile.py` | Read-only disk inventory for the unified diagnostic command. | 只读介质/策略盘点；不作性能通过证据 | `core/catalog.py`、`infra/disk/commands.py`、`infra/filesystem/unit/test_disk_diagnostic.py` |
| `infra/disk/options.py` | Immutable inputs owned by the infra/disk diagnostic adapter. | 业务参数/类型/命令；所选动作持有副作用 | `helpers/shared/tool_cli.py`、`infra/disk/cli.py`、`infra/disk/commands.py` |
| `infra/disk/reporting.py` | Technical diagnostic result projection for this owner. | 所选业务状态/字段投影；无独立I/O | `core/catalog.py` |
| `recommendation/__init__.py` | Internal checks selected by scripts/tools.py. | 包初始化；导入不执行动作 | 所属包导入 |
| `recommendation/assets/__init__.py` | Repository tool package. | 包初始化；导入不执行动作 | 所属包导入 |
| `recommendation/assets/cli.py` | Explicit, separately selected watchlist consistency and generation actions. | consistency只读；generate显式重建JS | `core/catalog.py`、`recommendation/assets/unit/test_watchlist_asset_commands.py`、`tooling/cli/unit/test_check_entrypoint.py`、`tooling/execution/unit/test_tools_maintenance.py` |
| `recommendation/assets/generation.py` | Generate the packaged long-watchlist JavaScript asset from its JSON source. | consistency只读；generate显式重建JS | `recommendation/assets/cli.py`、`recommendation/assets/unit/test_watchlist_asset_commands.py`、`tooling/execution/unit/test_tools_maintenance.py` |
| `recommendation/long/__init__.py` | Repository tool package. | 包初始化；导入不执行动作 | 所属包导入 |
| `recommendation/long/cli.py` | Parse only the selected recommendation/long action and validate its inputs. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py`、`recommendation/long/unit/test_long_tool_options.py` |
| `recommendation/long/commands.py` | Build only the selected recommendation/long invocation. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py`、`recommendation/long/unit/test_long_tool_options.py` |
| `recommendation/long/long_watchlist.py` | Read-only admission audit; supplier coverage never proves absence of unknown risk. | 只读准入；不发布、不评分 | `core/catalog.py`、`recommendation/long/commands.py`、`recommendation/long/unit/test_long_watchlist.py` |
| `recommendation/long/options.py` | Immutable inputs owned by the recommendation/long diagnostic adapter. | 业务参数/类型/命令；所选动作持有副作用 | `helpers/shared/tool_cli.py`、`recommendation/long/cli.py`、`recommendation/long/commands.py` |
| `recommendation/long/reporting.py` | Long watchlist admission result projection. | 所选业务状态/字段投影；无独立I/O | `core/catalog.py` |
| `recommendation/pipeline/close_capture.py` | 八组合成收盘，逐档回读四套正式研究写入路径 | 只读显式输入，在独立新目录写合成记录 | `core/catalog.py` 的 close-capture、`recommendation/runtime/unit/test_close_capture.py` |
| `recommendation/pipeline/cli.py` | Parse only the selected recommendation/pipeline action and validate its inputs. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py`、`recommendation/web/cli.py` |
| `recommendation/pipeline/commands.py` | Build only the selected recommendation/pipeline invocation. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py` |
| `recommendation/pipeline/options.py` | Immutable inputs owned by the recommendation/pipeline diagnostic adapter. | 业务参数/类型/命令；所选动作持有副作用 | `helpers/shared/tool_cli.py`、`recommendation/pipeline/cli.py`、`recommendation/pipeline/commands.py`、`recommendation/web/options.py` |
| `recommendation/pipeline/reporting.py` | Pipeline snapshot and readiness status, evidence and local degradation. | 所选业务状态/字段投影；无独立I/O | `core/catalog.py`、`tooling/cli/unit/test_check_entrypoint.py` |
| `recommendation/web/__init__.py` | Repository tool package. | 包初始化；导入不执行动作 | 所属包导入 |
| `recommendation/web/browser_refresh.py` | 在独立回环服务每秒发布一批合成价格，核对快照身份、SSE 发布耗时和 Firefox 绘制，调度尝试另计。 | 显式只读Web/浏览器；临时资源受限 | `core/catalog.py`、`recommendation/web/commands.py`、`recommendation/web/unit/test_desktop_dashboard.py`、`recommendation/web/unit/test_web_diagnostic_options.py` |
| `recommendation/web/browser_session.py` | Own bounded Chrome DevTools commands and the injected browser process family. | 显式HTTP工厂与ProcessFamily；无独立命令，不依赖tests | `helpers/recommendation/desktop_dashboard.py`、`recommendation/web/browser_refresh.py`、`recommendation/web/unit/test_browser_session.py`、`recommendation/web/unit/test_desktop_dashboard.py` |
| `recommendation/web/cli.py` | Parse only the selected recommendation/web action and validate its inputs. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py`、`recommendation/web/unit/test_web_tool_options.py` |
| `recommendation/web/commands.py` | Build only the selected recommendation/web invocation. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py`、`recommendation/web/unit/test_web_tool_options.py` |
| `recommendation/web/company_ledger_browser.py` | Render the production score column and drawer in isolated desktop Chrome. | 显式只读Web/浏览器；临时资源受限 | `core/catalog.py`、`recommendation/web/commands.py`、`recommendation/web/unit/test_company_ledger_tool.py` |
| `recommendation/web/complete_round_observation.py` | Bounded live batch evidence for the existing Web health diagnostic. | 所选本地服务的有界采样 | `recommendation/web/unit/test_complete_round_observation.py`、`recommendation/web/web_health.py` |
| `recommendation/web/complete_round_stream.py` | Bounded incremental framing for the diagnostic SSE connection. | 解析、校验或投影，不执行外部 I/O | `recommendation/web/complete_round_observation.py`、`recommendation/web/unit/test_complete_round_stream.py` |
| `recommendation/web/options.py` | Immutable inputs owned by the recommendation/web diagnostic adapter. | 业务参数/类型/命令；所选动作持有副作用 | `helpers/shared/tool_cli.py`、`recommendation/web/cli.py`、`recommendation/web/commands.py` |
| `recommendation/web/reporting.py` | Read-only Web and browser diagnostic projections. | 所选业务状态/字段投影；无独立I/O | `core/catalog.py`、`recommendation/web/unit/test_complete_round_reporting.py`、`tooling/cli/unit/test_check_entrypoint.py` |
| `recommendation/web/shutdown.py` | Observe one explicitly identified Linux process; SIGTERM requires --send-sigterm. | 只读观测，仅显式授权时向指定进程发信号 | `recommendation/web/shutdown_cli.py`、`recommendation/web/shutdown_runtime.py`、`recommendation/web/unit/test_shutdown_observation.py` |
| `recommendation/web/shutdown_cli.py` | 解析退出观测命令，校验外部 PID 或显式启动参数。 | 默认只读，发信号或启动需显式选择 | `core/catalog.py`、`recommendation/web/unit/test_owned_shutdown_runtime.py`、`recommendation/web/unit/test_shutdown_observation.py` |
| `recommendation/web/shutdown_runtime.py` | Validate an explicitly owned production run, without controlling external services. | 只管理显式启动的进程及其进程族 | `recommendation/web/shutdown_cli.py`、`recommendation/web/unit/test_owned_shutdown_runtime.py` |
| `recommendation/web/web_health.py` | 采集并校验 Web 状态和榜单样本 | 显式只读Web/浏览器；临时资源受限 | `core/catalog.py`、`recommendation/web/commands.py`、`recommendation/web/unit/test_complete_round_observation.py`、`recommendation/web/unit/test_web_health.py`、`recommendation/web/unit/test_web_tool_options.py` |
| `recommendation/web/web_health_contract.py` | Typed parsing boundary for sanitized 统一 Web-health samples. | 显式只读Web/浏览器；临时资源受限 | `recommendation/web/complete_round_observation.py`、`recommendation/web/unit/test_web_health.py`、`recommendation/web/web_health.py`、`recommendation/web/web_health_findings.py`、`recommendation/web/web_health_report.py` |
| `recommendation/web/web_health_findings.py` | Check individual samples, consecutive observations and freeze consistency without I/O. | 解析、校验或投影，不执行外部 I/O | `recommendation/web/unit/test_web_health.py`、`recommendation/web/web_health.py`、`recommendation/web/web_health_report.py` |
| `recommendation/web/web_health_report.py` | Project only the diagnostic evidence selected for the Web health report. | 解析、校验或投影，不执行外部 I/O | `recommendation/web/unit/test_web_health.py`、`recommendation/web/web_health.py` |
| `tools.py` | Repository tools: select exactly one business/module/action. | 仅选择；执行边界由所选动作负责 | `Makefile`、`README.md`、`core/__init__.py`、`core/catalog.py`、`core/cli.py`、`download/__init__.py`、`download/company/__init__.py`、`download/history/__init__.py`、`download/history/download_performance.py`、`download/history/unit/test_history_diagnostic_options.py`、`download/market/__init__.py`、`engineering/__init__.py`、`engineering/quality/cli.py`、`engineering/quality/debt.py`、`infra/__init__.py`、`infra/database/database_baseline.py`、`infra/database/database_layout_comparison.py`、`recommendation/__init__.py`、`recommendation/runtime/unit/test_pipeline_diagnostic_options.py`、`recommendation/web/unit/test_shutdown_observation.py`、`system/architecture/contract/test_current_product_contract.py`、`system/architecture/contract/test_reusable_diagnostics_contract.py`、`system/architecture/contract/test_test_command_contract.py`、`system/entrypoints/contract/test_entry_contract.py`、`tooling/cli/unit/test_check_entrypoint.py`、`tooling/cli/unit/test_diagnostic_selection.py`、`training/__init__.py`、`training/execution/unit/test_training_output_isolation.py`、`training/jobs/training_performance.py`、`training/resources/unit/test_training_resources.py`、`training/samples/training_samples.py`、`training/samples/unit/test_training_sample_options.py` |
| `training/__init__.py` | Internal checks selected by scripts/tools.py. | 包初始化；导入不执行动作 | 所属包导入 |
| `training/cli.py` | Parse only the selected training action and validate its inputs. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py`、`tooling/cli/unit/test_tools_control_options.py`、`training/execution/unit/test_training_execution_selection_cli.py`、`training/execution/unit/test_training_output_isolation.py`、`training/samples/unit/test_training_sample_options.py` |
| `training/commands.py` | Build only the selected training invocation. | 业务参数/类型/命令；所选动作持有副作用 | `core/cli.py`、`helpers/shared/tool_cli.py`、`training/execution/unit/test_training_execution_options.py`、`training/execution/unit/test_training_execution_selection_cli.py`、`training/samples/unit/test_training_sample_options.py` |
| `training/jobs/__init__.py` | Repository tool package. | 包初始化；导入不执行动作 | 所属包导入 |
| `training/jobs/benchmark_process.py` | Cancel one owned Linux benchmark tree across process groups and sessions. | 显式隔离输入和测量，不写活动模型 | `training/execution/unit/test_training_benchmark_process.py` |
| `training/jobs/benchmark_records.py` | Review durable complete-training child reports and aggregate reviewed evidence. | 显式隔离输入和测量，不写活动模型 | `training/execution/unit/test_training_benchmark_records.py` |
| `training/jobs/history_inputs.py` | Inspect published inputs and prepare independently verified external copies. | 显式隔离输入和测量，不写活动模型 | `training/execution/unit/test_training_alignment.py`、`training/jobs/training_alignment.py` |
| `training/jobs/training_alignment.py` | 组织隔离训练作业并核对执行结果 | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `core/catalog.py`、`tooling/cli/unit/test_check_entrypoint.py`、`training/commands.py`、`training/execution/unit/test_scheduling_candidates.py`、`training/execution/unit/test_training_alignment.py`、`training/execution/unit/test_training_execution_candidates.py`、`training/execution/unit/test_training_execution_performance.py`、`training/execution/unit/test_training_output_isolation.py`、`training/execution/unit/test_training_performance.py`、`training/jobs/training_performance.py` |
| `training/jobs/training_performance.py` | Plan fresh, directly supervised training processes for comparable benchmark rounds. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `helpers/training/scripts/training_execution_performance.py`、`training/commands.py`、`training/execution/unit/test_training_benchmark_records.py`、`training/execution/unit/test_training_execution_options.py`、`training/execution/unit/test_training_execution_performance.py`、`training/execution/unit/test_training_execution_selection_cli.py`、`training/execution/unit/test_training_output_isolation.py`、`training/execution/unit/test_training_performance.py`、`training/jobs/benchmark_records.py`、`training/jobs/training_alignment.py`、`training/jobs/workload_measurement.py`、`training/models/unit/test_training_model_fingerprints.py`、`training/reporting.py` |
| `training/jobs/training_source_guard.py` | Keep diagnostic fitting on published history read-only, including due projections. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `training/execution/unit/test_training_alignment.py`、`training/jobs/training_alignment.py`、`training/samples/v5_quality_samples.py` |
| `training/jobs/workload_measurement.py` | Measure fit and controlled sample preparation after the product checkout is selected. | 显式隔离输入和测量，不写活动模型 | `training/execution/unit/test_training_alignment.py`、`training/jobs/training_alignment.py` |
| `training/models/__init__.py` | Repository tool package. | 包初始化；导入不执行动作 | 所属包导入 |
| `training/models/d25_industry.py` | 依已发布模型核行业与封存总体 | 只读历史、模型和样本，使用发布锁及临时库 | `core/catalog.py` 的 d25-industry |
| `training/models/d25_industry_metrics.py` | 分区计算跨行业校准与排序 | 内存聚合 | `d25_industry.py`、`d25_industry_returns.py` |
| `training/models/d25_industry_returns.py` | 按同板等量对照封存验证日的换席 | 读封存输入，输出逐日对照 | `d25_industry.py` |
| `training/models/d25_market_metrics.py` | 分开统计命中、可比价格和基准分母 | 内存聚合 | `d25_market_recency.py`、`tomorrow_rank_metrics.py`、`tomorrow_selection_metrics.py` |
| `training/models/d25_market_recency.py` | 对照全市场模型的近期权重 | 读历史和公司资料，隔离拟合，可写外部进度 | `core/catalog.py` 的 d25-market-recency |
| `training/models/d25_tree_comparison.py` | 在五个滚动窗口比较 V2 树模型 | 读取封存样本，可写独立前缀样本，隔离拟合 | `core/catalog.py` 的 d25-tree-comparison |
| `training/models/tomorrow_downside.py` | V2 次日亏损概率对照 | 隔离估计，不发布模型 | `tomorrow_selection_study.py` |
| `training/models/tomorrow_failure_analysis.py` | 复核对照组的漏选和大跌 | 内存统计 | `tomorrow_selection_metrics.py` |
| `training/models/tomorrow_loss_weight.py` | V2 拟合时对亏损样本加权 | 校验信号输入，生成研究权重 | `tomorrow_selection_study.py`、`tomorrow_selection_metrics.py` |
| `training/models/tomorrow_rank_metrics.py` | 比较换席、首次排除与同分 | 内存聚合 | `tomorrow_rank_study.py`、`tomorrow_selection_study.py`、`tomorrow_selection_metrics.py`、`tomorrow_failure_analysis.py` |
| `training/models/tomorrow_rank_study.py` | V3 排序目标对照或同分诊断 | 只读历史，目标对照另读公司资料并写外部信号文件 | `core/catalog.py` 的 tomorrow-rank-study |
| `training/models/tomorrow_rank_resolution.py` | 比较 V3 树容量、早停和行情特征对同分及命中的影响 | 只读开发期日线，单线程隔离拟合，返回汇总 | `tomorrow_rank_study.py` 的 --resolution-sample |
| `training/models/tomorrow_selection_metrics.py` | 按日配对 V1/V2 的选股决策 | 内存统计 | `tomorrow_selection_study.py` |
| `training/models/tomorrow_selection_study.py` | 按独立拟合窗口比较选股方案 | 只读历史和公司资料，隔离拟合 | `core/catalog.py` 的 tomorrow-selection-study |
| `training/models/study_implementation.py` | 计算研究入口、指标脚本与训练源码的联合摘要。 | 按各研究声明的顺序核对脚本，复核时重新读取 | `d25_market_recency.py`、`tomorrow_rank_study.py`、`tomorrow_rank_resolution.py`、`tomorrow_selection_study.py` |
| `training/models/model_baseline.py` | 逐组核对八组成对工件与当前加载条件。 | 只读外部副本，临时加载，不训练或发布 | `core/catalog.py`、`training/models/model_handoff.py`、`training/models/unit/test_model_baseline.py` |
| `training/models/model_handoff.py` | 在仓库外暂存八组工件，用新进程核对推断和同一模型的正式采用记录。 | 只读或显式写隔离目录，不切换或发布 | `core/catalog.py`、`training/models/unit/test_model_handoff.py` |
| `training/models/model_fingerprints.py` | Reload both strategy heads and compare model values independently of fit-only metadata. | 显式隔离输入和测量，不写活动模型 | `training/execution/unit/test_training_alignment.py`、`training/execution/unit/test_training_performance.py`、`training/jobs/workload_measurement.py`、`training/models/unit/test_training_model_fingerprints.py` |
| `training/models/v5_kernels.py` | Synthetic TRA-LR updates, deterministic inference and tensor reload checks. | 显式有界纯计算，不读取生产模型 | `training/models/v5_training.py` |
| `training/models/v5_lite.py` | Bounded paired V5 lightweight compute and real-sample acceptance diagnostic. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `core/catalog.py`、`training/commands.py`、`training/execution/unit/test_resource_settings.py`、`training/models/unit/test_v5_lite.py`、`training/profiles/unit/v5/test_v5_lifecycle.py` |
| `training/models/v5_training.py` | Real bounded-industry V5 fit with read-only source and external disposable outputs. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `core/catalog.py`、`training/commands.py` |
| `training/options.py` | Immutable inputs owned by the training diagnostic adapter. | 业务参数/类型/命令；所选动作持有副作用 | `helpers/shared/tool_cli.py`、`helpers/training/scripts/training_execution_performance.py`、`training/cli.py`、`training/commands.py`、`training/execution/unit/test_training_execution_options.py`、`training/execution/unit/test_training_execution_selection_cli.py`、`training/execution/unit/test_training_output_isolation.py`、`training/jobs/training_performance.py` |
| `training/output_paths.py` | Keep diagnostic outputs separate from every selected product checkout. | 路径隔离预检；不创建或清理目录 | `training/cli.py`、`training/execution/unit/test_training_output_isolation.py`、`training/jobs/training_alignment.py`、`training/jobs/training_performance.py`、`training/samples/sample_comparison_worker.py`、`training/samples/training_samples.py` |
| `training/reporting.py` | Training diagnostic evidence and benchmark completion projections. | 所选业务状态/字段投影；无独立I/O | `core/catalog.py` |
| `training/resources/__init__.py` | Repository tool package. | 包初始化；导入不执行动作 | 所属包导入 |
| `training/resources/execution_candidates.py` | Explicit, scoped execution experiments for the existing complete training worker. | 显式隔离输入和测量，不写活动模型 | `training/execution/unit/test_training_execution_candidates.py`、`training/execution/unit/test_training_execution_selection.py`、`training/jobs/training_alignment.py` |
| `training/resources/execution_selection.py` | Product-free names and canonical parsing for explicit diagnostic experiments. | 解析、校验或投影，不执行外部 I/O | `training/cli.py`、`training/execution/unit/test_training_execution_performance.py`、`training/execution/unit/test_training_execution_selection.py`、`training/execution/unit/test_training_execution_selection_cli.py`、`training/jobs/benchmark_records.py`、`training/jobs/training_alignment.py`、`training/options.py`、`training/resources/execution_candidates.py` |
| `training/resources/memory.py` | 对照隔离拟合的 D25 V3 模型值与峰值内存。 | 显式拟合，结果只写入外部新文件 | `core/catalog.py`、`tooling/cli/unit/test_check_entrypoint.py`、`training/resources/unit/test_check_d25_training_memory.py` |
| `training/resources/scheduling_candidates.py` | Measured-priority CPU admission experiments for isolated training diagnostics. | 显式资源/计量；memory可真实训练并写外部结果 | `training/execution/unit/test_scheduling_candidates.py`、`training/jobs/training_alignment.py` |
| `training/resources/training_process_measurement.py` | Observe each diagnostic training call without changing product resource limits. | 显式资源/计量；memory可真实训练并写外部结果 | `training/execution/unit/test_training_alignment.py`、`training/jobs/workload_measurement.py`、`training/resources/unit/test_training_process_measurement.py` |
| `training/resources/training_resources.py` | Bounded CPU admission smoke test; no history, models, configuration writes or network. | 显式资源/计量；memory可真实训练并写外部结果 | `core/catalog.py`、`training/commands.py`、`training/resources/unit/test_training_resources.py` |
| `training/samples/__init__.py` | Repository tool package. | 包初始化；导入不执行动作 | 所属包导入 |
| `training/samples/d25_history_coverage.py` | 对照原封存样本的前置日数 | 读取样本键与历史 | `d25_industry.py`、`d25_listing_impact.py` |
| `training/samples/d25_listing_impact.py` | 复算上市天数边界对验证截面的影响 | 只读原样本与历史 | `d25_industry.py` |
| `training/samples/d25_tree_windows.py` | 向前扩展 V2 研究窗口 | 读封存样本，写独立前缀样本 | `d25_tree_comparison.py` |
| `training/samples/shared_scan.py` | 对照共享扫描和窗口复用的耗时与样本等价性 | 扫描对照使用合成库。窗口对照只读 800 日发布，样本写入仓库外临时目录，不拟合 | `sample_comparison_worker.py`、`ComparePublishedWindows(runtime, scratch, stocks=96, rounds=5)` |
| `training/samples/computation_candidates.py` | Explicit process-local sample experiments; production never imports this module. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `training/execution/unit/test_computation_candidates.py`、`training/jobs/training_alignment.py`、`training/samples/sample_comparison_worker.py` |
| `training/samples/sample_comparison_worker.py` | One isolated checkout's sample write/read measurements; never trains or publishes models. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `core/catalog.py`、`infra/database/database_baseline.py`、`infra/database/database_layout_comparison.py`、`training/execution/unit/test_computation_candidates.py`、`training/execution/unit/test_training_output_isolation.py`、`training/samples/training_samples.py` |
| `training/samples/sample_component_timing.py` | Measure components of sample construction in an isolated training worker. | 显式隔离输入和测量，不写活动模型 | `training/jobs/workload_measurement.py` |
| `training/samples/training_coverage.py` | Read-only coverage audit of the current named sample format. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `core/catalog.py`、`training/commands.py`、`training/samples/unit/test_training_coverage.py` |
| `training/samples/training_read_comparison.py` | Published-history fixtures and end-to-end SQLite/Parquet preparation probes. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `core/catalog.py`、`download/history/unit/test_history_parquet.py`、`helpers/training/scripts/benchmark_history.py`、`training/execution/unit/test_published_calendar.py`、`training/execution/unit/test_training_alignment.py`、`training/samples/training_samples.py`、`training/samples/unit/test_training_sample_options.py` |
| `training/samples/training_samples.py` | Five alternating sample-layout and columnar-read experiments on external fixed fixtures. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `core/catalog.py`、`training/commands.py`、`training/execution/unit/test_training_output_isolation.py`、`training/samples/unit/test_training_sample_options.py` |
| `training/samples/v5_quality_samples.py` | Retain explicit V5 quality inputs under samples without fitting or publishing models. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `training/models/v5_lite.py`、`training/profiles/unit/v5/test_v5_quality_samples.py` |
| `training/samples/v5_samples.py` | Isolated exact-value comparison of V5 wide columns and compact sequence blocks. | 显式外部样本/历史/模型；隔离计算，不写活动数据 | `core/catalog.py`、`training/commands.py`、`training/samples/unit/test_v5_samples.py` |

Makefile、根 README、启用的 Python 工程规范、测试和子进程统一使用位置参数。产品 CLI 负责配置、状态和性能用例，产品包不得反向导入脚本。

## 荐股准备、预载与V5行业的离线候选

连续回放新增`--performance-scoring-candidate`，取值`baseline/prepared_reuse/v5_industry_parallel/combined`，只允许`recommendation/pipeline/latency`且明确设置replay ticks；`combined`组合本段两项，不自动启用原始因子候选。原始因子仍由独立的`--performance-factor-candidate raw_factor_reuse`显式选择，两项可以在同一冻结版本组合对照。默认生产、默认诊断均baseline。

- `prepared_reuse`：完整输入和配置身份相同才复用资格及板内参考。仍由原owner排名和计算本地分，风险/执行门变化必失效；`preparation_identity_and_cache`记录哈希、等待、缓存查询和写入的成本。输出`scoring_reuse`的requests/calculations/hits/bypasses；未获预算时不缓存但保留本次结果，共用既有feature_batches字节预算。
- `v5_industry_parallel`：诊断明确创建并关闭独立两worker预测池，不能复用已经占满的档位执行池。只并行不同的行业，保留每行业256行批次和模型独立性；按原输入顺序收集，错误/KeyboardInterrupt先取消排队任务并等自己的在途任务结束。`industry_prediction`报告完成、失败、取消、在途及峰值，在途不为0不能算完整通过。不改原生库线程数，不把fixture预测器当作原生TRA验收。

```bash
.venv/bin/python3 scripts/tools.py recommendation pipeline latency \
  --runtime-config /external/frozen/config/runtime.json --scoring-profile v1,v2,v3,v5 \
  --performance-replay-ticks 5 --performance-scoring-candidate combined \
  --command-timeout-seconds 1800 --report /external/scoring-candidate.json
```

预载候选复用已有`download/history/sqlite`的显式preload路径，新增`--history-preload-context-candidate baseline/metrics_reuse`。metrics_reuse只缓存原统计owner的相同末60根日线，保留61/251日独立日期/计数/锚点，最多两份临时统计，收尾清空；摘要中的`context_reuse`报告请求、计算、命中、清理前条数及清理后条数。它不缓存历史行、不新增持久化派生库，也不自动执行数据库写入基线或额外feature审计。

```bash
.venv/bin/python3 scripts/tools.py download history sqlite \
  --history-root /external/frozen-data/history --runtime-config /external/frozen/config/runtime.json \
  --history-preload-audit --history-preload-profiles v1,v2,v3,v5 \
  --history-preload-context-candidate metrics_reuse \
  --command-timeout-seconds 1800 --report /external/preload-candidate.json
```

C后台分别去掉候选参数取得baseline；固定源快照、配置、全部模型、源码及同一实际PC，先比对完整结果、原因、六席和输入身份，再测总时间、CPU/RSS/I/O、驻留与取消回收。三种计算候选及预载候选都尚未取得生产启用证据。行业输入须已具备当前完整结构，旧库不做schema升级；不修改活动行业/价格库，不以失败的预载或旧进程补签。

公司事实预载统一读取`--runtime-config`关联scheduler的`pipeline.company_preload`，总时限默认30秒、发布版本变化最多尝试3次；Long准入诊断沿用同一设置，删除原先没有消费者的`--timeout-seconds`参数。该时限只约束预载工作，统一入口的`--command-timeout-seconds`仍负责整个诊断进程的回收。
