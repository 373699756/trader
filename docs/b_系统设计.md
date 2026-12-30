# 系统设计

本篇说明三条业务如何隔开、公共设施如何复用、数据库怎样读写、配置和页面怎样组织。评分字段归 c，下载库和来源归 d，训练样本和工件归 e。本篇不重复维护它们的业务字典。

当前待验的整链、平台与性能见[施工进度](g_施工进度.md#1-待完成任务)。本篇第10章定义验收口径。

## 1. 三条业务的输入、输出和边界

| 业务 | 入口 | 输入 | 输出 | 明确的边界 |
| --- | --- | --- | --- | --- |
| download | 人工 `sync history/company` | 数据源、已提交断点、下载配置 | 可用资料版本、覆盖和失败记录 | 不训练、不评分、不触发 Web 更新用例 |
| training | 人工 `train` | 固定资料身份、训练配置和涨幅目标 | 所选档位各自的 Tomorrow 和 D25 模型及报告 | 不自动下载，不发布推荐 |
| recommendation | 本地服务启动 | 已发布资料、模型、实时行情 | 不可变推荐批次和只读状态 | 不补历史、不训练、不日更新 |
| http_api、web | 浏览器请求和事件订阅 | recommendation/application 只读用例 | JSON 白名单和桌面展示 | 不抓取、评分或访问业务数据库。第 8.1 节的 PUT、DELETE 仅登记或释放短期历史查看需求 |

![业务数据流。已发布资料分别供训练和荐股读取，短线八组榜单和 Long 快照在桌面分别展示。](diagrams/system.svg)

下载、训练和荐股各有独立入口。图中箭头表示资料流向，代码依赖见[第 2 章](#2-模块与依赖)。

荐股、History 和 Company 都先读取证券名称和 ST 状态。确认当前或曾 ST 及退市按合同排除。unknown 通过 ST 门并保留未核实标记，后续资格独立生效。荐股从已发布本地资料读状态，放行中的未知与业务排除分别计数。

荐股启动时，四档共享一份证券参考和交易日历。首次加载遇到临时 I/O 错误或 SQLite 锁冲突时，调度与预载共用30秒重试间隔。已确认发布身份后，仅重试该身份。身份改变、资料缺失、结构损坏或容量不足时保留失败原因，修复后重启采用。参考未就绪时不绑定空总体。正式冻结恢复按实际执行时的一次上海日期同时查询 Tomorrow 和 D25，预览不触发正式恢复。

荐股启动时，若配置或探测确认使用机械盘，且本次扫描覆盖已发布股票的至少一半，四档共享的历史加载任务会先顺序读取窗口涉及且已有校验缓存的年度价格库。每库最多预读一次，合计预算 2 GiB、90 秒，每读取至多 1 MiB 检查取消与时限。预读只利用系统文件缓存，达到上限后继续按原快照核验和查询。等待首批股票时，已完成数可能暂时为零。SSD、介质未知和按代码补读不做这次顺序预读。

荐股启动须先读完已发布的永久排除凭据。首次读取失败时标记资格资料暂不可用，后台按既有观察间隔重试受影响的档位，成功后才采用本轮报价总体。成功读到空集时正常继续。

无参数启动 `./run.sh`、`run.ps1` 或 `trader-server` 时读取 `config/runtime.json` 的 `default_server_profiles`，出厂配置运行 V1、V2、V3。显式启动仍允许 V5，保留现有工件校验、缺失降级和只读历史。

`train` 只调用 `bootstrap.ExecuteSelectedTraining`，读取本地已发布资料。缺资料时提示手动执行 `./run.sh sync history`。省略档位时读取同文件 `default_training_profiles`，出厂配置训练 V1、V2、V3 两个策略。`train tomorrow` 和 `train d25` 只训练所选策略的配置档位，也可用 `train v1,v3 d25` 限定档位。V5 仅允许显式执行 `train v5 [tomorrow|d25]`，默认训练配置含 V5 或混选 V5 时在准备训练资源前整批拒绝。Bash 和 PowerShell 转发到同一 CLI。

Bash 启动器对直接指向虚拟环境 `bin/python3` 的入口检查解释器目录、本项目可编辑安装路径以及 Flask、Werkzeug 是否可定位。其它包装脚本仍通过 `--help` 验读。入口缺失、环境移位、依赖声明较新或显式指定 `FORCE_INSTALL_DEPS=1` 时重新安装。快速检查不保证所有依赖都能导入。实际命令启动后如有错误，保留其退出码，不自动重跑下载或训练。

荐股启动时无法读取某档 Tomorrow 训练实现摘要所需的源码，该档模型观察记录读取错误类别。其余档位和 D25 仍可独立加载。恢复源码后重启才能重新确认该档训练合同。

`run.sh sync`先准备公共参考，再依次更新history和company；`sync history|company`用于单项更新。日常公司字段使用`sync company`更新至本次截止，较早年度公告仅由显式的`sync company fill`沿原材料及断点补采；单项公司同步读取本地行业发布，不触发全市场行业刷新。Shell与PowerShell启动器使用相同的精简命令范围，训练支持`train [档位列表] [tomorrow|d25]`；训练JSON／诊断文件参数在环境准备前拒绝，独立`trader-cli`继续提供这两项能力。历史／行情手动补缺、定向范围及专属辅助字段扫描已从启动器、CLI、组合根及业务执行链删除；普通同步的自动缺价处理、断点和有界停牌复核保留。完成条件及限制以d第1章为准。

正常训练固定一个已发布历史。D25 使用同一份有效 `CurrentIndustrySnapshot`，两项策略各按档位使用独立模型。当前、SSE 和冻结均按所选档位读取。配置、模型或资料更新后按运行采用规则重启加载，缺匹配工件的策略头显示未就绪。此前已共享的冻结保留原历史归属。独立点时研究须具备逐日总体和当时可见的输入证据，训练合同见 [e 第1章](e_训练设计.md#1-输入固定双头独立)。

## 2. 模块与依赖

`trader-cli` 的 `validate-config` 经组合根检查运行、策略、下载、训练和研究配置。`training_fit_dates` 列出各档基础拟合日数，`d25_v2_fit_dates` 单列 D25 V2 的实际拟合日数。校验失败时返回退出码 2，标准输出包含 JSON 失败类别。`training-reminder-status` 读取已保存的训练到期与提醒状态。

`research-baseline` 默认读取四档双策略的正式冻结及结算。默认使用配置数据根，`--evidence-dir` 可指定另一份已有数据根的绝对路径。`--dates` 接受升序、不重复的 1 至 366 个信号日，省略时先取本次范围内冻结日期并集的最近 366 天，整组都缺榜的日期需显式列入。`--training-diagnostics` 可指定已有合训回执的绝对路径。传入回执时按其完整三档或四档确定双策略范围，逐节核对档位一致。该命令不下载、不拟合、不启动服务、不打开终端留出。

报告在 `profiles[].six_seat_order` 分列本档、同策略全部参与档位和双策略全部参与组合都有六席可比涨跌幅的日期，按冻结名次汇总各席表现。与 `common_settled_dates` 分开，后者可包含空榜或已结算但无价格的席位。历史原概率缺失数单列，详见[评分设计第 15.1 节](c_评分设计.md#151-建立八个模型头的收益基线)。

已结算席位缺少实际涨跌幅时，按档位和策略核对每组的有价数。组内已结席全部缺价时在 `gaps` 列出 `return_evidence_missing`，只缺部分时列出 `realized_returns_incomplete`，均按证据不足退出。待结席位另记 `settlements_pending`，正式空席不计缺价。

默认只向标准输出写汇总 JSON。`--output` 指定仓库外且与输入隔离的绝对路径，重复写入须内容一致。退出码 0 表示所选窗口的基线证据齐备，1 表示证据不足并列出缺口，2 表示输入无效、输出冲突或执行失败，130 表示取消。基线报告不授予收益验收、发布或生产采用权限。

本地开发研究共用已发布历史及其交易日历。以下入口均不启动服务、补采或调用 DeepSeek。

| 命令 | 默认行为 | 可选参数 |
| --- | --- | --- |
| `research-data-qualification --offline --history-root /绝对路径/data/history` | 核对每天的证券总体、原始和前复权行情、ST、行业、公司披露及到期标签 | 省略 `--offline` 仍为原有供应商探测，不能同时传开发日期 |
| `research-heat` | 列出四档双策略 A–F 的过滤统计及资源缺口 | `--fit` 才按每组重新生成特征并拟合、选席、比较 |
| `research-factors` | 核对生产因子和研究公式，默认筛选 5 日收益、收盘位置、5 日量比和上影线 | `--features` 后按顺序给出因子名，完整清单见输出的 `factors.candidates` |
| `research-models` | 核对当前八组输入、候选、分区及预算，已有合训回执可用 `--training-diagnostics` 单独列出 | `--profiles v1,v3` 按档选取，`--trials` 使用报告中的 `trial_key`，也可用 `--algorithms`、`--features` 和 `--window` 指定独立对照。仅显式 `--fit` 才拟合，V5 本地 Kronos-mini 的证据要求见 [e 第 8.1 节](e_训练设计.md#81-只读日线研究与隔离拟合) |
| `research-terminal-holdout --preflight` | 只读父资格与分区元数据，只输出到标准输出 | 同时指定分离的仓库外 `--parent-artifact-dir` 和 `--evidence-dir`，不能传 `--output-dir`，不读样本、不预约、不消耗开启机会 |

前四项可指定 `--evaluation-days` 或升序唯一的 `--dates`，默认取开发区最后 60 日，上限 366 日。过热、因子和模型命令的 `--evidence-dir` 为数据根绝对路径，省略则用配置数据根。过热和模型拟合可用 `--folds` 指定 1 至 12 折。模型命令的 `--confirm-days` 从开发期末尾另留确认日期，仅在 `--fit` 下使用。

汇总默认写标准输出。前四项也可指定仓库外独立目录的 `--output` 绝对文件名。目录总量限 100 MiB，超限拒写，不清理旧报告。已有文件只接受内容完全相同的重放。退出码 0 表示所选开发运算完成或两策略元数据齐备，1 表示部分完成、未要求拟合或证据不足，2 表示非法输入、证据冲突或写入失败，130 表示取消。研究结果不进入运行库或模型目录。

研究报告的文件名和工件目录不得使用链接、覆盖输入或落入配置、运行数据及其他证据目录。行业审计、在线资料资格、H1 能力核验和实际终端评估的 `--output` 必须是新文件。命令先独占摘要名，完整写入后一次发布，失败重试可复用尚未生成摘要的路径。同目录的隐藏锁文件只负责互斥。选择、基线、公司回放和日线研究仍可重放相同内容。

达标结算逐条核验正式冻结。正式运行时，15:00 前一旦观察到已发布的 History，后台就补算此前已到期的席位。每档每策略按上海日期和 History 发布摘要完成一轮扫描，分页未完或失败时至少间隔 60 秒再试。中途换发布需对新发布完成整轮扫描。目标最后一个交易日未到 15:00 时不能提前结算。15:00 后独立按原节奏检查新资料，等权基准仍按盘后流程处理。预览不补算。

单条记录不满足现行字段、摘要或身份要求时，日志按策略、日期和记录摘要标出原因，后续可核验的冻结继续参与结算。数据库访问失败按结算故障上报。系统、Tomorrow 和 D25 分别按各自的成功回调恢复。观察面板的公司资料计数显示已读取的证券数，以及其中带来源问题的证券数。

```mermaid
flowchart TD
    B[bootstrap 唯一组合根] --> E[业务入口]
    B --> I[业务 infra 适配器]
    E --> A[业务 application 用例和端口]
    I --> A
    A --> D[业务 domain 纯规则]
    I --> P[公共 infra 技术能力]
    H[http_api 与 web] --> R[recommendation application 只读用例]
```

domain 不读配置、时间、网络、文件或数据库。application 依赖明确端口和真实类型，不导入本业务 infra、Flask 或其它业务实现。适配器不暗中创建客户端、连接池或线程池，由组合根注入并负责释放。`CreateApp()` 只组装应用，无线程、联网、建库、写文件副作用。

无I/O的跨业务技术primitive按具名合同复用：SQLiteActivity、SQLiteObservation、IndependentSQLiteWork只提供上下文内计数和独立工作隔离，不创建连接或执行SQL。应用层与全仓架构测试共用同一导入判定，观测模块也只开放这三个符号；sqlite_connection/session、业务adapter和隐藏I/O仍禁止，不通过扩大模块白名单授予数据库能力。

跨业务交接是有明确类型的不可变对象或已发布工件。JSON 只在配置、供应商解析、存储编码和公开投影边界出现，不用 `dict`、`Any`、反射或空对象掩盖内部合同。活动源码按职责拆分，单文件最多 1,500 行。为保留导入与装配参数的清晰分行，唯一组合根 `src/trader/bootstrap.py` 允许到 1,550 行。

| 公共能力 | 唯一职责 | 不应放入的内容 |
| --- | --- | --- |
| 时钟 | 上海业务时间、单调 deadline | 自动判断某业务该下载什么 |
| HTTP 传输 | 超时、取消、重试计数、连接回收 | 财务语义、公司风险判定 |
| SQLite primitive | 连接、事务、锁、介质参数、观察计数 | 各业务 schema、SQL、发布资格 |
| 执行器 | 有界任务、背压、停止、等待和在途统计 | 隐式跨业务编排 |
| 配置解析 | 一次解析为类型对象并注入 | 每层自行读配置、复制默认值 |

顶层`infra/settings`只持有运行配置与技术解析。荐股策略、Long清单、因子和风险配置由`recommendation/infra/settings`持有，训练资源由`training/infra/resource_settings`解析；旧业务配置路径删除，消费者直接使用各owner。特征schema归`recommendation/domain/market/feature_schema`，配置校验不依赖特征构建实现；下载当前行业准入使用自身domain合同，不构造荐股模型对象。

评分档位仍为V1／V2／V3／V5；配置、HTTP／SSE、诊断、缓存和工件不另设人工格式或提示词版本。当前消费者直接核验实际结构、类型、单位与业务身份；特征布局、规则、配置、模型和提示词的实际内容摘要分别承担完整性及失效职责。供应商协议、依赖版本、真实发布序号／修订、日期及预算保留原业务含义。当前链不试读或升级旧格式；历史冻结和研究仅按原字节与原摘要只读投影，不重新评分或补签。

历史日线值、价格基准和会话类型，以及均线、ATR、波动、回撤、Amihud与历史上下文计算，统一由`recommendation/domain/market/history_metrics.py`持有；供应商、发布历史和缓存adapter只负责事实解析与投影。原公共infra历史算法路径及导出删除，全部消费者直接使用新owner；公式、单位、窗口、完成日和停牌语义不因迁移变化。源码进入domain后纳入原训练实现摘要，复用合同变化须如实保留，不重贴旧模型或冻结身份。

`HttpRequestScope`仅接收显式HTTP工厂，管理单次请求的打开和关闭；`WorkerScope`仅管理root注入的执行器，部分启动失败和正常退出均以同一截止回收已启动资源。资源构造仍由`bootstrap.py`持有。HTTP关闭先取消并拒绝新请求，锁忙显式报告pending，在途调用的finally负责最终关闭；请求关闭与完成关闭分开观察，避免执行器已超时后又无期限等待HTTP锁。

## 3. 启动、运行和退出

以下默认取数时间统一为`Asia/Shanghai`，交易日由已发布交易日历判定，不能只按星期判断。Tomorrow／D25与Long共用`config/scheduler.json`的`pipeline.market_sessions`；当前采用与真实验收状态见g的281记录。

```json
"market_sessions": {
  "morning_open": "09:30",
  "morning_close": "11:30",
  "afternoon_open": "13:00",
  "afternoon_close": "15:00"
}
```

四项必须完整提供，使用严格`HH:MM`，按上午开始＜上午结束＜下午开始＜下午结束排列，下午结束不得晚于15:00。缺项、未知键、非法时间、重叠或越过正式冻结点在启动时拒绝，不默默使用旧值。配置重启生效并进入运行身份；调度、报价合并、快照复用、候选与来源健康、质量检查和Long沿同一不可变时段对象执行。调度状态的`market_sessions`公开各边界的当日分钟数，五轮诊断读取服务实际采用值，交付新鲜度仍单列真实墙钟年龄。

上午结束至下午开始使用上午结束时点的有效快照；下午配置结束至正式15:00可复用配置结束时点的有效快照。配置调整采集窗口，不改变法定收盘及15:00 first-wins：即使提前停止实时采集，15:00后仍须取得当日真实收盘报价，不能把提前停止时的报价冒充收盘；非交易日仍使用前一交易日真实收盘。下表展示随仓默认值。

| 日期与时段 | 行情获取及采用 | 荐股与Web |
| --- | --- | --- |
| 交易日00:00–09:30 | 不获取行情，不提前启动实时采集 | 只读展示已有合法结果及其真实日期，等待09:30 |
| 交易日09:30–11:30 | 获取当日实时数据 | 四档双策略按完整轮次持续计算和原子发布 |
| 交易日11:30–13:00 | 使用当日11:30的有效快照；冷启动缺快照时取得并核验该时点数据 | 继续荐股，不因午休将11:30报价判为墙钟过期，不伪造来源时刻 |
| 交易日13:00–15:00 | 恢复获取当日实时数据 | 继续完整轮次，不能用午休快照无限代替下午实时数据 |
| 交易日15:00–24:00 | 使用当日15:00的有效收盘快照；缺失时明确未就绪 | Tomorrow／D25遵守15:00 first-wins冻结及合法close_fallback；Long独立展示收盘快照 |
| 非交易日 | 获取并使用前一交易日有效收盘数据 | 保留原非交易日预览身份，不冒充当日盘中或正式冻结 |

09:30、11:30、13:00、15:00是切换点；临界时刻采集须按来源时点核验。来源失败、日期错误、缺失或不合格时保留最近有效完整批次并公开具体原因，不把接收时间或页面刷新时间改写成报价时间。HTTP、SSE和Web只读消费同一发布批次，不在请求中触发行情采集、评分或训练。

Tomorrow和D25各档的评分能力独立。共享市场切片失败时保留上一完整批。单组评分失败时，当轮原子发布其它就绪组合与该组的失败状态。HTTP在受影响的当前组合附加`head_availability`，包含失败交易日、时间和原因。有上一份可展示结果时为`retained`，保留原工件、输入及观察时间，缺结果时为`unavailable`。SSE在批次中附加`round_head_gaps`，浏览器据此重读完整当前批。带失败状态的旧结果不得用于本轮冻结，也不改写已正式冻结的记录。

连续交易时段，独立分时任务更新了评分输入时，参与档位先汇总是否需要评分，再按本轮候选代码并集刷新一次报价，随后各自评分。已有候选刷新任务直接复用。全市场主源的物理请求和重试共用主源截止时刻，取主源配置时限和整轮剩余时间的较小者；备用源沿用整轮剩余时间。

当前榜行情隔离进程和冻结历史独立后台各自创建 HTTPS 会话，均优先尝试 IPv4。同一地址族内保留系统解析顺序。IPv4 不可用时可在原时限内尝试 IPv6，每次 TCP 建连按剩余地址数均分剩余时间。证书校验和请求仍使用原域名。此设置只作用于行情会话，不修改系统网络或下载任务的地址顺序。

状态接口的 `market_data.latency_waterfall.stages` 共用本轮发布计时。`round_profile_ready:<档位>` 统计轮次开始至该档就绪，`round_peer_wait:<档位>` 统计就绪至批次提交开始或取消。`round_batch_commit` 和 `round_batch_event` 分别统计一次原子提交和一次事件通知调用。各项按毫秒聚合，不与包含等待的 `freeze_publish` 相加。任务排队和执行仍分档计时。

实时监控逐轮核对当前任务、首个阻断原因及采集、准备、模型／评分、发布、整轮和取消回收耗时；整轮共用180秒单调deadline。至少5个不同、连续、完整的真实盘中轮次才可核实时五轮目标，并绑定四档双策略、输入／模型／轮序、API／SSE／浏览器一致和正常轮零连接／零SQL。午休固定快照、非交易日预览、重复查询同一轮及HTTP200均不能代签真实盘中新鲜交付通过；不满足时定位具体owner并记录失败证据，未验项继续保留。

```mermaid
flowchart TD
    B[程序启动] --> S{共享证券参考是否就绪}
    S -->|临时读取失败| T[按第 1 章间隔重试]
    T --> S
    S -->|需修复| X[报告未就绪，修复后重启]
    S -->|是| F[先核 ST 和其他资格，再预载资料及模型]
    F --> R[启动短线轮次，共用 180 秒上限]
    R --> I[按报价复核 ST，采集分钟并锁定行情后按组合评分]
    I --> V{整批能否提交}
    V -->|共享输入失败、超时或拒绝提交| K[保留上一完整批，回收本轮任务]
    V -->|能| W[一次发布就绪组合及失败组合的状态]
    K --> N{是否请求停止}
    W --> N
    N -->|否| R
    N -->|是| C[禁止新任务 取消并回收在途任务]
    C --> E[报告退出结果或具体失败]
```

资源表必须列创建者、使用者、停止动作、等待上限和状态。连接、进程、线程、文件映射、队列及 OCR 子进程均不能只“发出取消”却不回收。超时轮次彻底退出前不得开始下一轮；清理耗时独立记录，不能悄悄算作正常180秒内成功。

荐股执行资源已由`config/scheduler.json.pipeline.executors`启动解析并交`bootstrap._build_worker_context`创建。默认并发保持原值，运行配置身份记录有效参数；模型特征/训练manifest不因改变线程数而更换。`CreateApp`和系统组合不启动这些资源。以下是A本阶段核对的实际生命周期；下载/训练/OCR资源仍由各自owner验收，实测CPU/RSS/I/O由g第4.5节的CodexC内部唯一后台承接。

| 资源 | 创建/启动与唯一owner | 停止、等待与状态 |
| --- | --- | --- |
| 每档control池 | 组合根创建；SchedulerRuntime启动，normal/urgent独立；每档各一份 | RuntimeSupervisor → SchedulerRuntime按统一ShutdownDeadline停池；BoundedExecutorStatus报告在途/拒绝/完成/运行状态 |
| source_data及两个报价池、分钟池 | 组合根创建，第一档拥有，后续档共享；ApplicationResources.start启动 | 源lane先禁新请求再等待；共享池仅第一档stop，各自回收排队Future并按同一deadline等待在途；后续档不重复关闭 |
| HTTP隔离进程池 | 组合根创建，第一档启动。按需启动子进程，每个进程独占 transport | 停止接收后取消请求，按共享剩余期限回收进程。请求结束与进程回收分别记账，回收失败仍占名额。需要该名额时先重试一次，停机时逐个复核。未回收不得重启，关闭报告保留失败次数和末次异常类型 |
| company_exclusions单writer池 | 组合根固定1 worker/1排队，CompanyEligibility启动；它是串行事实写入的职责上限 | CompanyEligibility先停派发、排空已承诺写入，stop保留失败/未提交原因；不把单writer变成可并行写库参数 |
| scheduler与deferred初始化线程 | RuntimeSupervisor启动，后者只在有后台初始化器时创建 | 启动异常沿同一个stop路径发停止信号并保留线程引用，等待所有实际已启动线程；未启动线程不join。停止报告分别包含scheduler/runtime/deferred_initializers，后台初始化未退出不能标completed |
| Long、输入预载、缓存与预算 | 组合根注入；Long每档独立，共享预载/缓存/预算归第一档 | ProfiledApplicationSystem先向全部档位派发预载及收益读取取消，再逆序停止并等待，第一档最后关闭共享资源；超时线程不能强杀，明确返回未完成，调用者继续遵守整轮回收门 |

所有监督器默认停止期限使用已注入单调时钟，显式传入deadline时各资源共用该对象。后台初始化收到停止后不再执行后续初始化器；某个正在执行的不可取消调用超时，只能报告未完成，不能以daemon线程替代回收证明。

四档共用的历史投影一次只允许一个档位核验结算清单。每档仍从自身的发布读取端核对最新清单，等候时每 50 毫秒检查一次取消。已经进入的清单核验允许完成，收到取消后不再读取后续席位价格。

资源或档位的普通关闭异常须记入原`ShutdownReport`后继续尝试其余owner，跨档仍逆序关闭，第一档最后回收共享资源；失败诊断只保留有界异常类型因果链，不输出原异常载荷。部分启动失败也回收已尝试启动的owner，关闭不完整时保留报告与原启动异常因果，外层沿用已有回滚期限；预算句柄由application资源编排统一最后关闭并计入报告。缓存停止可先释放等待者，但真实loader登记和计数仅在loader退出后移除，重复停止不得因等待者已释放而报告全部回收。

`trader-server`启动收到`ShutdownIncompleteError`时，回滚owner已经尝试关闭；入口按不完整回收策略立即失败退出2，不重复stop或创建新期限，也不等待日志、时间线投影或诊断线程。原报告及启动因果保留在异常中，强退时不保证来得及输出。回滚完整后的普通异常和进程控制异常仍按原身份传播。

系统已启动后的绑定、地址输出及Web线程启动／运行失败，先由原controller建立或复用关闭期限及看门狗；Web异常先通知主线程，再做诊断。Web与应用两个owner的停止先派发再按同一期限等待，不因诊断或清理异常重复停止；已绑定但尚未运行的Web仅关闭socket，不调用需要服务循环响应的shutdown。看门狗启动失败或回收不完整立即失败退出2，完整回收后保留原主线程异常／控制异常语义。日志及时间线投影仅尽力异步输出，不作为硬退出前置条件。

隔离HTTP与SDK使用有上限的字节帧，父进程在完整帧头、正文收发的每一段复核原期限和取消，不以poll可读代表整帧已经到达。HTTP只传公开请求／响应字段及原始正文，metadata上限64KiB、请求正文16MiB，响应沿用请求的max_response_bytes；SDK只返回至多1MiB的字节结果，由供应商adapter解码，父进程不反序列化子进程给出的Python对象。超时、取消及中途退出均丢弃并有界回收该worker，健康HTTP进程继续复用；物理请求预算规则不变。

服务关闭使用同一总期限；业务stop返回后线程看门狗继续保持，不能提前取消后无限等待非daemon线程。内部期限从Python信号处理器实际执行时开始，真实验收须把外部发信号、处理器、业务返回及pidfd退出观察对齐，绑定同一进程出生身份，并核退出码与资源报告；线程机制或进程消失不能单独证明通过。阶段281保留旧33.09秒反例及本机修复前的超时证据，实际复验状态只在g维护。BoundedExecutor通过启动时登记的真实工作线程按剩余期限join，任务计数归零或Future完成不代表后续完成回调已结束；再次stop继续检查原线程。关闭诊断保留有界的开始/结束时间线及线程栈投影，在独立daemon线程输出，不作为清理完成或实际退出的证明。

跨档关闭先广播共享预载及收益读取的取消，再按原逆序等待资源，避免后续档位等待时共享worker仍开始维护工作。收益读取的取消检查须贯穿发布窗口读取与年度SQLite完整摘要的分块校验；取消传播为明确中断，不发布空收益或部分结果，不减免文件完整性验证。预载维护在工作段之间核取消并保留最近完整状态，当前不可取消读仍须在原总期限内返回，否则如实报告未完成。

手工所选档位训练使用同一`ManualCancellationScope`持有取消事件和关闭期限：已有首次信号时沿用原期限，正常结束时才建立关闭期限；正常清理期间首次信号仍只请求取消，再次信号才强退。最终`selected_training_result`在消费executor的真实`ShutdownStep`后形成，`training_status`保留关闭前作业结果，`status`反映整作业终态；逐档已提交模型和原失败／取消及通知问题分别保留。关闭不完整或watchdog启动失败使原成功作业返回非0；取消仍为130，无法保持异步保护且资源未关时明确强退，正常失败为2、取消为130，不返回后无限等待。

训练汇总的`shutdown`只投影`name/completed/timed_out/cancelled_count/failure/watchdog_started/watchdog_failure`，失败只给安全类型，不公开原异常文本。尚未取得关闭报告及明确未完成时保留原watchdog；watchdog启动失败仍用已建立的同一期限执行资源关闭并报告能力失败。以上是CLI工程合同，不替代281真实服务30秒或平台验收。

手工下载／训练的`ManualCancellation`强退回调只执行既有退出码映射和强退，不先写stderr或取得关闭互斥锁；首次信号通知仍由正常取消路径报告。首次信号身份只赋值一次，强退读取已发布的只读快照；通用controller超时码及手工取消130／正常失败2的规则保持。满终端管道或关闭状态锁不能阻塞最终期限，强退时不依赖最后一条终端提示完成。

下载进度的计数与结果事实由application唯一持有，经不可变typed事件交给infra投影；列宽、字符清洗、来源中文及耗时显示不进入应用编排。启动、下载及训练的公共日志前缀按实际长度输出，以单个空格包围分隔符，不为阶段或状态补齐固定列宽。命令观察线程仅由entrypoints在当前`ManualCancellationScope`内启动，并沿同一关闭期限停止／等待及记录`ShutdownStep`；线程或状态锁未回收保持未完成，不能以daemon或任务计数归零签收。直接调用下载组合用例只同步投影，不隐藏创建第二观察线程。

同一线程池内的任务不能同步等待自己再次提交的任务，避免池满后互等。资源上限说明实际是软件预约/观察门，还是宿主进程/系统硬隔离，不把RSS采样写成保证不会被系统杀进程。

### 研究榜运行步骤

四档新荐股和收盘冻结逐席携带下跌、非负未达标、达标三概率。V6 显示融合分、本地分、V123 看跌票数及概率，缺少三类信息的历史不补写。V9 显示量价分、预测相对收益、严重亏损概率和三项分位。V8 显示模型分和目标权重。主列表共用排名、状态、股票、板块行业、价格、涨跌、换手、成交额、市值、评分和原因列。页头和说明随所选榜单显示日期、席数、生成时刻和行情时间。入榜报价独立保留，可展示同日更新的合格行情。收盘后 V6 和运行中的 V8 按各自绑定的 V1 存档核实并恢复行情，存档异常保留原榜并提示。V9 冻结另存股票名称、板块、行业、价格、金额和报价时间。缺行情时其余缺项留空。研究榜没有独立风险复核结论。

Tomorrow 与 D25 的当前和历史页面提供 V1、V2、V3、V5、V6、V8、V9 按钮，Long 隐藏研究榜。执行 `./run.sh` 时传入 `--no-v8`，不创建 V8 推理线程，不生成 V8 收盘组合，当前榜状态为 `v8_disabled`。既有 V8 历史仍可查看。直接启动 `trader-server` 不加此参数时保留 V8 原行为。V6 分策略融合，V9 按策略等候 V1 本地资格审计和本地训练工件。输入不齐或超过轮次时限时，同日旧结果标为过期。开盘前不展示前日榜，休市日只取最近交易日并标出原日期，日历不可用时停止展示。

15:00 起，V6 核验各参与档位的正式冻结，V9 核验本策略 V1 收盘存档及模型和历史可见时间，按当日收盘实值重新排名。V8 启用时仍按 V1 Tomorrow 收盘资料核验，优先保留同日有效盘中选席，缺有效盘中组合时从收盘资料重算，两策略共用一份组合。各榜首次写入后只读回，不覆盖已有结果。新 V6 分开记录来源可见时间、实际生成时间和分位样本数，旧记录缺失的生成时间标未知。补冻按实际时间显示。历史沿用当时的目标，即使后续配置改变也不重算旧榜。

后台把已核验席位加入历史索引和月份行情任务。同一发布读取前一交易日、信号日、走势及到期证据，按冻结目标核对交易日、原收锚点和复权可比价。次日原始价与可比价的达标结论冲突保持待核，确认停牌按目标规则处理。页面展示未扣成本的研究观察结果，不写正式结算库。

V6、V9 和启用时的 V8 由主档各自启动并限时回收工作线程，空闲时每 30 秒检查一次。当批盘中结果提交且审计对象生成后，先发送研究榜的内存通知，再由同一观察线程执行审计库校验和写入。盘中通知不代表审计已落盘。Web 只读内存，盘中、等待和重试每 5 秒刷新，收盘榜成功后每 30 秒刷新。网络失败时保留同一策略、榜单、上海日期和收盘前后时段的上次有效结果，标明刷新失败和自动重试。切换选择、跨日或跨过收盘时点时清除原结果。

**调整 V6 比例。** 编辑与 `runtime.json` 同目录的 [v6.json](../config/v6.json)。`tomorrow`、`d25` 各填 `local`、`logistic`、`lightgbm`、`lambdarank`、`tcn` 五个非负小数，每组总和必须为 1。例如 Tomorrow 将 `lambdarank` 从 0.5 调到 0.4，同时将 `tcn` 从 0 调到 0.1，即把 10% 分配给 TCN。按[融合口径](c_评分设计.md#v6-融合榜与-v8-日频组合)核对参与档位。

从仓库根目录执行 `.venv/bin/trader-cli --config "$PWD/config/runtime.json" validate-config` 检查配置。重启服务后新计算采用新比例，无需重训。配置缺失或不合法时，新 V6 计算报告 `v6_weights_invalid`，其余档位和已有留样仍可用。收盘留样记录当次比例，改配置不重算已留样日期。旧留样未记录的比例不补填。页面仍展示原有四列分位，若启用 TCN，可通过下方回放命令查看实际权重和 TCN 分位。

**本地量价训练。** 在已发布历史满足[窗口要求](e_训练设计.md#v9-本地量价研究模型)后，分别执行 `./run.sh train v9 tomorrow` 和 `./run.sh train v9 d25`。可追加 `--root <研究根目录>`。服务不自动拟合，缺工件显示 `v9_model_missing`。未启用 V1 时无法生成当轮 V9。

**可选的 V8 操作。**

1. 保持原四档配置，V6 不增加训练命令。V8 需要 `pyproject.toml` 的 `v8` 可选依赖，已有同版本 V5 环境可以共用。将[上游 M-2-M 权重](https://github.com/Johnny-xuan/M2-Alpha/blob/main/ml/m2alpha-m2m.pt)下载到本地。模型和因子实现基于 Johnny-xuan/M2-Alpha 改编，已调整为本机 CPU 推理、严格输入和本地资格门，附 [Apache 2.0 许可证](M2-Alpha-LICENSE.txt)。
2. 从仓库根目录执行下列命令。首次安装核验 4,061,827 字节及 SHA-256 `1588b22a7dbde0fda06f7db17c50d80c5d5250423bfd0cc326bab38e50432cd5`。按实际文件位置和交易日改变量。盘中和收盘都使用现有日线、公司资料和当日行情。权重固定，不做夜间训练、在线学习或自动升级。换权重前需重新核验输入、网络和独立样本。

```bash
CONFIG="$PWD/config/runtime.json"
DAY=2026-12-28
.venv/bin/trader-cli --config "$CONFIG" v8-weights --source /path/to/m2alpha-m2m.pt
```

3. 有本地权重、`sync history` 连续 67 日原始量价和 `sync company` 有效财报后，直接执行 `.venv/bin/trader-server --config "$CONFIG"` 等待 V1 Tomorrow。本地冻结无需运行 `v8-panel`。如需单独对照[完整日频面板](d_下载设计.md#v8-日频面板)，先运行 `.venv/bin/trader-cli --config "$CONFIG" v8-panel --date "$DAY"`，再为下方 V8 回放添加 `--full-panel`。该对照需三表逐股完整，仅支持只读，不能与 `--save` 同用。

**手动回放。** 默认只读。加 `--save` 可按日期依次补齐缺失的研究榜收盘结果。已存在的结果优先读回，损坏时报告错误。V6 的 `--compare-v6` 从同一份收盘审计另算四种选席，不与 `--save` 同用。V8 回放可用 `--weights /path/to/m2alpha-m2m.pt` 指定同摘要工件。

```bash
.venv/bin/trader-cli --config "$CONFIG" research-boards --date "$DAY" --lane v6 --strategy tomorrow
.venv/bin/trader-cli --config "$CONFIG" research-boards --date "$DAY" --lane v6 --strategy d25
.venv/bin/trader-cli --config "$CONFIG" research-boards --date "$DAY" --lane v6 --strategy tomorrow --compare-v6
.venv/bin/trader-cli --config "$CONFIG" research-boards --date "$DAY" --lane v9 --strategy tomorrow
.venv/bin/trader-cli --config "$CONFIG" research-boards --date "$DAY" --lane v9 --strategy d25
.venv/bin/trader-cli --config "$CONFIG" research-boards --date "$DAY" --lane v8
```

研究根目录默认为 data_dir 下的 `research/candidates/`。V6、V9 各用 `v6/<strategy>/`、`v9/<strategy>/` 存收盘结果，V9 模型另存 `v9/models/<strategy>/`。V8 的固定权重及日组合位于 `v8/`。显式指定同一 `--root` 时，日频扩展库、权重与研究结果均使用隔离目录，正式年库仍只读。核验口径见[评分设计](c_评分设计.md#v6-融合榜与-v8-日频组合)。

## 4. 数据发布与读写隔离

15:00 冻结调度只在已取得正式记录时记正式成功。已有同日记录可幂等恢复，Shadow 或预览按其身份跳过。无合格快照时记录 `no_eligible_freeze`，待当日合法收盘输入齐备后可补冻一次。索引提交、索引恢复或持久化失败分别保留原因。

盘后补冻只等待模型就绪且具备正式发布权限的策略。当天的预览和 Shadow 快照均可跳过。已获生产授权的策略暂缺快照，或因最新输入不足而保留旧 Shadow 时，继续等待合法收盘输入并重建。已有当日正式记录沿用原身份。

盘后补冻从启动时加载的公司资料中按当日 15:00 取数，全市场行情重取、缓存复用和候选特征组装使用同一截止时刻。晚到资料按股降级，调度无需等待公司同步。预览、资料状态和公告查看保留各自的观察时点。

补冻时，市场快照缺失或候选未取得当日收盘证据，调度按既有退避间隔重取市场和候选行情。已冻结的策略不重算。缺失的候选不能作为有效空榜提交。Long 在 15:00 后仅把当日已到收盘时点且不晚于观察时间的报价记为实时。收盘前报价可保留价格和原时点，同时标出缺少新报价。

首份正式榜还要核对预选时因旧价或未来报价待刷新、尚无业务淘汰结论的证券。其它股票可评分时仍须等这些证券补齐收盘证据。对已通过静态资格、非停牌的股票，全市场来源时刻在 15:00:00（含）至 15:00:02（不含）、且接收早于 15:00:30 的价格暂缓采用。强制重取跳过该缓存，使用后续实际收到的合格报价。保留原接收时刻，等待本身不能让旧行转正。这一条件针对已观察到的收盘过渡期，结算仍独立核对正式未复权原价。

补冻从强制收盘市场批重建候选特征时，以该批实际采集完成时刻为接收上限核验复权价格锚。请求发出后才生成、在采集结束前或正好结束时收到的报价可以参加核验。来源晚于接收、收到晚于原批完成或昨收锚不符时仍拒绝。稍后从缓存读取不延长窗口，原请求、公司资料截止及正式提交时刻各自保留。实际补冻的预测复核见[评分设计 §15.4](c_评分设计.md#fallback-predictions)。

定时封签要求模型生成不晚于 15:00。补冻保持首次封签的名单和输入边界，提交时记录本次写入尝试的时刻，模型生成不得晚于该时刻。写入前失败可重试，已经落库后报错应读回首次记录。补冻封签不得改作定时冻结。

启动读取当日正式记录遇到持久化错误时，只登记读错的策略和上海日期。盘后调度在检查补冻权限和收盘行情前，按既有收盘重试间隔最多再读五次。重读已有记录不要求模型就绪、补冻授权或收盘行情，恢复时只更新内存索引。重试期间其它策略可独立补冻。遇到跨日、已有正式结果或确认记录缺失时停止重读。用尽重试次数后仍按原补冻条件和首次有效冻结规则处理。若记录持续不可读且不具备补冻条件，当日榜单仍未就绪，存储恢复后重启服务再读。

盘后重建的本地候选保留内部观察和审计，不作为 SSE 当前榜发送。正式提交前，HTTP 当前榜不会把这份候选当作正式结果。正式记录恢复或提交后，看板按状态中的发布身份重新读取当前批次。

15:10 收盘结算分别检查待结算目标和当日等权基准。即使当日没有到期目标，只有盘中行情时也保留基准待补状态。迟到的有效收盘行情可补齐基准，后续重试沿用已落库的同日基准。

下载先读取全部股票的名单和ST状态，排除ST后，再安排合格股票的下载任务和断点，最后检查整批完整性，通过后切换可用发布。训练和荐股只读取固定发布身份；一个操作中途不跟随新资料切换。ST过滤不能拖到日线、财务、公告正文或OCR之后；续传和补缺同样受这道门约束。

正常盘中从实时采集到服务端推荐发布，目标是零数据库连接、零 SQL。启动预读在轮前；非关键诊断或研究写入用有界后台队列，在正常轮次外计量；历史查询、序号预留和15:00正式冻结分别计量。队列满、写入失败或未排空必须可见，不能把正式持久化承诺降成易失内存。

本地评分结束后，复核草稿保存固定席位、阶段快照及更新所需的统计。排队的研究审计保存原时点证据字段和冻结身份，资料摘要与写入由观察线程产生。准备耗时计入本地发布轮。盘中草稿不保留全市场评分中间对象。

上海时间 15:00 起，可发布的非预览本地研究记录另保留原始市场报价、定向评分准备前报价、两批特征、实际请求、初筛时刻和数据身份、公司发布与采用时刻以及证券参考身份。观察线程编码并在档位研究目录的 `replay/` 下按交易日和原文摘要排他写入，研究事件绑定该摘要。混合结果引用本地父记录。封存失败在事件中标明编码或写入失败。没有同期记录不能事后补签，正式冻结仍按原首次写入规则处理。

每份附件的原生输入最多 256 MiB、来源报价最多 48 MiB、头部最多 4096 字节，落盘最多 64 MiB。每档每天最多 256 MiB，目录共 8 GiB、2048 个文件，计入孤立文件。达到限制保留原件，不清理历史，不增加 SQLite 事件本身的容量。收盘时队列持有原始输入直到观察处理结束。研究附件不包含模型文件、配置副本及下载数据库，离线核验时须另有同期来源。

启动预读的同一受管worker完成初始化后，每30秒在轮外观察参考、历史、公司正式事实及模型的已提交身份。只更新磁盘身份、观察失败及`restart_required`，不替换已加载资料／模型、不重新扫描价格／事实或加载模型载荷；API、SSE和评分状态读取仍只用内存。模型观察持有最多1秒的既有发布锁，仅核对有界metadata及双头身份，不代表完整模型载荷审计。观察失败保留上次有效身份，取消后的晚结果丢弃；该worker沿服务既有共享deadline停止与等待。新资料和模型仍由重启采用。

首次预读、完整刷新及后续轮询对模型锁占用均报告 `publication_busy`，读取异常只报 `model_observation:<异常类别>`。这两种情况保留最近核实的磁盘身份，未核实过则留空。锁占用期间暂缓重启提示。锁释放后按最新观察判断，已确认撤回或 D25 目标不匹配时清除对应磁盘身份，已有加载模型时提示重启。上次训练检查的锁占用不遮蔽最新观察。

已加载证券参考超过原时效门或读取状态降级时，全市场刷新在采集／特征构造前以`static_reference_degraded`拒绝，不将空总体写入最近有效特征缓存。旧快照保留原来源时间，过期资格仍不得派发定向报价；同一参考失败在恢复前只打印一次，健康状态继续保留失败及次数，页面提示更新参考资料后重启采用。

“内存中一次替换全部短线视图”与“多数据库一次事务”是两件事。现有跨档数据库不能假称全局事务。正式冻结先取得真实持久成功凭证；部分提交恢复保留已提交事实，不覆盖、不拼成假完整批次。若实测及正确性证据支持合库，才考虑同库原子冻结方案。

<a id="db-map"></a>

## 5. 数据库布局和公共字典规范

**从手头的问题开始。** 知道文件名，点下方库名看表和字段。知道模型或股票结果，从[训练输入](e_训练设计.md#training-fields)或[荐股决策](c_评分设计.md#decision-fields)反查来源。只想知道一个字段值不值得维护，先看[成交额、行业和质押三个例子](#db-routes)。

![从参考、历史和公司正式库到训练、荐股，再到冻结、审计和结算的数据库地图](diagrams/database-map.svg)

箭头表示谁用谁的数据。排查中断时，分开核对[公司采集和发布](d_下载设计.md#db-company-sync)、[各年度分区和历史目录](d_下载设计.md#db-catalog)、[各档正式冻结](c_评分设计.md#db-freeze)的事务边界，不能用一处成功推断其余步骤已提交。

### 按文件查表和模块

路径相对 [`data_dir`](../config/runtime.json)，默认根目录为 `data/`。下表的“每档”取 `v1`、`v2`、`v3` 或 `v5`。目录由 [DataPaths](../src/trader/infra/settings/data_paths.py) 解析，荐股库由[发布资源装配](../src/trader/recommendation/infra/runtime/publication_persistence.py)指定。查看结构无需打开活动库。

**准备资料。** 可以沿第一列查物理字段，也可以从最后一列看哪个结果可能改变。

| 数据库 | 谁写、保存什么 | 谁用、怎样影响结果 |
| --- | --- | --- |
| [metadata/company_st.sqlite3](d_下载设计.md#db-reference) | 下载保存证券、ST 证据、日历和发布指针 | [初筛](c_评分设计.md#2-第1层读取全部股票的名单和st状态)核有证排除，未知保留标记。[训练](e_训练设计.md#training-fields)沿固定发布对齐证券与交易日 |
| [metadata/industry.sqlite3](d_下载设计.md#db-industry) | 下载保存行业映射、原件与接收时刻 | [D25 训练](e_训练设计.md#training-industry)固定当前分组，[荐股](c_评分设计.md#decision-industry)核模型适用范围。严格历史研究另验当日可见性 |
| [history/catalog.sqlite3](d_下载设计.md#db-catalog) | 下载记录断点，核验后切换正式快照 | 指定[训练](e_训练设计.md#training-fields)及[荐股预载](c_评分设计.md#decision-prices)读取的证券总体、日期和分区。断点完成不等于发布 |
| [`history/prices_<year>.sqlite3`](d_下载设计.md#db-prices) | 下载按证券日追加价格修订及观察关系 | [模型样本](e_训练设计.md#db-samples)、[滚动特征](c_评分设计.md#decision-amount)与[成熟结算](c_评分设计.md#db-outcomes)各按自己的窗口取数。多档共读同一套年库 |
| [company/company_sync.sqlite3](d_下载设计.md#db-company-sync) | 同步任务登记轮次、请求预算及确认步骤 | 续传核对是否已发出、是否已确认。请求成功不能证明字段可用 |
| [company/company_sources.sqlite3](d_下载设计.md#db-company-sources) | 下载保存目录、原件线索、来源观测与核验工作表 | 发布前查来源与覆盖。即使表名和正式库相同，也不从这里取评分值 |
| [company/company_published.sqlite3](d_下载设计.md#db-company-published) | 下载提交正式事实、字段结论、证据和发布身份 | [荐股](c_评分设计.md#decision-finance)按已采用资料核资格、风险和财务分。[独立回放](c_评分设计.md#154-研究特征和各道门的增量)使用同期副本，常规拟合不直接读此库 |

**从模型追到原榜。** 没找到一张表时先核实持久化范围。例如 Tomorrow 的常规训练样本在作业内存里，不能要求它具有 D25 的样本表。

| 数据库或目录 | 谁写、保存什么 | 谁用、怎样影响结果 |
| --- | --- | --- |
| [`train/samples/<profile>/`](e_训练设计.md#db-samples) | 训练写 D25 样本。V1 临时目录，V2/V3/V5 按身份封存 `samples.sqlite3` | [拟合与验证](e_训练设计.md#training-profiles)读特征、标签和分区。荐股加载[模型工件](e_训练设计.md#71-封存样本与模型文件)，不读取样本库 |
| [train/maintenance.sqlite3](e_训练设计.md#db-maintenance) | 训练维护到期状态、提醒登记与回执 | 供维护状态查询，提醒接口和实际调用分开核实。没有模型特征或选席权重 |
| [`recommendation/<profile>/publication_state.sqlite3`](c_评分设计.md#db-publication) | 荐股控制路径预留序号 | 本轮在内存分配。序号跳跃不能推算漏掉多少张榜 |
| [`recommendation/<profile>/freeze.sqlite3`](c_评分设计.md#db-freeze) | 荐股按档位、策略、交易日首次正式提交 | [只读历史](c_评分设计.md#12-第11层动作整批发布和冻结)取原名次和动作。结算用原记录身份 |
| [`research/<profile>/traces/<日期>.sqlite3`](c_评分设计.md#db-traces) | 审计按日保存已提交事件及隔离记录 | 核原决策、输入与审计，不能重新决定正式席位 |
| [`research/<profile>/outcomes.sqlite3`](c_评分设计.md#db-outcomes) | 结算写入 D25 目标结果，保留原口径基准与历史结算 | 按原冻结和期限读取。D25 的目标结算取四期均值 |
| [research/tomorrow/outcomes.sqlite3](c_评分设计.md#db-outcomes) | 结算写入各档 Tomorrow 次日目标结果 | 以原冻结身份区分档位。独立目标库没有基准收益表 |

**只读历史与独立研究。** [`recommendation/tomorrow/freeze.sqlite3` 和 `targets.sqlite3`](c_评分设计.md#db-freeze)仅供回查历史共享身份。[`daily_window.sqlite3`](d_下载设计.md#db-market)是独立短窗诊断。研究目录中的 [H1、历史筛选及残差研究库](e_训练设计.md#db-training-research)按研究任务解释，同名文件未必有相同结构。不要把独立研究结果写回正式记录。

<a id="db-routes"></a>

### 从字段到结果，再从结果查回原件

- **成交额。** [年库 `qfq_amount`](d_下载设计.md#field-daily-price-revision-qfq-amount)以元计。查[V5 序列与 D25 均额](e_训练设计.md#training-amount)时核信号日是否被提前纳入。查[流动性过滤](c_评分设计.md#decision-amount)时另核中位数。只搜同名列会漏掉派生字段。
- **行业。** 发现一只股票没有取得 D25 预测，先查[行业与模型匹配](c_评分设计.md#decision-industry)，再核[训练时的分组](e_训练设计.md#training-industry)和[当时采用的发布](d_下载设计.md#db-industry)。V3 虽然全市场排序，仍使用行业信息。
- **质押。** 股价、模型概率都正常却没有入榜，先查[过滤及动作原因](c_评分设计.md#decision-pledge)，再核[比例、日期和覆盖状态](d_下载设计.md#field-company-facts-pledge-pct)。只有旧值时还要查[原件资格](d_下载设计.md#5152-轮次调度与字段复核)，不能从空响应推定零股。
- **收益。** 从[结算](c_评分设计.md#db-outcomes)按外层记录身份找[冻结](c_评分设计.md#db-freeze)，从冻结原文的内层决策身份找[审计](c_评分设计.md#db-traces)。要判断收益改善，还须还原[同时点可交易总体和成本](c_评分设计.md#155-独立验收与一次终端留出)。

![下载、训练、预载、盘中每轮、正式冻结、成熟结算与 Web 展示的读取输入和交付边界](diagrams/database-access.svg)

**怎样维护字典。** 每张表写清用途、唯一写入者、全部读者、主键、索引、事务、发布边界、保留范围和预计读写量。每列在所属业务写一次物理定义，注明中文含义、类型、单位、原始来源、空值、更新比较规则、读写代码和用途。多个消费者共用时链接到各自计算和异常处理。年度分区只列一套结构。按[字段审查清单](review.md#field-review)核对实际调用。

### 5.1 跨业务供数与消费者核对

**这条资料在决策前可见吗？** 同一条公告，即使披露和本地发布时间相同，两次启动实际读到并采用它的时刻也可能不同。图中 14:50 仅为示例。回放须核对原批次的实际时点和采用凭据，不能用今天的数据库推定当时已经采用。

![同一条公告在本轮输入锁定前采用与事后采用的差别，以及原榜复现、四组盲算和成熟结算的顺序](diagrams/point-in-time.svg)

报价也要核实收到的时间。来源显示 15:00、实际在 15:00 后才收到的报价，即使能复现合法补冻，也不能证明正点可见。全市场原行按初筛时刻核，定向行按评分输入时刻核。详见[原始附件与盲算](c_评分设计.md#154-研究特征和各道门的增量)。

**同一个名字可能指三种东西。** 例如成交额在年库是 `daily_price_revision.qfq_amount`，在训练读取对象里是 `HistoryTrainingPoint.qfq_amount`，在部分样本表里变成 `avg_amount_20d`。核对代码时按以下顺序追踪。输入位置和量额单位只在[下载字典](d_下载设计.md#db-prices)定义，配置来源见 [download.json 字典](d_下载设计.md#9-downloadjson-配置字典)。

| 要核对的交接 | 代码和文档入口 | 容易出错的地方 |
| --- | --- | --- |
| 参考发布 → 本轮名单 | [下载准备](../src/trader/download/application/prepare_reference.py) → [发布读取](../src/trader/recommendation/infra/market_data/published_references.py) → [静态缓存](../src/trader/recommendation/application/pipeline/static_market/static_market_cache.py) | 对照[初筛](c_评分设计.md#2-第1层读取全部股票的名单和st状态)核原检查日和本轮观察时刻。行业、预载与行情请求沿用放行名单，ST 未知保留未核实标记 |
| 原始行 → 价格列 | [腾讯日线解析](../src/trader/download/infra/tencent_daily.py) → [价格分支](../src/trader/download/infra/tencent_qfq_supplier.py) → [列编码](../src/trader/download/infra/price_columns.py) | [股数](d_下载设计.md#field-daily-price-volume)和[金额](d_下载设计.md#field-daily-price-revision-qfq-amount)各有换算，不能按价格复权比缩放成交额 |
| 固定发布 → 样本 | [训练读取](../src/trader/download/infra/history_prices.py) → [日历对齐](../src/trader/training/infra/history/aligned_training_rows.py) → [D25 样本](../src/trader/training/infra/sample_builder.py) | 先区分停牌、估值与缺行，再查[滚动窗口](e_训练设计.md#training-amount)。成交量取 `raw_volume`，历史金额取 `qfq_amount` |
| 历史与本轮报价 → 在线输入 | [历史投影](../src/trader/recommendation/infra/market_data/published_history_bars.py) → [历史指标](../src/trader/recommendation/domain/market/history_metrics.py) → [当轮特征](../src/trader/recommendation/infra/normalization/features.py) | 对照[训练](e_训练设计.md#training-parity)与[推断](c_评分设计.md#decision-parity)的时点、单位、顺序和缺失处理。盘中取本轮可见报价，不能提前使用当天最终收盘 |
| 公司正式事实 → 风险 | [正式读回](d_下载设计.md#db-company-published) → [PublishedCompanyResearch](../src/trader/recommendation/infra/market_data/published_company_research.py) → [风险判定](../src/trader/recommendation/domain/market/research.py) | `CompanyFacts` 在内存中投影，字段有值和证据齐备分别核对。查[事件状态](c_评分设计.md#decision-events)时不能只看公告标题 |
| 模型 → 榜单 | [工件与复用](e_训练设计.md#7-缓存复用检查与工件发布) → [模型与排序规则](c_评分设计.md#7-第6层达标预测与四档差异) → [页面](#81-页面展示) | 各档、各策略分别核验模型身份。达标概率、排序依据、本地分和动作各有含义 |

**盘中向哪里取数？** 正常评分轮按[同批锁定的报价、分钟数据](c_评分设计.md#4-第3层实时行情采集与批次锁定)和已预载资料计算，不逐股访问业务库。[Long 单独更新](c_评分设计.md#13-哪些共享哪些必须分开)。HTTP 与 SSE 只读已发布结果。启动时能查到资料，仍需核对盘中是否实际采用。

**资源设置单独核对。** `sqlite.json` 的页缓存与 mmap 由 `SQLiteIoPolicy` 交给下载和荐股已有连接。训练样本连接用 `training.json.resources.samples`，批读、队列、CPU 和内存预约见[训练资源](e_训练设计.md#62-作业资源配置与仍待核对的常量)。公司预载由 `bootstrap.py` 通过 `ExecutionSettings` 和 `CompanyPreloadSettings` 注入，线程启动、停止与回收见[第 3 章](#3-启动运行和退出)。结构核对、真实字段覆盖、性能和收益须分别取证。

## 6. HDD 与 SSD 怎样分别设计

| 事项 | HDD 候选方向 | SSD 候选方向 | 必须一起检查 |
| --- | --- | --- | --- |
| 批读 | 按物理库、日期归组顺序读取 | 比较小批和适度并发 | 总耗时、读取字节、RSS、是否重复扫描 |
| 批写 | 单物理库一个 writer，合并事务减少寻道 | 比较批次和独立库并发 | 持久性、锁等待、事务数、尾批恢复 |
| 连接与索引 | 复用连接，按真实条件设计索引 | 同样避免重复连接和冗余索引 | 查询计划、写放大、整个业务耗时 |
| WAL/checkpoint | 在提交边界控制集中写入成本 | 比较 checkpoint 频率和写放大 | WAL 大小、关闭成本、故障恢复 |
| 样本布局 | 顺序读取、连续数组候选 | 批读与映射读取候选 | 首次生成、复用、增量和清理总成本 |

`runtime.json.disk_medium` 选择本机存储策略。`sqlite.json.sqlite_policy.hdd/ssd` 各有连接超时、读窗、驱动批次和 checkpoint，随仓两组取值相同。`download.history.write_batches` 按介质分别配置。2026-11-05 的训练接续限定当次 HDD 机器，两台机器的样本、报告和待验项分别记录。核对一次实测时，同时查当次的配置值、用户确认的物理介质和检测结果，见 g 第4.5节。

组合根`BuildSQLitePolicy`选择唯一不可变策略，显式配置优先，自动检测unknown使用HDD保守策略。下载、训练及荐股持久化adapter把同一个策略传到公共SQLite边界；只读HTTP/Web不自行选介质或打开业务数据库。`connection_timeout_seconds`进入连接超时，`read_window_rows`限制底层取行窗口，`transaction_batch_rows`限制一次驱动批量提交的行数，`checkpoint_mode`由显式checkpoint操作消费。驱动分批仍处于调用者原有事务内，不按每个小批次分别COMMIT。

history另外通过`ChooseHistoryWriteTuning`选择业务writer的flush阈值：HDD首建8股/16384格，增量16股/8192格；SSD首建及增量16股/8192格，unknown按HDD。它与SQLite驱动批次是不同层的限制，不共享第二套默认值。策略和消费者证据及实测状态只记入g。

不得关闭正式数据持久性或弱化完整性换取速度。SQLite、数组和列式候选必须把首建、增量、重复读、取消、恢复、关闭都计入，不只比较一次查询。

## 7. 配置文件怎样写清楚

### 7.1 文件归属

下面的文件全部位于仓库 `config/` 目录；本表说明文件分工，各字段的当前值和消费者放在对应详细章节。

| 文件 | 主要配置 | 作用边界 | 详细字段放在哪里 |
| --- | --- | --- | --- |
| `runtime.json` | 数据目录、运行目录、介质、配置入口 | 组合根 | 本章 |
| `strategy.json` | 默认评分档位 `scoring_profile` | 统一解析 | 本章 |
| `sqlite.json` | hdd/ssd 连接、批次、读窗、checkpoint | 公共存储 | 本章 |
| `scheduler.json` | deadline、worker、队列、轮次和退出 | 荐股调度 | c 第1、14章 |
| `market_data.json` | 行情来源、请求期限、重试、熔断 | 荐股采集 | c 第4章 |
| `history_quotes.json` | 历史月份行情的更新间隔、有效期、请求期限及查看人数 | 历史冻结行情后台任务 | 第8.1节 |
| `cache.json` | 数据集、容量、有效期、分组和总内存 | 荐股内存 | c 第13章 |
| `download.json` | 历史与公司同步的范围、请求、断点、PDF/OCR，以及独立短窗参数 | 下载与短窗诊断 | d 第9章 |
| `industry.json` | 当前行业的月度刷新日 | 巨潮分类目录与逐股行业变更 | d 第2.5节 |
| `training.json` | 四档窗口、线程、内存、模型与早停 | 训练 | e 第6章 |
| `features.json` | 特征定义和参数 | 特征合同 | c 第6章、e 第3章各说明消费用途，定义只保留一处 |
| `filter.json` | 资格、黑名单、硬过滤 | 荐股第2、4层 | c 第3、5章 |
| `scoring.json` | 评分组件和权重 | 荐股第7层 | c 第8章 |
| `risk.json` | 本地风险 | 荐股第8层 | c 第9章 |
| `selection.json` | 四档两策略涨幅阈值、动作、六席、板块限制 | 训练目标、荐股及结算 | c 第10、12章 |
| `cost.json` | 往返成本场景 | 离线收益评价 | c 第15章 |
| `delivery.json` | API、SSE、客户端恢复参数 | 只读交付 | 第8章 |
| `long.json`、`long_watchlist.json` | Long 行为和固定名单 | 独立展示 | 第8章 |
| `research.json` | 研究分区、评价和统计参数 | 离线研究 | c 第15章、e 第8章 |
| `performance.json` | 负载、轮数、延迟、内存和介质门槛 | 测量与验收 | 第10章 |
| `deepseek.json` | 既有请求、预算和复核参数 | 可选复核 | c 第11章；改造暂缓 |

### 7.2 字段说明格式

```mermaid
flowchart TD
    R[runtime 目录和介质选择] --> S[strategy 默认评分档位]
    S --> J[加载各业务JSON参数]
    J --> P[统一解析 类型与关系检查]
    P --> B[bootstrap 显式注入]
    B --> X[按本次入口注入下载 训练或荐股]
```

配置按 JSON 路径逐个叶子字段列清单；数组需写元素结构，动态名称需写允许值。每行必须有当前值、中文意思、类型、单位、范围、解析者、最终消费者、在哪一步起作用、何时生效及是否影响结果身份。敏感配置只写凭据位置，不写秘密内容。字段表前必须注明文件；混合多个来源时拆表，或逐行写清来源。

以下字段来自 `config/runtime.json`，字段路径从该文件根节点开始，不含额外的 `runtime` 层。

| 字段路径 | 中文意思 | 类型/单位 | 核对时当前值 | 作用 | 生效和约束 |
| --- | --- | --- | --- | --- | --- |
| `runtime_dir` | 运行状态目录 | 路径 | `.runtime/trader` | 组合根建立运行资源 | 启动读取；不得提交运行数据 |
| `data_dir` | 业务数据根目录 | 路径 | `data` | 各业务构造自己的数据路径 | 启动读取；不是自动删除范围 |
| `disk_medium` | 选择存储策略 | `hdd/ssd` | 随仓配置为 `hdd`，本机可单独设置 | 给实际读写 adapter 注入策略 | 启动读取，实际介质与性能按各机器验证 |
| `strategy_config` | 业务配置入口 | 文件名 | `strategy.json` | 统一配置解析 | 启动一次读取 |
| `long_watchlist` | Long 名单文件 | 文件名 | `long_watchlist.json` | Long 只读名单 | 不影响短线模型身份 |

以下字段来自 `config/sqlite.json` 的 `sqlite_policy` 对象。`<介质>` 表示 `hdd` 或 `ssd`，由上表 `disk_medium` 选择。

| 字段路径 | 中文意思 | 类型/单位 | 核对时当前值 | 作用 | 生效和约束 |
| --- | --- | --- | --- | --- | --- |
| `sqlite_policy.<介质>.connection_timeout_seconds` | SQLite 等锁超时 | 秒 | 两组均5 | 连接边界 | 有限正值；不能无限等待 |
| `sqlite_policy.<介质>.read_window_rows` | 一批读取的行数 | 整数/行 | 两组均512 | 批读 adapter | 先测后调 |
| `sqlite_policy.<介质>.transaction_batch_rows` | 每次向驱动批量提交的行数上限 | 整数/行 | 两组均64 | 公共SQLite批写边界 | 分批不拆业务事务，不改变逻辑原子单位 |
| `sqlite_policy.<介质>.checkpoint_mode` | WAL 收尾方式 | 枚举 | 两组均TRUNCATE | 连接/任务收尾 | 计入真实收尾耗时 |

这张表只是已核对的公共字段，不冒充全部参数字典已完成。其它文件逐叶清点和调用者对照是 g 中 P06、P07 及各业务任务的明确交付物。

合法改值要真正传到消费者；不能读完配置又用硬编码替代，也不能用“必须等于当前默认值”锁死调参。配置重启生效，只有改变特征、样本、模型语义的字段才影响对应身份。

### 7.3 完整配置清点与身份边界

随仓 `config/` 顶层有 22 个 JSON 文件。第7.1节按文件列出字段字典所在章节，历史月份行情的五项配置见第8.1节。数组按元素结构或具名选择器说明。`config/performance_fixture/manifest.json` 位于子目录，供 g 第4.5节核对性能夹具。`fixture_id` 为夹具名称，`seed` 为整数种子。两者只标识对照输入，不控制生产采集、拟合或发布。

解析是输入边界，最终消费者决定参数是否实际起作用。`runtime_loader._configuration_identity`包含合并runtime配置，但排除`sqlite_policy`和`pipeline.history_preload`；`factor_validation._strategy_contract_identity`包含完整strategy合并配置（包括描述性因子字段和关闭的公司奖励参数）。组合根再合并runtime、strategy和cost身份。改因子文义会形成新的运行配置身份，不重写旧冻结记录，也不改模型工件特征manifest身份。

公共路径/介质的五个叶子及SQLite两介质各四个叶子已逐项列于7.2。`strategy.json.scoring_profile`是枚举`v1/v2/v3/v5`（当前`v2`），由`LoadStrategySettings`解析；显式入口可覆盖档位，结果身份保留有效档位。其余评分文件见[c第16章](c_评分设计.md#16-字段配置与消费者核对)，下载的实际表列及配置见[d第8–9章](d_下载设计.md#8-当前数据库与字段字典)，训练见[e第3及6章](e_训练设计.md#61-trainingjson现有逐叶配置)。字典按所属业务定义，本章只维护跨业务消费者；现场未提交实现不据此认定已交付或已验收。

#### scheduler.json

来源：`config/scheduler.json`。`runtime_loader.LoadRuntimeSettings` → `PipelineSettings` → `bootstrap`、`runtime/schedule.py`、`supervisor.py`及各有界队列。事件队列/worker为正整数，执行器排队容量和来源urgent线程数允许0；轮期限0.1–180秒，停止期限≥0.1秒；预载提示0.001–3600秒；cadence为正秒。所有字段启动生效；除`history_preload`外进入runtime身份。

| 字段路径 | 中文作用 | 当前值 | 类型/单位 |
| --- | --- | --- | --- |
| `pipeline.event_queue_size` | 事件队列容量 | `512` | 整数 |
| `pipeline.priority_queue_size` | 高优先级队列容量 | `64` | 整数 |
| `pipeline.executors.control.normal_workers` | 每档控制池普通线程数 | `1` | 正整数/线程 |
| `pipeline.executors.control.urgent_workers` | 每档控制池紧急线程数，保证控制请求有独立lane | `1` | 正整数/线程 |
| `pipeline.executors.control.queue_capacity` | 控制池普通排队容量 | `4` | 非负整数/任务 |
| `pipeline.executors.source_data.normal_workers` | 共享来源调度普通线程数 | `5` | 正整数/线程 |
| `pipeline.executors.source_data.urgent_workers` | 共享来源紧急线程数，0表示不分独立lane | `1` | 非负整数/线程 |
| `pipeline.executors.source_data.queue_capacity` | 共享来源普通排队容量 | `5` | 非负整数/任务 |
| `pipeline.executors.candidate_quotes.workers` | 定向报价池线程数 | `4` | 正整数/线程 |
| `pipeline.executors.candidate_quotes.queue_capacity` | 定向报价排队容量 | `4` | 非负整数/任务 |
| `pipeline.executors.market_quotes.workers` | 全市场报价池线程数 | `3` | 正整数/线程 |
| `pipeline.executors.market_quotes.queue_capacity` | 全市场报价排队容量 | `3` | 非负整数/任务 |
| `pipeline.executors.intraday_minutes.workers` | 分钟池线程数及每批分钟并发上限，使用同一值 | `5` | 正整数/线程 |
| `pipeline.executors.intraday_minutes.queue_capacity` | 分钟请求排队容量 | `5` | 非负整数/任务 |
| `pipeline.executors.http_workers` | HTTP隔离进程并发上限 | `12` | 正整数/进程 |
| `pipeline.round_timeout_seconds` | 整轮统一期限 | `180` | 数值/秒 |
| `pipeline.shutdown_timeout_seconds` | 停止等待期限 | `30` | 数值/秒 |
| `pipeline.long_quote_max_age_seconds` | Long 实时报价最大来源年龄；按source_time计算，超过后保留报价并标记过期降级 | `30` | 正数/秒；必填，自定义scheduler须补齐 |
| `pipeline.history_preload.warn_after_seconds` | 历史预载慢提示期限 | `300` | 数值/秒 |
| `pipeline.company_preload.timeout_seconds` | 公司快照完整预载总期限 | `30` | 有限数值/秒，0.001–3600；不逐尝试重置 |
| `pipeline.company_preload.publication_attempts` | 完整预载尝试总次数，包含首次 | `3` | 严格整数，1–10；默认首次加最多2次发布身份漂移重读，一般异常不重试；全部尝试共用总deadline |
| `pipeline.cadence_seconds.full_market.before_close` | 任务 full_market 在 before_close 阶段的派发间隔 | `10` | 数值/秒 |
| `pipeline.cadence_seconds.candidate_quotes.before_close` | 任务 candidate_quotes 在 before_close 阶段的派发间隔 | `10` | 数值/秒 |
| `pipeline.cadence_seconds.topk_quotes.before_close` | 任务 topk_quotes 在 before_close 阶段的派发间隔 | `10` | 数值/秒 |
| `pipeline.cadence_seconds.topk_quotes.after_close` | 任务 topk_quotes 在 after_close 阶段的派发间隔 | `10` | 数值/秒 |
| `pipeline.cadence_seconds.long_quotes.before_close` | 任务 long_quotes 在 before_close 阶段的派发间隔 | `10` | 数值/秒 |
| `pipeline.cadence_seconds.long_quotes.after_close` | 任务 long_quotes 在 after_close 阶段的派发间隔 | `10` | 数值/秒 |
| `pipeline.cadence_seconds.score.before_close` | 任务 score 在 before_close 阶段的派发间隔 | `10` | 数值/秒 |
| `pipeline.cadence_seconds.intraday_tail.afternoon` | 任务 intraday_tail 在 afternoon 阶段的派发间隔 | `10` | 数值/秒 |
| `pipeline.cadence_seconds.intraday_tail.final_review` | 任务 intraday_tail 在 final_review 阶段的派发间隔 | `10` | 数值/秒 |
| `pipeline.cadence_seconds.industry_heat.warmup` | 任务 industry_heat 在 warmup 阶段的派发间隔 | `120` | 数值/秒 |
| `pipeline.cadence_seconds.industry_heat.morning` | 任务 industry_heat 在 morning 阶段的派发间隔 | `60` | 数值/秒 |
| `pipeline.cadence_seconds.industry_heat.afternoon` | 任务 industry_heat 在 afternoon 阶段的派发间隔 | `60` | 数值/秒 |
| `pipeline.cadence_seconds.industry_heat.final_review` | 任务 industry_heat 在 final_review 阶段的派发间隔 | `60` | 数值/秒 |
| `pipeline.publish_heartbeat_seconds` | 发布心跳间隔，与关闭预算共同限制 SSE 单次写入等待 | `15` | 数值/秒 |

上述executors由`settings/execution.ParseExecutionSettings`严格解析为不可变ExecutionSettings；缺项、未知键、布尔冒充整数及非法范围均拒绝。normal_workers与urgent_workers相加是对应池总线程数，urgent排队容量仍由有界执行器随urgent线程数推导。控制池至少各有1条普通/紧急线程；其他池不接受没有消费者的urgent配置。分钟loader已移除隐藏的5线程截断，合法值传到实际请求并发；所有新参数重启生效并进入runtime身份，不改变模型manifest、180秒整轮上限或168次复核预算。

旧`pipeline.market_workers`迁为source_data的normal_workers；保留旧自定义容量时，urgent_workers按原规则在market_workers>1时填1，否则填0。三个未消费的normalization_workers/strategy_workers/deepseek_workers删除，旧键一律拒绝，无兼容别名。现有自定义scheduler配置须按此13叶子结构迁入，并补必填company_preload的timeout_seconds/publication_attempts，默认30/3。唯一解析生成CompanyPreloadSettings，由组合根及所有具名诊断传给PublishedCompanyResearch；总deadline跨重读共享，取消不读取证据，失败/取消不采用部分投影，无可空或隐藏默认回退。原12,000代码安全上限不作为性能调参入口。

#### market_data.json

来源：`config/market_data.json`。`runtime_loader` → `MarketDataSettings` → 组合根显式注入`infra/market_data`来源路由/来源lane及公共HTTP。超时为有限正秒，次数和行数为正整数，布尔严格解析；`tushare.token_file`仅记位置，不记内容。来源合同标识不证明来源被调用。进入runtime身份；开关关闭仍保留配置身份。

| 字段路径 | 中文作用 | 当前值 | 类型/单位 |
| --- | --- | --- | --- |
| `market_data.eastmoney_timeout_seconds` | 已解析并校验的东财期限。生产分时请求实际使用下列 candidate_timeout_seconds | `8` | 数值/秒 |
| `market_data.sina_timeout_seconds` | 新浪备用请求期限 | `8` | 数值/秒 |
| `market_data.full_market_primary_timeout_seconds` | 全市场主路期限 | `12` | 数值/秒 |
| `market_data.full_market_quote_attempts` | 全市场主路尝试上限 | `2` | 整数 |
| `market_data.candidate_timeout_seconds` | 定向行情期限，也用于生产东财分时 HTTP 请求和分时批次 | `3` | 数值/秒 |
| `market_data.minimum_market_rows` | 全市场完整性最小行数 | `1000` | 整数 |
| `market_data.single_flight` | 同键合并在途请求 | `true` | 布尔 |
| `market_data.circuit_breaker_failures` | 连续失败熔断阈值 | `3` | 整数 |
| `market_data.circuit_breaker_seconds` | 熔断冷却 | `30` | 数值/秒 |
| `market_data.source_contracts.eastmoney` | eastmoney来源合同标识；进入来源/批次身份，不代表本轮实际调用 | `"eastmoney_quote_security_master"` | 文本 |
| `market_data.source_contracts.sina` | sina来源合同标识；进入来源/批次身份，不代表本轮实际调用 | `"sina_quote_backup"` | 文本 |
| `market_data.source_contracts.tencent` | tencent来源合同标识；进入来源/批次身份，不代表本轮实际调用 | `"tencent_quote"` | 文本 |
| `market_data.source_contracts.tushare` | tushare来源合同标识；进入来源/批次身份，不代表本轮实际调用 | `"tushare_sdk_120_point_daily_audit"` | 文本 |
| `market_data.tushare.enabled` | 功能启用 | `true` | 布尔 |
| `market_data.tushare.points` | Tushare积分声明 | `120` | 整数 |
| `market_data.tushare.timeout_seconds` | 物理请求期限 | `8` | 数值/秒 |
| `market_data.tushare.token_file` | 凭据文件位置 | `".token_key"` | 文本 |

#### delivery.json

来源：`config/delivery.json`。`runtime_loader` → `ServerSettings/ApiSettings` → HTTP/SSE及Web投影。端口1–65535，容量为正整数，保留时间为有限正秒；`TRADER_HOST/TRADER_PORT`可覆盖监听配置。查询条数不改变固定六席，HTTP仅读application投影。启动生效并进入runtime身份，环境覆盖另由有效ServerSettings携带。

| 字段路径 | 中文作用 | 当前值 | 类型/单位 |
| --- | --- | --- | --- |
| `server.host` | 监听地址 | `"127.0.0.1"` | 文本 |
| `server.port` | 监听端口 | `5000` | 整数 |
| `server.debug` | 调试开关 | `false` | 布尔 |
| `server.use_reloader` | 重载开关 | `false` | 布尔 |
| `server.allow_insecure_non_loopback` | 允许非回环明文监听 | `false` | 布尔 |
| `api.default_top_n` | 解析并校验默认条数。当前榜单接口返回发布快照中的全部席位 | `12` | 整数 |
| `api.maximum_top_n` | 解析并校验条数上限。当前榜单接口没有使用该值截断快照 | `12` | 整数 |
| `api.sse_history_size` | SSE保留事件数 | `256` | 整数 |
| `api.sse_client_queue_size` | 单客户端事件队列容量 | `16` | 整数 |
| `api.sse_max_clients` | SSE客户端上限 | `32` | 整数 |
| `api.web_snapshot_retention_seconds` | 浏览器快照保留时间 | `35` | 数值/秒 |

#### deepseek.json

来源：`config/deepseek.json`。`runtime_loader` → `DeepSeekSettings` → `DeepSeekBudgetLedger`、reviewer及显式HTTP客户端。当前`enabled=false`；读取配置不代表已发请求。预算为非负整数，批量/token/窗口为正整数，比例在0–1，期限为正秒；总物理请求≤168，重试/失败也计数。进入runtime身份；本阶段只核对现状，不改复核流程。

| 字段路径 | 中文作用 | 当前值 | 类型/单位 |
| --- | --- | --- | --- |
| `deepseek.enabled` | 功能启用 | `false` | 布尔 |
| `deepseek.base_url` | 复核API地址 | `"https://api.deepseek.com"` | 文本 |
| `deepseek.model` | 复核模型名 | `"deepseek-v4-flash"` | 文本 |
| `deepseek.timeout_seconds` | 物理请求期限 | `20` | 数值/秒 |
| `deepseek.batch_size` | 单次复核股票上限 | `4` | 整数 |
| `deepseek.max_tokens` | 单次输出token上限 | `1800` | 整数 |
| `deepseek.daily_hard_limit` | 每日物理请求总上限 | `168` | 整数 |
| `deepseek.strategy_limits.tomorrow` | tomorrow独立预算桶上限（物理请求次数） | `38` | 整数 |
| `deepseek.strategy_limits.d25` | d25独立预算桶上限（物理请求次数） | `16` | 整数 |
| `deepseek.strategy_limits.shared_preheat` | shared_preheat独立预算桶上限（物理请求次数） | `4` | 整数 |
| `deepseek.strategy_limits.emergency` | emergency独立预算桶上限（物理请求次数） | `5` | 整数 |
| `deepseek.stage_targets.shared_preheat` | shared_preheat阶段软目标（物理请求次数） | `2` | 整数 |
| `deepseek.stage_targets.tomorrow_morning` | tomorrow_morning阶段软目标（物理请求次数） | `6` | 整数 |
| `deepseek.stage_targets.tomorrow_afternoon` | tomorrow_afternoon阶段软目标（物理请求次数） | `10` | 整数 |
| `deepseek.stage_targets.tomorrow_final` | tomorrow_final阶段软目标（物理请求次数） | `5` | 整数 |
| `deepseek.stage_targets.d25_morning` | d25_morning阶段软目标（物理请求次数） | `2` | 整数 |
| `deepseek.stage_targets.d25_afternoon` | d25_afternoon阶段软目标（物理请求次数） | `4` | 整数 |
| `deepseek.stage_targets.d25_final` | d25_final阶段软目标（物理请求次数） | `2` | 整数 |
| `deepseek.stage_targets.emergency` | emergency阶段软目标（物理请求次数） | `0` | 整数 |
| `deepseek.stage_limits.shared_preheat` | shared_preheat阶段硬上限（物理请求次数） | `4` | 整数 |
| `deepseek.stage_limits.tomorrow_morning` | tomorrow_morning阶段硬上限（物理请求次数） | `10` | 整数 |
| `deepseek.stage_limits.tomorrow_afternoon` | tomorrow_afternoon阶段硬上限（物理请求次数） | `18` | 整数 |
| `deepseek.stage_limits.tomorrow_final` | tomorrow_final阶段硬上限（物理请求次数） | `10` | 整数 |
| `deepseek.stage_limits.d25_morning` | d25_morning阶段硬上限（物理请求次数） | `4` | 整数 |
| `deepseek.stage_limits.d25_afternoon` | d25_afternoon阶段硬上限（物理请求次数） | `8` | 整数 |
| `deepseek.stage_limits.d25_final` | d25_final阶段硬上限（物理请求次数） | `4` | 整数 |
| `deepseek.stage_limits.emergency` | emergency阶段硬上限（物理请求次数） | `5` | 整数 |
| `deepseek.adaptive.consecutive_failure_limit` | 连续失败降级阈值 | `2` | 整数 |
| `deepseek.adaptive.rolling_window` | 健康滑动窗口 | `5` | 整数 |
| `deepseek.adaptive.minimum_application_ratio` | 低应用率阈值 | `0.4` | 有限数值 |
| `deepseek.adaptive.healthy_application_ratio` | 健康应用率阈值 | `0.6` | 有限数值 |
| `deepseek.adaptive.healthy_batch_count` | 恢复所需健康批数 | `3` | 整数 |
| `deepseek.adaptive.cooldown_seconds` | 复核降级冷却 | `900` | 数值/秒 |

#### performance.json

来源：`config/performance.json`。`runtime_loader`/`market_policy.ParsePerformanceBudgets` → 性能诊断与门禁比较。行数/轮数/字节/延迟为非负或正数，百分比为有限数值；它们是验收预算，不是自动调度或收益参数。进入runtime身份；`database.hdd.evidence_status=validated`是旧配置标签，不签本轮CodexC后台或当前PC已通过。

| 字段路径 | 中文作用 | 当前值 | 类型/单位 |
| --- | --- | --- | --- |
| `performance_budgets.workload.market_rows` | 全市场测量负载行数 | `5500` | 整数 |
| `performance_budgets.workload.candidate_rows` | 候选测量负载行数 | `5500` | 整数 |
| `performance_budgets.rounds.warmup` | 预热轮数 | `1` | 整数 |
| `performance_budgets.rounds.measurement` | 计量轮数 | `5` | 整数 |
| `performance_budgets.database.hdd.sqlite_improvement_percent` | SQLite候选改善门槛 | `10` | 数值/百分比 |
| `performance_budgets.database.hdd.parquet_improvement_percent` | 列式候选改善门槛 | `15` | 数值/百分比 |
| `performance_budgets.database.hdd.minimum_wins` | 重复测量最少胜出轮数 | `4` | 整数 |
| `performance_budgets.database.hdd.evidence_status` | 原历史证据状态 | `"validated"` | 文本 |
| `performance_budgets.database.ssd.sqlite_improvement_percent` | SQLite候选改善门槛 | `10` | 数值/百分比 |
| `performance_budgets.database.ssd.parquet_improvement_percent` | 列式候选改善门槛 | `15` | 数值/百分比 |
| `performance_budgets.database.ssd.minimum_wins` | 重复测量最少胜出轮数 | `4` | 整数 |
| `performance_budgets.database.ssd.evidence_status` | 原历史证据状态 | `"unverified"` | 文本 |
| `performance_budgets.latency_p95_ms.market_normalization` | market_normalization阶段P95延迟门槛 | `250` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.market_merge` | market_merge阶段P95延迟门槛 | `600` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.canonical_snapshot` | canonical_snapshot阶段P95延迟门槛 | `900` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.targeted_overlay_commit` | targeted_overlay_commit阶段P95延迟门槛 | `100` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.board_preselection` | board_preselection阶段P95延迟门槛 | `5000` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.candidate_union_projection` | candidate_union_projection阶段P95延迟门槛 | `100` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.board_local_scoring` | board_local_scoring阶段P95延迟门槛 | `250` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.two_strategy_board_scoring` | two_strategy_board_scoring阶段P95延迟门槛 | `750` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.three_board_wall_clock` | three_board_wall_clock阶段P95延迟门槛 | `1000` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.global_selection` | global_selection阶段P95延迟门槛 | `100` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.board_ready_to_draft` | board_ready_to_draft阶段P95延迟门槛 | `500` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.quote_to_draft` | quote_to_draft阶段P95延迟门槛 | `5000` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.deepseek_to_hybrid` | deepseek_to_hybrid阶段P95延迟门槛 | `1000` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.sse_publish` | sse_publish阶段P95延迟门槛 | `100` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.browser_patch_to_paint` | browser_patch_to_paint阶段P95延迟门槛 | `100` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.snapshot_api` | snapshot_api阶段P95延迟门槛 | `200` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.etag_api` | etag_api阶段P95延迟门槛 | `50` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.dates_api` | dates_api阶段P95延迟门槛 | `100` | 数值/毫秒 |
| `performance_budgets.latency_p95_ms.status_api` | status_api阶段P95延迟门槛 | `100` | 数值/毫秒 |
| `performance_budgets.data_age_p95_seconds.topk_critical` | topk_critical输入年龄P95门槛 | `2` | 数值/秒 |
| `performance_budgets.data_age_p95_seconds.topk_other` | topk_other输入年龄P95门槛 | `5` | 数值/秒 |
| `performance_budgets.data_age_p95_seconds.candidate_main` | candidate_main输入年龄P95门槛 | `5` | 数值/秒 |
| `performance_budgets.data_age_p95_seconds.candidate_other` | candidate_other输入年龄P95门槛 | `10` | 数值/秒 |
| `performance_budgets.data_age_p95_seconds.full_market_main` | full_market_main输入年龄P95门槛 | `10` | 数值/秒 |
| `performance_budgets.data_age_p95_seconds.full_market_other` | full_market_other输入年龄P95门槛 | `15` | 数值/秒 |
| `performance_budgets.memory.cache_logical_bytes` | 缓存逻辑字节门槛 | `536870912` | 整数 |
| `performance_budgets.memory.process_peak_rss_bytes` | 进程RSS字节门槛 | `3221225472` | 整数 |
| `performance_budgets.memory.growth_percent` | 内存增长观察参考 | `20` | 数值/百分比 |
| `performance_budgets.relative_regression_percent` | 相对回退百分比门槛 | `5` | 数值/百分比 |

#### research.json

来源：`config/research.json`。`training/infra/research_settings.LoadResearchSettings` → 离线研究/终端留出及消融合同；与`training.json`正式拟合设置分开。跨度/隔离为正交易日，profile为已支持档位，arms为显式有序方案名；研究身份消费，不注入在线数值评分。

| 字段路径 | 中文作用 | 当前值 | 类型/单位 |
| --- | --- | --- | --- |
| `terminal_holdout_sessions` | 一次终端留出交易日数 | `200` | 整数 |
| `embargo_sessions.tomorrow` | tomorrow研究分区隔离交易日数 | `5` | 整数 |
| `embargo_sessions.d25` | d25研究分区隔离交易日数 | `5` | 整数 |
| `fit_date_candidates` | 按 profile、dates[] 独立登记离线候选拟合跨度 | `[{"profile":"v1","dates":[500,750,1000]},{"profile":"v2","dates":[750,1000,1250]},{"profile":"v3","dates":[500,750,1000]},{"profile":"v5","dates":[61,120,250]}]` | 有序数组 |
| `ablation_arms` | 离线消融方案集合 | `["rule_only","rule_model_gate","profile_model_utility","pooled_model_utility"]` | 有序数组 |
| `deepseek_comparison_arms` | 复核对照方案集合 | `["local_only","structured_facts_veto"]` | 有序数组 |

### 7.4 cache.json：数据集、容量和预算

模型发布元数据由轮外观察任务每 30 秒读取，按档位和策略保留状态。共享缓存只列实际参与读写或常驻计量的 11 个数据集。行情列批次、板内参考、资格与本地草稿仍由各自业务持有，名称相同的特征或诊断不构成缓存读写。外部配置须按下表同步更新 `cache.json`，启动拒绝旧键。现有模型、样本和冻结文件无需为此更改。

来源：`config/cache.json.cache_policy`；`market_policy.ParseCachePolicy`解析为不可变`CachePolicy`，`bootstrap`创建同一有界缓存，`infra/cache.py`控制容量/年龄/组字节和总池预算，具体语义失效见c第13及16.8节。启动生效，进入runtime身份；`persisted=false`表示不落盘，不代表对应业务没有正式数据库。

每个`datasets.<名称>`都必须有以下八个叶子，下面逐数据集给出全部当前值。TTL和动作年龄为可空非负秒，capacity为正条数，group须存在于groups，persisted为严格布尔；cadence_task为调度任务名或null，multiplier为正倍数或null。引用cadence的两组用对应任务有效间隔作为刷新TTL，再乘3作为动作最大年龄（当前10/30秒）。缓存复用保留原source_time，TTL不授予新来源时间。

| 叶子 | 中文作用/最终消费者 |
| --- | --- |
| `refresh_ttl_seconds` | 缓存fresh/stale判定；null时由cadence解析 |
| `action_max_age_seconds` | 是否允许新动作的最大来源年龄；null时由cadence×multiplier解析 |
| `cadence_task` | 获取统一调度间隔的任务名 |
| `action_max_age_multiplier` | 由调度间隔推导动作年龄的倍数 |
| `negative_ttl_seconds` | 失败/负缓存保留秒数；不伪装成功观测 |
| `capacity` | 此数据集LRU最多条数；完整总体容量不足明确失败 |
| `group` | 共享字节预算所属组 |
| `persisted` | 缓存是否允许持久化（当前全部false） |

| datasets名称 | 刷新TTL秒 | 动作年龄秒 | cadence_task | 年龄倍数 | 负缓存秒 | 容量条 | 组 | persisted |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `full_market_quotes` | `null` | `null` | `"full_market"` | `3` | `10` | `12000` | `"observation"` | `false` |
| `candidate_quotes` | `null` | `null` | `"candidate_quotes"` | `3` | `3` | `12000` | `"observation"` | `false` |
| `intraday_minutes` | `45` | `90` | `null` | `null` | `45` | `12000` | `"observation"` | `false` |
| `security_master_calendar` | `259200` | `259200` | `null` | `null` | `300` | `12000` | `"observation"` | `false` |
| `quote_factor_inputs` | `86400` | `86400` | `null` | `null` | `60` | `12000` | `"feature_batches"` | `false` |
| `market_cross_section` | `86400` | `86400` | `null` | `null` | `60` | `4` | `"feature_batches"` | `false` |
| `raw_deepseek_review` | `600` | `600` | `null` | `null` | `60` | `2000` | `"review"` | `false` |
| `strategy_deepseek_review` | `600` | `600` | `null` | `null` | `60` | `2000` | `"review"` | `false` |
| `deepseek_seen_codes` | `600` | `600` | `null` | `null` | `60` | `6000` | `"review"` | `false` |
| `published_recommendation_view` | `86400` | `86400` | `null` | `null` | `60` | `72` | `"projection"` | `false` |
| `published_date_index` | `86400` | `86400` | `null` | `null` | `60` | `3` | `"projection"` | `false` |

| cache_policy下其它叶子 | 当前值 | 中文作用/类型及范围 |
| --- | --- | --- |
| `groups.observation` | `276824064` | 对应组逻辑字节上限，正整数 |
| `groups.feature_batches` | `51380224` | 对应组逻辑字节上限，正整数 |
| `unallocated_bytes` | `156237824` | 原快照及本地评分空组的 149 MiB 保持未分配，不转给其他组。四个活动组上限与未分配额度之和必须等于 `total_bytes` |
| `groups.review` | `26214400` | 对应组逻辑字节上限，正整数 |
| `groups.projection` | `26214400` | 对应组逻辑字节上限，正整数 |
| `total_bytes` | `536870912` | 业务缓存逻辑总上限，正整数字节 |
| `runtime_reserve_bytes` | `8388608` | 运行控制预留，非负整数字节 |
| `pool_total_bytes` | `545259520` | 总资源池字节，须覆盖业务缓存与运行预留 |
| `estimator` | `"canonical_json_utf8"` | 逻辑大小估算器标识，canonical_json_utf8 |

### 7.5 long_watchlist.json：名单元素结构

在线页面使用 Long 当前接口返回的成员、选择锚点和分组，并保留服务的就绪状态。等待服务或读取失败且无可用在线快照时，页面标明正在展示随包名单。

当前配置 `config/long_watchlist.json` 由 `LoadLongWatchlist` 解析，`LongRuntime` 启动时加载。共 113 只、33 组，其中卡脖子行业 49 只、高成长赛道 44 只、低价潜力股 20 只。成员和选入依据以配置为准，[本次筛选口径及证据缺口](f_人工审核.md#33-long-观察名单复核2026-12-27)供复查。Long 不参与短线模型、TopK 或冻结。

| 路径模式 | 中文、类型/单位、当前值约定与约束 |
| --- | --- |
| `items[].code` | 六位数字字符串；全局唯一；关联报价 |
| `items[].name` | 非空展示名称；不作为股票身份 |
| `items[].industry` | 文本展示行业；不当作模型点时行业 |
| `items[].target_price` | 可空正数，元/股；当前均null，展示用 |
| `items[].selected_on` | ISO日期；自加入锚点日期 |
| `items[].selection_price` | 正数元/股；自加入涨跌幅分母，不是现价 |
| `groups[].name` | 非空分组名；同category下唯一 |
| `groups[].category` | chokepoint/future_growth/low_price_potential枚举 |
| `groups[].source_section` | document_scan/current_leaders枚举 |
| `groups[].source` | 原选择依据文本；不执行其中的指令、不自动确认财务或收益 |
| `groups[].codes[]` | items中的代码；每个成员恰好属于一组；普通组≤5，低价组≤8且合计≤26、至少两组 |
| `groups[].sections[].source_section` | 同上来源区段枚举 |
| `groups[].sections[].codes[]` | 区段代码有序拼接须恰好等于所属group.codes |

缺价保留名单和锚点，明确缺价；不借短线排序补名单。凭据内容不属于任何字典公开字段。


## 8. Web 与 API 详细设计

### 8.1 页面展示

| 短线组合状态 | 看板展示 | 验收要点 |
| --- | --- | --- |
| 已选席 | 实际席数及固定排名 | 关注和回避仍在原席位，最多 6 席 |
| 合法空榜 | 当批保存的空榜原因、评分尺度和动作人数 | 本轮输入有效且有选席前拒绝证据。仅本地分可与本地门槛比较，达标概率、排名百分位或尺度缺失时不算分差 |
| 本轮失败，有上次结果 | `retained`、原榜、原时点和本次失败原因 | 不能把保留结果用于本轮冻结 |
| 本轮失败，无上次结果 | `unavailable` 和失败原因 | 不显示为合法空榜 |

D25 当前榜单提供达标概率，V3 同时核验排名原始分。旧冻结保留当时的收益预测及成本证据。

每档有一个随服务启停的历史查询线程，按需从正式记录生成日期目录、冻结榜、逐席结算和统计的不可变结果。历史 GET 在请求线程中不连业务库、不执行 SQL。每档最多排队 16 项，同键合并，每项最多等待 50 毫秒。已完成结果最多等 60 秒供首次读取，已交付且存在的正式冻结名单可复用 30 秒。缺榜、日期目录、统计和逐席结算交付后至多复用 1 秒。过载及未启动时不在请求内补读。日期目录未就绪和暂时失败分别返回 HTTP 503 的 `history_dates_pending` 和 `history_dates_unavailable`。历史榜分别报告 `history_pending` 和 `history_unavailable`。统计和逐席结算的等待或失败各自标记，冻结榜仍可查看。

历史冻结行情按日历所示月份异步预取全部已启用档位的Tomorrow/D25正式席位，股票跨档位／策略／日期去重。独立`HistoryQuotes`拥有月份需求、任务和行情池，不使用Long或盘中候选缓存；只复用供应商解析及HTTP技术primitive。`config/history_quotes.json`为其唯一配置：interval_seconds=60、max_age_seconds=120、timeout_seconds=10、lease_seconds=120、maximum_viewers=32，严格接受当前字段。交易日盘前不抓取，已有报价仅按保留状态展示。交易时段每60秒采集。休市期间刷新和展示按同一来源时点校验，午休和提前停止采集时要求达到相应时段结束点，15:00后须补齐真实当日收盘，非交易日使用前一交易日收盘；有效休市快照不重复采集，缺失／失败按60秒重试。失败保留有效报价与真实来源时间，过期标记retained。

用户授权的HTTP窄例外为`PUT /api/freezes/history/watches/<viewer>`（body仅含months数组，每项year/month整数，最多两个去重月份）与同路径DELETE；viewer为最长64字符ASCII字母数字及短横线。PUT只登记内存需求并返回202及error/viewers/quotes诊断，不读业务库、不等待行情。非法参数400、容量已满429、通道未就绪503。每标签页登记打开日历月份及所选历史日期月份，30秒续期、120秒失效，隐藏／关闭释放，恢复重新登记。后台读取月份记录并批量采集，GET仍只读；单档位server同样经过统一档位组合入口。启动无查看需求时不采集，重启后由页面续期恢复，不建立第二份行情持久库。

启动时校验 `history_quotes.json` 中的 `lease_seconds` 必须为 120。历史任务按本次请求的股票代码逐个核对价格、交易日和时效。重复、未请求或被拒收的报价不能填补缺口。仍有缺口时，查看登记和历史查询共用 `partial` 诊断，更具体的失败原因优先显示。合格旧价可带原时间继续展示，直到收到有效报价或该股退出查看范围才清除对应缺口。

月份切换先更新界面，不等待预取。先展示冻结名单与冻结价，最新价未就绪时显示行情加载中，轮询取得报价后更新。保留行情和非当日报价标明来源日期与时间。历史查询线程将已核验的正式席位交给行情后台，短时保留最多每个查看名额六席的日期和代码。仅在对应月份有有效登记时优先补读所选席位的走势和报价，沿用按代码去重及采集间隔。整月预取在目录或逐日读取之间让出执行机会，之后从原位置继续。后台按月份保存目录和逐日冻结记录两处扫描进度，每次目录查询或逐日读取前检查取消和截止时间。超时后从下一次尚未完成的读取继续，完整扫描后才发布股票集合。其它月份扫描期间保留已完成的集合，解除需求后清理对应进度。扫描、行情请求和本地日线读取分别受 timeout_seconds 限制。任何行情更新都不修改冻结名单、排名、动作、分数及锚点。Long 状态和刷新规则不变。

历史页按所选日期逐股展示排名、动作、股票名称和代码、冻结价、冻结日涨跌、结算结果、最新价、今日涨跌和冻结至今的未复权涨跌。Tomorrow 显示次日涨幅，D25 分列 T+2 至 T+5 相对冻结日的涨幅与四日平均。正式结算优先，未结算可展示已观察到的单日表现，区分等待交易日、行情不足、冻结价待核和历史未结算。详情显示原始冻结时间、评分及风险依据、当时目标和结算结果。查询先取逐席结算。历史页跳过跨日统计，接口默认仍返回统计。

历史榜的 content_hash 取已核验的原冻结内容摘要，参与 ETag。结算读取排队时，前端只在档位、策略、日期、冻结版本、摘要和席位代码一致时保留已核实的命中状态及对应涨幅，同时提示正在读取。结算读取失败、已确认缺榜或成功读取到未结算时不沿用旧结算。同月日期目录刷新中或失败时保留已读日期，成功返回空月份时清空。

历史榜首次排队时，250 毫秒后可重试一次。月份目录排队时按 250 毫秒间隔最多重试六次。页面可见且无同键请求在途时，选中历史日期后的前 10 秒内，榜单排队、走势加载中或缺行情时每秒查一次。其余情况每 3 秒检查一次，逐席结算、日线和报价齐全且没有读取异常时，每 5 次检查才请求一次。后台刷新不清空榜单，也不让刷新按钮进入忙碌状态。

HistoryQuotes 按冻结日期和代码去重，先从已发布日线读取原价及配对的前复权收盘，再请求最新报价。同日每批最多 16 股，失败时拆成单股，超过时限则下一轮逐股续读。历史观察跟随结算后台已观察的 History 发布摘要。摘要改变后重新核验并从同一发布读取整段行情，按席替换，读取失败保留此前已核实的日线并标出截止日。此更新仅供历史页查看，评分仍用启动绑定的资料。

历史 GET 仅从内存取日线。按上海时间 15:00 截断，逐交易日保留空位，缺价处折线断开。冻结日原价与冻结价一致才计算累计涨幅、最高收盘涨幅和最大收盘回撤，基准含冻结日，缺失日不参与计算。核对不通过时仍可查看已有原价。历史席位的 performance 包含 status、high_pct、drawdown_pct、逐日 closes（date、price、gain_pct）、收盘参考 quote_close 及刷新失败时保留的日线截止日 retained_through。后两项无值时为 null。D25 已结算的逐日结果为 d25_returns_pct。以上字段参与历史 ETag。

次日及 D25 逐期涨幅优先显示正式结算，其次为已发布日线的可比涨幅。最近已收盘交易日晚于日线截止日时，可单列该期的“收盘参考”。同股报价须来自该日 15:00 起且不晚于观察时刻，价格有效且未停牌。冻结价必须匹配冻结日原价，报价昨收须通过上一市场交易日的原价及前复权配对核验。将报价按已核实的比例换算后与冻结日可比收盘比较，以 quote_close（date、price、gain_pct）单独返回。参考不填入日线、走势、回撤、四日平均或正式命中。未到期、已到期缺日线和冻结价待核逐格区分。D25 已到期的单期表现无需等到 T+5，四日平均及命中仍等待正式结算。

启动时按各档位及策略最近 31 个冻结日汇总仅供查看的历史记录，按原记录摘要去重。只有通过历史原文、摘要和行身份校验且不符合当前结算字段的记录才计入。当前结算跳过这类记录，校验失败仍逐项告警。

首次打开或按 F5 重载，从服务默认档位、Tomorrow 和当前榜开始。页面打开后的轮询与 SSE 更新保留所选档位、策略及历史日期。股票列表第一行显示排序分及本档达标概率，第二行显示本地分、基础分、加分及扣分。按 Enter 或空格打开所选行详情。主动关闭详情后，焦点回到该股当前可见的行。切换视图或原行消失时不回到旧行。

页面并行读取当前整批榜单和运行状态。打开日历或核对已选历史日期时才查月份目录。未发起过月份登记或已确认释放时，不重复发送释放请求。切档共用在途的整批请求，取消旧视图的历史、长期和目录读取。上述读取及状态请求的单次超时为 8 秒。首次读榜失败、服务端转为未就绪或榜单身份变化时，后续状态轮询重新取榜。历史暂时不可读时保留同档、同策略、同日的已载入结果并标明刷新失败。历史接口确认缺少正式记录后清除该日缓存、选中股票和详情，关闭遮罩，显示缺榜。焦点在详情中时回到日期选择按钮。

Tomorrow 和 D25 的 V1 均显示已扣风险的本地分作为排序分，达标概率单独展示，不参与排名或同分裁决。Tomorrow V2/V3/V5 的排序分等于达标概率乘 100。D25 V2/V5 的排序分取达标概率百分位。D25 V3 的排序分是全市场达标 LambdaRank 原始分在当轮可预测总体中的百分位，概率由同一原始分校准得出。例如，排名分 99 不表示有 99% 概率达标。动作另看本地分和风险，因此高排名也可能显示“回避”。历史冻结按当时保存的评分尺度显示，结算显示对应档位的命中状态及实际涨幅。Long 独立刷新固定名单及自加入锚点的涨跌幅。

股票列表下方显示所选策略和档位的一张模型卡片。Tomorrow、D25 的 V1/V2/V3/V5 通过原有策略和档位选项切换。标题标明本榜、上次有效榜或历史冻结使用的模型。尚无榜单时显示本档当前加载的模型；历史冻结仅使用当时的记录，缺少质量凭据时显示未记录。

第二行说明概率是否调整、本期验证与历史平均达标率相比谁的误差更小。点击展开校准系数、样本与达标数、独立验证期及两项 Brier 误差。Tomorrow 单独展示验证用模型的校准。V2/V3/V5 显示按概率选席的日线验证结果。V1 日线样本缺少选席所需的本地分，席位统计显示“不适用”并说明原因。有历史席位记录时按原凭据展示。

第三行显示上海时间的训练完成时刻和资料截止日，若落后则按训练完成当天之前最近一个交易日计算差距。点击展开训练时应有的行情日期、成熟标签截止日、最近一次训练结果和当前本地行情日期。有实际榜单时再列服务首次采用时间、榜单生成时间、评分行情来源时间和预测交易日（Tomorrow 的下一交易日或 D25 的 D+2 至 D+5）。训练失败、取消和待重启提示直接显示。两个详情可分别展开，日历缺失时不推算天数。[校准规则](e_训练设计.md) [评分与准入](c_评分设计.md)

页面按策略校验当前快照。Long 使用`current`视图及`not_applicable`评分状态，读取报价与选入锚点。Tomorrow和D25校验其`frozen`字段。

看板在 `dashboard.js` 之前加载 `freeze_payload.js`，由后者统一整理冻结及历史回执。正式模板直接加载分拆的样式表。公司台账的独立浏览器诊断通过 `dashboard.css` 导入共用样式，两条入口均随 wheel 交付。

短线共享行情把本轮尝试结果和最后可展示报价分开。腾讯失败、新浪成功时标记降级并记录健康来源 1／2，未请求的备用源不计失败。两源都失败时保留上一有效批和原时刻，不以旧价产生新批。负缓存抑制再试期间同样不把旧价算作新采集成功。新浪分页受原并发上限约束，每个在途页独占一个连接句柄，完成后可复用，退出时等待回收。

显式 TopK 报价请求直接走有界行情通道，按紧急队列、同请求合并、超时和限流处理，不用未注册的缓存键。调度器继续跳过已停用的 TopK 自动刷新。

Tomorrow／D25 的日期区常驻“今天”按钮和独立历史日历图标，历史模式旁显所选日期。“今天”一键返回当前推荐视图并保留档位和策略，不依赖今日冻结记录；已在当前视图时不重复请求。历史图标打开按月日历，定位所选日期月份或上海时区本月；今天以下划线标记，历史选中日期用边框标记。所选评分档位和策略下有正式冻结记录的日期标红，点击日期只读显示该日记录。日历只标记数据库中实际存在的正式日期，不补造历史；月份切换按年月读取，不受最近31条日期目录限制。当前结果仍展示真实快照日期与年龄，不把保留的旧快照标成今日数据；Long 隐藏日期操作区。

Long报价按第3章的时段合同判断有效年龄：午休扣除休市交集，同日有效收盘报价沿用至24:00；真实来源时间及诊断墙钟年龄不变。有效年龄超过scheduler配置上限时以retained展示，保留价格及source_time，并报告long_quotes_stale/long_quotes_partial；收到响应不会刷新来源年龄。年龄在本次刷新完成时按最终展示报价计算：请求失败或缺价后沿用的报价也须检查，被拒绝的较旧响应不能给较新的保留报价误加超龄标记。非交易日预览仍按PreviewContext核验前一交易日最后收盘报价，不把合法的历史预览当成实时超龄。

Long 本轮请求失败或缺码时，即使旧价尚未超龄，也按股标记 `retained` 或 `missing`。失败批只累计一次 `fetch_failure_count`，部分缺失报告 `long_quotes_partial`，整批失败另报 `long_quote_unavailable`，超龄另报 `long_quotes_stale`。恢复完整报价后清除本轮降级提示，保留累计次数。Long 的采集状态不影响短线资格。

本地评分沿同一资格和算术owner分别计量candidate_preparation_and_qualification、board_reference_build、candidate_policy_and_ranking及local_component_scoring，统一放入LOCAL_SCORE阶段的operation_durations。板内参考构建只使用完整合格总体，后续策略投影及排名使用与它绑定的不可变资格输入；计量不进入正式冻结身份，也不表示新增缓存或优化已启用。

收盘结算先只读核验当日已保存基准的标量、canonical bytes和hash；有效时直接复用，缺失才获取收盘市场输入。按日及按区间读取共用同一解析/核验实现，非法字段类型、非有限数值或内容冲突均归settlement_evidence_conflict，不重写原记录。等待预载、市场不可用及收益未完整分别保留settlement_inputs_pending、settlement_market_data_unavailable和settlement_outcomes_incomplete；调度端只接受这些有限代码，未知原因归settlement_unavailable，并允许后续重试。

页面分开显示当前已发布结果与正在执行轮次。执行中不能清空上一轮。每层显示状态、输入数、通过数、业务淘汰数、待资料数、耗时、首个阻断和中文原因；未开始显示“未开始”，不能用0毫秒冒充完成。过滤计数来自后端，不由前端相减猜测。

页头优先取当前可见行中最新一笔有效报价的来源与时点，逐秒更新该笔报价的年龄。Long 和历史视图缺少来源证据时留空，不借用短线时点或发布时间。Long 的状态、当前快照、表格和详情须区分保留价与新报价。短线整批 GET 等待期间若 SSE 已写入同日新榜，迟到的未就绪结果只触发确认，不清除新榜或对应缓存。新交易日仍可显示未就绪。

历史目录只有完全不传年月时才查询最近日期。年月缺项、空值、重复或越界均返回 400。月份登记先核对公历年和月范围，非法值不登记。月份目录或逐日冻结读失败时，后台保留该月上次完整集合与本次未完成位置，按配置的刷新间隔重试，其他月份继续读取。历史页手动重试从确认缺榜转为读取中后，恢复所选日期的轮询。

**怎样读冻结历史。** 达标按[正式结算](c_评分设计.md#db-outcomes)的原精度判定。未命中时，若两位小数会把涨幅显示成门槛，展开到四位，仍分辨不出时明确写“低于”门槛。D25 只对四期均值作达标判断，逐期值和盘中参考不代替结算。详情分开展示下行保护和最终动作。保护触发后，低于本地观察线或风险否决的股票仍显示回避。

### 8.2 接口

| 当前接口 | 内容 | 约束 |
| --- | --- | --- |
| `/` | 桌面页面 | 本地使用 |
| `/api/freezes/current` | 全部启用档位双策略批次 | 在同一锁内捕获不可变引用，再投影 |
| `/api/freezes/<strategy>/current` | 单个只读视图 | 不拼接成新批次 |
| `GET /api/freezes/<strategy>/outcomes?profile=v2` | 最近 31 个正式冻结日的荐股效果 | 仅 Tomorrow、D25。按原始目标分组，统计未备好或读取失败返回 503。禁止缓存 |
| `/api/freezes/<strategy>/history?date=YYYY-MM-DD` | 精确日期正式历史 | HTTP 不直接读库。可选 `include_summary` 只接受一次 0 或 1。省略或为 1 时附跨日统计，为 0 时不查统计，`outcome_summaries` 为空数组，逐席结算照常读取 |
| `/api/freezes/<strategy>/dates?year=YYYY&month=MM` | 指定年月的正式日期目录；不传年月时返回最近日期，读取失败返回服务暂不可用 | HTTP只读查询；年月必须同时提供；Long 无历史，日期为空 |
| `/api/research/boards/<strategy>` | 当前策略 V6、V9 和全局 V8 的状态、日期及可用席位 | 只接受 tomorrow、d25，无查询参数。只读内存，禁止缓存，未就绪返回原因 |
| `GET /api/company/<code>/documents` | 查询股票已发布的公告凭据，可选 profile，用重复的 evidence_id 传入 1–32 个凭据 | 返回凭据标识、标题、链接、披露时间及正文核验状态。查询参数非法返回 400，资料通道不可用返回 503 |
| `PUT /api/freezes/history/watches/<viewer>`、同路径 `DELETE` | 登记或释放本标签页要查看的历史月份 | PUT 的 months 至多两个去重月份，HTTP 只登记需求，后台负责行情采集。租期和状态码见第8.1节 |
| `/api/status` | 内存状态和诊断摘要 | 所选档位的 Tomorrow 和 D25 一起捕获快照再投影，Long 仍独立读取。不读库、文件或网络 |
| `/api/events` | 有界 SSE 事件 | 短线整批事件、Long 独立事件 |

`profile` 只允许一个已启动的 v1/v2/v3/v5，`strategy` 只允许 tomorrow/d25/long。内部模型与完整供应商载荷不得直接序列化，adapter 用公开白名单。

**历史接口中的跨日统计。** `date` 定位单日原榜。默认附带的 `outcome_summaries` 从查询时该档、该策略最近 31 个正式冻结日按目标分组。`freeze_dates` 由近到远列出该组实际覆盖的冻结日，含尚未结算和没有该层席位的日期，可能晚于所查日期。相同目标可跨模型和历史共享身份，不能用于证明当时可见的胜率或某一模型的收益。

有目标的统计用 `hit_count`、`complete_count` 核已结命中。`selected` 含全部入选席位，`recommend` 仅含其中可执行席位，两组不能相加。没有净超额结算时，`positive_count` 和 `average_net_excess_pct` 均为 `null`。无目标的历史净超额分组仍返回实际正数计数，零次与未计算应分别处理。Web 查看单日时请求 `include_summary=0`。

**荐股效果分析。** 在 Tomorrow、D25 展开面板后，按所选档位只读后台已汇总的正式目标结果，每 30 秒刷新。切档、切策略或隐藏页面时取消旧请求，收起或切到 Long 时停止。发现未知目标或目标与策略不符时，整窗统计返回 503。单日历史保留原榜与原始身份，标明结算不可用。每个有效的原始目标分别展示全部入选和可执行子集。`settled_dates` 列出至少一席已结的冻结日。`hit_rate_pct` 按已结席位算，`pending_count` 不进入分母。下跌率、大跌率、均值及最差涨幅只看有可比价格的已结席位，按席等权，恰好跌 5% 计入大跌。确认停牌且无价的已结席位计入 `unpriced_count`。无分母时留空。这里不合入[补冻预测诊断](c_评分设计.md#fallback-predictions)，也不计算交易成本。

日期目录的`year`与`month`必须成对且取值有效；月查询只返回该评分档位、策略和自然月下已提交的冻结日期。普通无年月调用保留最近31条结果供现有调用方使用，Web日历使用月查询遍历更早历史；日期缺席表示当前冻结库没有对应记录，不会触发补算或写入。

Tomorrow 和 D25 的 `dates`、`history` 也接受 `profile=v6`、`profile=v8` 或 `profile=v9`。同一份 V8 冻结分别按两种目标展示，V6、V9 按策略取榜。研究榜使用独立冻结身份，跨日汇总为空，当前榜继续通过 `/api/research/boards/<strategy>` 返回。

`/api/status` 的 `scheduler.recommendation_round` 展示进行中的荐股轮，空闲时展示最近结束轮。`scheduler.last_finished_recommendation_round` 单独保留本次服务启动以来最近一个完成清理的轮次，第一轮结束前为 `null`。两者在同一轮次锁下读取，字段相同。监控可按 `sequence` 去重，从结束轮读取最终 `outcome`、总耗时 `elapsed_ms` 和撤销后的清理耗时 `cleanup_ms`。

`/api/status`的`market_data.sources.company_evidence.last_error_code`只公开有限的预载状态和已知读取异常类别；未知原因归`company_snapshot_unavailable`，无错误为null，不公开原始错误文本。planned_count/error_count统计已采用资料，预载完全失败时也可能同时为0，须结合错误码、loaded_identity及覆盖判断，不能仅据0错误签加载成功。

公司资料仍由用户手动运行 `./run.sh sync company` 下载，服务在启动时采用已发布资料。状态接口复用按采用资料、上海日期及所需覆盖交易日计算的覆盖摘要。后台发布观察时会刷新摘要，跨日首次查询也可从内存计算。磁盘身份变化和观察失败直接反映在状态里。

全市场报价的`market_data.sources.tencent_market.last_error_code`和`market_data.sources.sina.last_error_code`分别记录各来源最近失败的稳定分类。没有有效行情快照时仍可读取该分类，来源再次成功后省略字段。仅跳过备用源不会产生新失败，也不清除其已有错误。公开响应不含供应商原文、请求参数或原始异常。

公司库读取失败时打印错误，服务和只读Web继续启动，相关资料资格按缺失处理。读取因果链中的已知SQLite结构、必需记录和完整性失败分别保留有限错误码；旧结构仍明确拒绝，普通日志给出公司资料备份及隔离重下的处理范围，结构不兼容的详细安全栈转入DEBUG。总健康同时反映公司预载、排除事实完整性、参考／历史加载，以及历史／参考／公司／模型四类发布观察失败，页面异常详情和既有Web健康工具消费同一降级原因。模型只统计当前档位且owned的Tomorrow／D25，按档位和策略去重；其它档位失败仍逐行可见。恢复仅解除对应原因，其它异常保留，最近有效身份和快照不变，状态读取不执行I/O。公司资料真实恢复和活动库替换仍须按下载授权边界处理。

`/api/status`按原层级公开`market_data.published_history_observation_failure`、`market_data.reference_publication.publication_observation_failure`、`market_data.sources.company_evidence.publication_observation_failure`和`scoring_profile.maintenance[].publication_observation_failure`。仅接受对应来源已定义的有界ASCII异常类别码或发布不可用码，成功为null；不公开原始异常文本、路径或对象。该投影不改变已加载资料／模型、restart_required及评分行为。

`/api/status` 的 `market_data.reference_publication.calendar` 只读启动时实际采用的日历，与 `loaded_identity` 同时取值。尚未加载时省略。按上海当天，休市时取日历中的下一交易日为 `signal_date`。同时给出末日 `through`、信号日之后的交易日数 `remaining_sessions` 和两策略的完整预测日期 `tomorrow_dates`、`d25_dates`。缺整窗时对应数组为空。日历过期、检查时刻异常或当天超出覆盖时，状态为 `unavailable`，信号日和剩余日数为空。

信号日后至少还有 10 个交易日时为 `ready`。剩 5–9 日时为 `expiring`，给出最后 5 个仍能排齐 D25 日期的信号日预警。剩 1–4 日时为 `d25_incomplete`，剩 0 日时为 `windows_incomplete`。Tomorrow、D25 当前页在发布状态旁显示预警或缺口，保留原冻结状态。历史页与 Long 不显示。预警不改变评分、调度和冻结。磁盘更新只提示重启，重启后核对采用身份和日期。

模型计算继续由原计算锁串行保护；状态读取仅获取最近一次完整的不可变计算快照，不等待正在进行的预测。快照在计算完成或已处理的deadline终态一次性发布，未处理异常或取消保留上一份完整快照；状态接口不触发模型计算。

独立V1同样使用短锁读取完整状态，计算退出后发布原有尝试计数（含异常、取消和deadline）。调度器在主锁外读取其它owner状态，在主锁内共同捕获自己的计数、问题和日历；公司资料在锁内捕获不可变epoch及同批发布元数据，锁外按真实时刻资格投影和聚合，不新增时效缓存。

全局轮次采集超时只在后续完整本地批次被原子接收后标记恢复，累计失败次数仍保留；单策略独立发布、hybrid更新及无关错误各按原身份处理，不能借局部成功清除全局超时或其它未解决问题。

观察面板的全局异常汇总同时显示当前所选档位的活动运行异常和所看快照记录的质量提示，分别列出数量和原始代码。已归属具体阶段的运行异常也在汇总中可见，同一运行异常的重复发生次数列在该条详情。收盘补算、正式收盘价和仅本地评分作为快照生成方式单列，汇总计数只包含前两组。

当前榜和历史榜 GET、状态接口的策略摘要以 `degraded_reasons` 保留快照原始标记，`read_reasons` 单列首榜未就绪、缺榜、历史报价、日线、结算和汇总的即时读取状态。读取状态变化时更新历史 ETag，恢复后清除对应状态，不改变原始发布时间和冻结身份。SSE 整榜替换同时替换快照标记、统计并清空上一榜的读取状态。通知、观察面板和详情按同一规则区分质量、生成方式及读取状态。单股结论只引用该股证据，不能将全榜提示归到每一席。

没有旧榜时，已提交的本轮评分失败也有 `projection_version`。页面漏收推送后通过状态轮询补读首败、原因变化和恢复。未发布草稿不进入状态身份。当前榜 GET、状态和 SSE 整榜替换按同一规则补充缺失的展示行业，使用同批初始报价身份，空榜也保留有效的报价批次。重放旧事件不借用后续报价。当前和历史已冻结空榜按 `freeze_kind` 区分正式冻结与收盘补算，显示当榜留存的空榜原因，缺榜仍提示未就绪。请求中重复给出 `profile` 时，在读取或订阅前返回 400。

评分榜 GET 和 SSE 的 `filter_reason_counts` 是全量评估的过滤记录统计。`quality_counts` 取自该榜选席诊断，保留定向有特征的股数、各项限制的命中股数、历史实际核验与合格股数、历史和模型输入缺口。板块明细统计低于可靠度要求的股票、受样本或时效限制的股票及各缺失因子，因子之间可重叠。适用尾盘因子时另列定向已核数和缺项数。缺少当批证据时显示未知，禁止用当前轮次补填，历史记录不回写。

当前观察面板另列 `/api/status` 的 `market_data`。公司资料按核对时间显示已读、带来源问题、财务、公告、质押、解禁四项已知数、年度风险完整数及 D25 财报评分观测数。已知包含已确认风险。历史页面不混入实时来源摘要，诊断不触发补采。

`market_data.intraday_tail_round` 记录最近完成的共享分时采集，没有记录时为 `null`。按板块和总计列出计划股数，分别核对“发出＋复用＋未派发”和“序列完整＋不完整＋无数据”。发出按实际调用供应商分钟客户端的股票计数。已发出但失败的股票可能保留旧数据，超龄股票可能仍有完整序列，两项都不能再加到计划数中。公开核对时刻、完成时刻、最新有效来源时刻及限定的错误类别，不公开原始异常。

`/api/status` 的 `recent_errors[].task` 只返回调度任务名，无对应任务时为 `null`。不同任务即使错误码相同也分别列出，重复的降级原因不再计入。状态读取失败持续显示到本档状态读取成功或切换档位。刷新榜单只更新快照提示，切档立即清除上一档的诊断。

收盘报价任务成功重建同日全市场特征后，调度器将当日收盘刷新故障和盘中全市场特征计算取消标记为已恢复，保留次数与恢复时刻。盘中任务迟到的取消回报也按此处理。仅读回已有冻结或完成结算不能证明特征已重建。

未发布正式结果时，`/current`可用观察draft的版本作为ETag/projection_version，`/status`仍不公开该draft身份。健康工具只对双方明确not_ready、无正式freeze且符合观察draft合同的情况免比较这项版本；日期、覆盖和正式结果身份差异仍报告，不通过公开draft到status消除误报。

历史视图的ETag除冻结与报价投影身份外，还包含收益汇总的全部公开字段及汇总读取的降级状态。冻结和报价未变时，结算汇总更新、读取失败或恢复也须使条件请求重新获得200及当前投影；投影未变才返回304，不改写正式冻结记录。

Tomorrow/D25 × V1/V2/V3/V5 八个组合各自保留最多六席。API、SSE、页面及冻结读取使用已固定的代码和排名，推荐、关注、回避及复核结论随股票展示。选席前均检查输入、模型和板限，D25 不使用预测收益过滤。Long 完整名单独立更新。[选席要求 R07、R08](h_需求文档.md#2-荐股需求)

### 8.3 一次替换与恢复

```mermaid
flowchart TD
    P[用户切换短线档位] --> S[重置游标，递增请求序号，按新档位重连 SSE]
    S --> D[读取状态，核对所选策略及日期]
    D -->|当前榜| H[HTTP 读取完整当前批次]
    D -->|历史日期| F[读取该日正式冻结，缺记录时提示]
    B[当前连接收到 batch 事件] --> G{批次完整且无组合失败标记}
    G -->|是| V[逐组合核对交易日、冻结身份和发布序号]
    G -->|否| H
    E[当前榜断线重连或游标失效] --> H
    H --> V
    V --> C[忽略过旧结果，一次更新可采用的当前榜缓存]
    C -->|所选档位与策略仍在当前视图| W[更新可见榜单]
    F -->|选择和日期仍匹配| W
```

事件丢失、队列溢出、重连时重新读取完整批次；迟到响应不能覆盖较新事件。名单、分数、报价、原因和诊断同批替换；连接状态、来源年龄、错误提示可以单独更新。桌面验收用稳定版 Chrome、Edge 或 Firefox，检查可读性、操作和数据一致性，不定死分辨率。

看板逐档、逐策略核对 HTTP 与 SSE 的交易日、正式冻结身份和发布序号，再一次更新本批可采用的结果。同日首份正式冻结优先，同序号重播保留已有降级原因及报价更新。当前批次返回未就绪又遇到盘中草稿重播时，合并为一次 HTTP 复核。非交易日预览跨进程按预览运行身份与生成时间判新旧。

真实页面检测使用统一入口的`recommendation/web/browser-live`，访问已运行服务，选择可用Chrome/Chromium或Firefox/geckodriver，并在报告注明实际浏览器；不启动模拟服务。检测自身的浏览器资源由会话及统一工具进程组有界回收。页面/API一致、SSE已连接与短线结果ready分项判断，空结果一致不能签荐股成功。

SSE 优先读取 `Last-Event-ID`，缺省时取 `cursor` 查询参数。游标可省略，提供时只接受 1 至 19 位 ASCII 数字，范围为 0 至 9223372036854775807。非法输入在订阅前返回 400。

慢SSE客户端不得阻塞发布。HEAD不占用订阅名额，响应关闭和迭代结束均幂等释放订阅。当前HTTP投影与SSE替换事件携带同一正式计算发布序号`publication_sequence`，同日旧发布不得回退较新缓存，完整批次验证后一次替换；进程重启沿持久发布序号核对，事件游标仍只属于当前事件流。游标超前、过期、不连续或身份不匹配时重同步；策略/日期切换后，迟到结果不能覆盖当前页。队列容量由 delivery 配置，心跳与关闭预算由 scheduler 配置。

队列淘汰会释放订阅名额，已阻塞的网络写入另行回收。服务入口只对 GET 的 `text/event-stream` 响应限制单次套接字写入等待，取调度配置的发布心跳间隔和关闭预算中较短者，默认 15 秒。超时按断开处理，客户端重连按游标回放或重同步。等待下一条事件不占用写入期限。普通 JSON、HEAD 与事件流总寿命不受该期限限制。

## 9. 工具脚本全面重整：按业务和功能划分，只留一个接口

检查、生成和显式维护通过唯一公开入口 `scripts/tools.py` 选择。实施及验证见g原阶段338。

### 9.1 先清点现有脚本和调用者

扩展或清理时核实际功能、读写／联网副作用、输入输出和全部消费者，覆盖Makefile、README、测试、子进程及启用的skill。历史路径及处置见[工具清点](../scripts/README.md#全量文件去留与消费者清点)，旧方案见 `git show 32ba049e:docs/b_系统设计.md`。

### 9.2 一个入口，按三层参数选择功能

公开入口使用 `.venv/bin/python3 scripts/tools.py 业务 模块 动作 [选项]`。单用 `--list` 列出所有组合，业务或模块后加 `--list` 可以缩小范围。动作后加 `--help` 查看参数。内部 worker 参数仍用 `--` 分隔。

```text
recommendation pipeline latency
recommendation assets consistency
recommendation web company-ledger
recommendation web shutdown
download company coverage
training resources memory
infra disk profile
engineering packaging install
```

可执行的组合及副作用以[工具目录](../scripts/core/catalog.py)为准。无参数只显示帮助，执行时必须选全业务、模块和动作。根帮助只展示公共选项，选中动作后才加载对应的参数模块。内部 worker 仅由同一入口在隔离子进程调用。普通产品 CLI 由产品实现维护。

公司逐股字段检查使用 `download company field-coverage`。公司请求节奏和材料键审计使用 `download company coverage` 的互斥选项，输入、外部目录和执行预算见[工具说明](../scripts/README.md)。

`recommendation/web/shutdown`经同一入口在前台观测显式`--pid`、`--birth-ticks`及已有普通日志文件`--shutdown-log`，默认只读；只有显式`--send-sigterm`才向经当前boot/PID/出生时刻复核的pidfd发送一次SIGTERM。调用者每次必须重新核对当前身份；CLI不接收预期boot，不能自动拒绝跨重启的旧参数。观测默认40秒、最多60秒，超时只结束观测，不强杀目标；该动作归工具层，产品HTTP/Web继续只读。

该动作仅支持Linux；当前解释器或内核缺少所需pidfd能力时明确报告unsupported，不自动更换解释器或退回PID信号。报告分别保留发送、Python处理器、业务返回与pidfd退出观测时间，缺失或冲突不签完整时轴；pidfd就绪是退出观测而非精确内核退出时刻。外部PID模式的目标退出码仍未知，`runtime_shutdown_acceptance`保持false。

显式`--launch-run --runtime-config <独立配置> --send-sigterm`沿原run.sh创建自有真实服务，在物理行情请求、真实模型推理或发布操作未完成时发信号。原ProcessFamily保留子进程身份直至组清理完成，非回收waitid取得真实退出码；清理前核存活组员，已有正式冻结记录按唯一reader复核完整字节摘要。外部信号到pidfd退出≤30秒、正常SIGTERM退出143、完整资源报告且未forced、组内无存活进程、既有记录不变并捕获真实繁忙证据时，才签该场景通过。失败后的自有资源回收不能转成成功；仅serving、夹具或缺真实忙碌证据不签繁忙专项。新runtime／推荐输出与活动正式资料隔离，不改模型、历史或原冻结。`frozen`触发等本次启用档位双头均正式就绪，再核八条原记录及缺头补齐，单独报告冻结恢复验收。具体参数见[scripts说明](../scripts/README.md)；非交易日preview与交易日live仍分别记录。

模型头状态增加`prediction_inflight_count`：只在实际调用预测器的区间计数，异常／取消也在finally归零，标准头并发批次逐个计数，V1独立沿相同语义；HTTP按白名单公开。其余计算计数和耗时继续读取最近完整快照，状态读取不等待模型锁，也不把过去完成的预测次数当作当前在途证据。

报价来源的`physical_fetch_inflight_count`同样只覆盖实际fetcher执行区间，任何退出均在finally释放。计划数包含缓存查询、合并等待等路径，不能以计划数减成功／失败数推断物理请求在途；采集繁忙触发必须读取实际计数。

交易会话仍在发布guard内校验并串行保护世代／日期，状态投影则在capture完成时以短锁发布完整不可变快照。Web与诊断读取该快照，不等待guard内的冻结持久化；只读状态不推动时钟、不改变发布准入，写库失败或等待期间仍能观察真实publication_io在途。

公共报告参数为`--report`及`--report-format`，默认标准输出，保存时只能使用显式仓库外路径的新文件；解析时拒绝已有文件、目录和链接，最终独占创建，不能覆盖配置、输入或旧报告。业务原有`--output`保留其工件含义，不作为公共报告别名。公共报告必须与原生工件文件、维护source/target/backup及skills工件目录分离；相同路径及双向祖先重叠都在执行前拒绝。业务参数先由所属解析器转换为不可变类型，不再有包含所有业务字段的全局Options对象。

只运行明确选中的动作。真实网络、浏览器、性能探测、训练样本/隔离数据构建、安装验证及维护等必须显式选择，并沿用各自授权和隔离围栏；格式检查、自动格式化、改名和破坏性迁移不能被普通检查或聚合命令间接触发，仍遵守用户授权限制。

### 9.3 内部按业务和功能分目录

业务目录与中立公共能力直接位于`scripts/`下，不再放在`checks/`之内；不为目录整齐制造空模块或转发层。

```text
scripts/
  tools.py                    唯一公开工具入口
  core/                       中立选择、执行、报告及公共类型
  recommendation/
    pipeline/                 荐股链路、就绪与性能
    web/                      只读Web、浏览器、公司账本展示与显式关闭观测
    long/                     长期观察准入
    assets/                   荐股静态资源检查与生成
  download/
    history/                  历史、来源、发布、恢复、布局对照与分区重排
    market/                   市场来源与短窗检查
    company/                  字段、目录、正文、OCR、续传和发布
  training/                   历史输入、样本、模型、资源和性能
  infra/
    disk/                     介质和SQLite策略检查
    database/                 隔离数据库基线
  engineering/
    quality/                  架构、命名与显式格式/改名
    packaging/                隔离安装验证
    skills/                   显式skill评测
```

入口只选功能，不包含业务实现；各业务持有自己的解析器、不可变输入、校验和命令构造，不启动未选择的动作。`core`不导入业务选项或参数默认值，通用执行器不依赖业务目录；仅在选择后按catalog加载所属处理器。业务与功能的对应关系只声明一次，不能又在JSON又在代码维护两套名单。公共报告和执行上限共用，业务规则仍由实际业务拥有，工具代码不复制评分或下载规则。

### 9.4 删除无用功能，并一次切换调用者

把重复检查、旧业务/旧schema专用检查、已结束且没有后续用途的临时探针、失效参数及重复报告列成删除清单。仍承担有效研究或故障验证的检查保留；同类检查合并到同一实现，禁止同一项业务事实有两套检查结论。

同一批次完成内部模块、唯一入口、Makefile、README、诊断文档、测试和子进程调用切换，再删除旧脚本路径与别名。不能留“旧脚本转发新脚本”的兼容壳，也不能漏掉通过命令字符串调用的消费者。无用测试随废弃功能删除，关键故障和公开参数回归保留。

### 9.5 先测检测开销，再证明重整结果

先量实际仍需保留的检查：启动/导入、参数解析、重复读取、报告生成、子进程和总耗时；只对有热点证据的路径做性能改造。同数据、同功能、同输出语义对照，不能以少运行必要检查来宣称变快。

验收必须证明：只剩一个公开检测入口；每项保留功能有唯一实现；无旧路径/参数/文档/测试残留；选择一个检查不会执行其它检查；错误、超时、取消、跳过和合法空分别报告；退出码和中文/JSON结果一致。未授权格式脚本及其触发用例排除在本次自动验证之外；测试基础设施受影响时按实际范围补相应功能回归，不用运行禁止脚本凑门禁。

负责人：A负责入口、公共执行/报告及工程与荐股工具，B负责下载工具，C负责训练工具。具体文件、交接和本次实施状态以g中的原P61工作包及阶段338为准，功能迁移不代表实际运行、性能或发布已验收。

## 10. 性能与交付证据

### 10.1 证据身份与性能归属

每项实测报告固定代码、配置、数据、模型身份，实际 CPU/内存/介质，负载、缓存状态、重复次数、输出一致性和失败恢复。HDD 与 SSD 分别固定门槛；未有实机证据不能跨介质外推。

CodexC唯一后台对冻结版本在空闲或独立机器实测。A/B/C交付合法输入、诊断与功能证据。争用时C只延后、暂停或作废自身轮次；性能证据决定候选采用，正确性改动独立交付。按实际介质取证，机器范围及原P队列以[g第4.5节](g_施工进度.md#45-codexc后台承接原d全部性能实测)为准。

当前 `performance.json` 中分别有 HDD/SSD 门槛和证据状态，但配置中的 `validated` 不是本轮重新验收。旧5秒局部预算、来源年龄、180秒整轮 deadline 的对象不同，必须在测量报告中逐项对应，不能混成一个通过指标。

第一项荐股公共因子优化提供显式离线候选`raw_factor_reuse`，入口及参数见[scripts说明](../scripts/README.md)。现有基础因子、横截面缓存继续唯一拥有其算术；候选只在既有连续回放中缓存原`FeatureBuilder._raw_features`结果，不缓存整份快照，不修改生产组合根或默认实现。缓存身份包含完整报价、原始日线、历史摘要、模型horizons、基础配置、交易日和schema；返回副本供本次公司/风险/证据/分钟及模型专属组装处理。候选与基础缓存共用既有特征组容量/字节预算及停止生命周期，预算拒写仍返回本次计算结果；非有限输入继续交原实现计算并保留其异常，不缓存失败或取消。报告区分基础与候选原计算次数、原函数调用、特征组全部逻辑字节和实际RSS。只有功能等价及C后台完整同输入性能对照均通过后，才交原业务owner考虑原子采用并复测；这不自动授权生产切换，不能把计算次数减少直接称为提速。

### 10.2 按风险选择门禁

| 改动 | 必须形成的检查结果 |
| --- | --- |
| Markdown、注释、非运行元数据 | 完整diff、链接及`git diff --check`；仅在确有必要时选择现有文档合同 |
| Python逻辑 | 受影响Ruff及按风险选择的定向回归 |
| 公共类型或复杂边界 | 再加受影响mypy，不以Any、ignore或局部跳过掩盖消费者问题 |
| 测试基础设施或全仓测试调整 | 完整功能回归，显式排除未授权格式及无关脚本的触发用例 |
| 正式发布候选 | 完整lint、Long资源一致性、工程债务门、功能、类型、构建、仓库外wheel安装及下列真实专项分别有完整结果；格式门须明确授权，未执行就保留欠项，性能、平台和绝对预算单列 |

测试按 `tests/<业务或边界>/<功能>/<测试类型>/` 归组。优先按受影响的功能选择路径，目录和标记见[测试说明](../tests/README.md)。

| 验证范围 | 入口 | 覆盖边界 |
| --- | --- | --- |
| 单项功能 | 如 `.venv/bin/python3 -m pytest tests/web/dashboard -m js` | 只选看板 JavaScript 用例，需 Node |
| 快速回归 | `make test` 或 `make test-fast` | 排除 `slow` |
| 业务回归 | `make test-history`、`make test-train`、`make test-recommendation` | 分别覆盖下载、训练、荐股及其 HTTP 和 Web 边界，包含各自慢用例 |
| 跨业务回归 | `make test-full` | 包含慢用例，默认仍排除 `format_tools` |

`PYTEST_WORKERS` 控制并行进程数。`make lint` 包含 Long 资产一致性、Ruff 和工程债务检查。运行前核对 Make 依赖、收集钩子和实际调用范围，包括 `make type-check` 和 `make package`。格式检查、自动格式化和无关脚本须获用户明确授权，包括 `make format-check` 和 `--run-format-tools` 涉及的用例。含未授权项的入口须拆开，无法拆分则跳过并记录未执行范围，不宣称完整发布门禁通过。

测试只读种子先关闭，写入或损坏场景复制独立文件，禁止共享可变SQLite连接或硬链接。mock、fixture、真实供应商、全市场、收益和发布是不同证据范围；失败、中断、缺XML及旧进程结果不得写成通过。

### 10.3 发布专项

| 专项 | 必须核验的边界 |
| --- | --- |
| 架构和业务 | 三业务依赖、CreateApp无副作用、只读HTTP/Web、评分与结构化veto分离、共享输入和四档双策略完整发布 |
| V5启动和降级 | 核默认三档、`./run.sh train v5` 单独执行及混选拒绝、`./run.sh v5` 显式启动及 PowerShell 同义入口；V5独立TCN从同一已发布历史读取有界窗口，不借V3模型或新增下载源。序列在裁剪最近20根预读前生成并计入共享缓存；Torch仅V5按需加载，V1/V2/V3不加载。V5缺依赖或工件关闭其新决策准入，保留只读Web及合法旧投影，整批发布继续遵守共同屏障 |
| 乱序和恢复 | 来源乱序、超时、取消、迟到、慢客户端、SSE游标、15:00 first-wins及摘要恢复；旧正式记录不可改写 |
| 安装包 | 仓库外安装wheel，核console scripts、资源、包内各平台维护模板及`pip check`，不能只凭仓库内可导入签安装通过 |
| 桌面 | 使用当前稳定版Chrome、Edge或Firefox，实际渲染、交互、模型身份、同轮诊断、历史及Long一致且可读，不强制固定分辨率 |
| 性能和资源 | 固定源码、配置、模型、输入及环境。离线fixture禁外网，DeepSeek用固定响应。分别测量延迟、512 MiB共享逻辑缓存、3 GiB进程RSS和完整轮次。100 tick增长用于观察。 |
| 生产权限和研究 | V1/V5人工生产授权、模型可加载、质量和收益各自取证；旧Shadow保持原身份。收益门及一次留出只由c第15.5节定义，本章不授权打开真实留出 |

DeepSeek联合改造暂缓。其每日168次物理请求、失败及重试计数、独立原子预算桶仍是现行合同；启用状态和未覆盖联合场景明确记录，不以本地链通过补签。相关回归使用固定时钟和隔离目录，不消耗真实额度。

### 10.4 五时段矩阵

| 场景 | 必须验证 |
| --- | --- |
| 上午热运行 | 四档双策略同一输入批次、一次完整发布；Long按现有频率独立更新 |
| 午间热运行或冷启动 | 统一180秒整轮，完成或回收后重采；失败保留上一完整批 |
| 15:00边界 | 最新合法决策、first-wins；迟到不能修改正式记录，冻结不被当前轮等待阻塞 |
| 15:00后热运行 | 正式批次的名单、分数、动作及报价固定；Long独立更新 |
| 正式记录命中或收盘恢复 | 精确同日恢复，缺记录才合法close_fallback，不跨日替代；fallback不能代签正常scheduled轮 |

### 10.5 整链、停止与存储恢复

1. 固定实际启用档位、源码、配置、模型、发布输入窗口、进程及出生身份，用新进程验收。缺资料或模型明确原因，不在荐股中补下载或训练，不停止其它终端任务。
2. 从页面反查API/SSE，再对齐报价、输入就绪、动态过滤、公共特征、模型/评分、本地发布及渲染的策略、交易日、轮次和身份。排查过期报价、full_market超时、排队争用、paired_input_epoch_mismatch、ready后未发布及旧页面覆盖。
3. 连续取得至少5个真实盘中不同且八组均新鲜的轮次。四档双策略一次发布。另验共享输入失败时保留上一完整批，以及单组失败时原子发布健康组合与失败状态。验证179秒完成和180秒到期拒绝，阶段间不重置总预算。本轮回收完成前下一轮采集不增长，超时、取消、会话变化及停止均不得遗留占用。
4. API、SSE和实际桌面的策略、决策身份、数量、发布时间和来源年龄一致；空结果区分业务淘汰、资料待补和执行失败，并核首个阻断原因。固定六席后的动作或风险状态不得隐藏、删除或递补已保留股票；Long不评分、不排名、不冻结。
5. 同次记录排队、采集、准备、评分、发布及整轮耗时，取消清理和浏览器绘制单列。正常盘中采集到发布零连接、零SQL；启动、后台批写、历史和冻结另计。100 tick内存观察不能代替完整五轮。
6. 覆盖来源失败保留有效批次、SSE重连/轮询、Long独立、真实繁忙状态正常退出≤30秒，及批写队列排空或明确未完成项；工具发信号或局部fixture不能代签真实服务退出。
7. 存储恢复覆盖首次构建、同日/次日重跑、取消、部分提交、重启复用、当前结构不兼容拒读、参考冲突、raw/qfq单侧缺失、未发布修订隔离、冻结同内容幂等/异内容拒绝、损坏隔离和旧SSE游标resync。只接受当前实际结构，不补列、迁移、忽略编号或静默清空；恢复不得改写旧快照、模型或冻结记录。
8. DeepSeek的168上限并发、预留后崩溃、跨日迟到和状态丢失继续保留为隔离回归合同，按实际改动及授权选择，不把暂缓联合验证补签为完成。

诊断扩展唯一`scripts/tools.py`入口及所属模块。盘中或平台条件不足时保留具体未验项，不用预览、HTTP 200、合成输入或历史证据替代真实五轮；缺平台不阻塞Linux HDD正确性切片交付。任一适用绝对预算红项仍阻断发布，不能用其它阶段余量抵消。检查通过只形成候选，发布、PR/合并/tag、活动资料切换、删除和数据库重建仍需对应具体授权。

本章承接迁移前系统设计第13章中未被用户替代的门禁，历史原文可用`git show 23624ca0:docs/b_系统设计.md`溯源；执行本章无需再从历史正文拼接清单。实际改动、结果和未完成项只记g。
