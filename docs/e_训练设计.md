# 训练设计

**训练范围。** `config/runtime.json` 的 `default_training_profiles` 默认为 `v1,v2,v3`。只有显式执行 `./run.sh train v5` 才训练 V5，可追加 `tomorrow` 或 `d25`。混选、默认训练配置及独立研究拟合均不允许 V5。只读审计仍可覆盖 V5。

训练的目标是所选档位全部结束的总时间最短，同时保留样本、预测和质量的正确性。先测哪里耗时，再决定共享计算、调整线程或改变存储。减少日期、行业、样本或训练质量不能算工程提速。

本篇只管训练输入、样本、资源和模型工件。收益研究放c第15章，下载和数据库源字段放d；训练独立运行，不下载缺失资料。

八头交接、V5质量和整作业恢复的待验项见[施工进度](g_施工进度.md#44-任务c输入正常训练及工件交接344347)。

### V9 本地量价研究模型

`./run.sh train v9 tomorrow` 和 `./run.sh train v9 d25` 各拟合一套独立的全市场模型。默认训练仍只处理原配置档位。训练仅使用已发布的本地历史，不要求外部预训练权重、资金流或财务字段。

| 策略 | 拟合 | 隔离 | 校准 | 隔离 | 验证 | 含前 60 日和标签到期的最低交易日数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Tomorrow | 250 | 5 | 20 | 5 | 20 | 361 |
| D25 | 500 | 5 | 20 | 5 | 20 | 615 |

每个信号日取此前 60 个交易日和当日的原始开高低收、成交股数、成交额和换手率。构造单日、ATR20 及 3、5、10、20、60 日滚动的 [40 列特征](../src/trader/training/domain/v9.py)，缺失窗口不填补。停牌、量额价格不符和异常波动基准不参与拟合。信号日参考前收与上一日原收差异最多一分。历史缺参考前收时，要求同一发布相邻两日前复权收盘之比与当日原收能交叉核实上一日原收，无法核实则排除。在线必须有明确参考前收。盘中以最新价代收盘，按已过交易分钟估算全天量额与换手，分母至少 15 分钟。收盘只接受全天实值。

同一发布的前复权价格生成标签。Tomorrow 取次日收盘，D25 取第 2 至第 5 个交易日的平均收盘，计算相对信号日的涨幅并减去同日有效样本均值。每个拟合日总权重相同，按日分组训练三套 LightGBM，固定各 80 轮。回归预测相对收益，LambdaRank 按当日收益分档学习顺序，二分类估计从次日至到期期间最低价相对信号收盘下跌至少 1.5 倍或 2.5 倍 ATR20 的概率，两个阈值依次对应 Tomorrow、D25。D25 风险也包括次日。校准段修正回归偏差和风险概率，验证段单列均方根误差、风险 Brier 分数及排序的日均秩相关。

工件位于研究根目录的 `v9/models/<strategy>/model.json`，通过结构、窗口、内容、实现及三项模型检查后原子写入。使用时要求训练截止日早于信号日，模型在信号时已生成，收盘最迟取当日 15:00 前已生成的模型。历史发布也必须当时可见。来源不符或晚到不倒推历史。验证段为日线代理，成本后收益和独立样本仍按[评分设计](c_评分设计.md)核验。

## 1. 输入固定，双头独立

![训练流程。两策略共用价格快照，Tomorrow 先做诊断再重新拟合，D25 直接发布已验证的达标模型。](diagrams/training.svg)

正常 `train` 固定一份已发布历史，按选定档位和策略将 `model.json` 与 `metadata.json` 写入 `data/train/<档位>/<策略>/`。Tomorrow 预测下一交易日收盘相对信号日的可比涨幅是否达到本档阈值。`config/selection.json` 当前给四档都设为至少 5%。D25 预测第 2 至第 5 个交易日相对同一信号日的四个累计涨幅，取算术均值后判断是否达标，四档当前均为至少 1%。各档算法和输入见[第2章](#2-四档比较)。

四档按策略各训练一个三分类预测器。样本唯一的标签列是可空的 `target_d25_class`（D25），取值 0 为下跌，1 为非负但未达标，2 为达标。Tomorrow 使用相同类别顺序。比较未舍入的可比涨跌幅，等于阈值归达标，缺少价格依据或次日原始与复权价格方向冲突时保留缺失。次日确认停牌按原结算记未命中，不推断三分类标签。重建训练样本与八组模型，旧冻结保持原身份。

V1、V2、V5 一次推理输出三个 logits。对达标相对其余两类的对数几率和未达标中下跌相对中间类的对数几率分别校准。V3 以 0、1、2 为相关等级，收益权重取 0、1、3，按交易日分组。用同一个原始分及其反向分分别校准上述两个事件。若达标概率为 p，未达标条件下的下跌概率为 q，按顺序输出 `(1−p)q`、`(1−p)(1−q)`、`p`。校准区间必须覆盖三类，验证另报各类 Brier 分数及三分类对数损失。

Tomorrow、D25 的 V1/V2/V3/V5 各自校准。校准期须同时有命中和未命中，且原始分有限。拟合得到有限正斜率时保留系数；遇到负斜率、零斜率或非有限斜率时，分别记录原因，将斜率固定为 1，重求截距，使校准期平均预测概率与实际命中率之差不超过 1e−12。例数不足、输入无效或截距求解失败仍按原门禁处理。工件保存校准方式、原始斜率（非有限值记为空）、最终截距和斜率、校准样本数和命中数、平均预测概率，以及原始分是否全部相同。自然拟合也可能得到斜率 1，校准方式以工件记录为准。[校准计算](../src/trader/training/infra/probability_calibration.py) [校准凭据](../src/trader/training/domain/probability_calibration.py)

训练完成时间用带时区的上海时间记录，复用工件保留原完成时间。各档另有最近一次训练回执，记录完成、复用、失败或取消、结束时间、已知的资料截止日及原因。已完成的档位在后续档位取消时保留自己的回执和结束时间。实际输入尚未打开时，资料截止日记为未知。失败回执可以与上一份仍在使用的模型同时出现。服务启动逐档报告所加载模型的训练完成时间、资料截止日、校准方式和概率验证结果。运行中磁盘已有新模型时，区分磁盘结果与本进程实际采用的模型。[最近训练回执](../src/trader/training/infra/training_attempts.py) [启动报告](../src/trader/recommendation/infra/runtime/startup_readiness.py)

八个组合的拟合与专用特征代码分别归 `training/infra/tomorrow/{v1,v2,v3,v5}` 和 `training/infra/d25/{v1,v2,v3,v5}`。策略级加载与发布分别由 [Tomorrow 概率模型](../src/trader/training/infra/tomorrow/probability_model.py) 和 [D25 概率模型](../src/trader/training/infra/d25/probability_model.py) 负责。[训练实现摘要](../src/trader/training/infra/implementation_identity.py) 绑定所选组合及其公共依赖的源码相对路径和内容。移动文件也会改变受影响组合的实现摘要。各组合按自身合同核验，历史研究保留原输入与报告身份。

Tomorrow 的设置摘要只取本档实际使用的窗口、拟合和校准参数。V1 的 Logistic 使用 `l2_penalty`，V3 的 LambdaRank 使用 `lambdarank`。D25 的行业最小行数不影响 Tomorrow 的拟合参数摘要。历史价格投影实现变化时，八个组合都要按新身份核验。

D25 四档的实现摘要覆盖日线供给描述与消费校验。V2、V3、V5 拟合和到期观察共用训练合同，实际拟合参数、计算线程和样本日期参与核对。独立内存诊断的默认上限 2,048 MiB 由[诊断工具](../scripts/training/resources/memory.py)维护，调整上限不影响模型复用。训练内存准入继续读取资源配置。

D25 评分加载在同一发布锁内取得同代 `model.json` 和 `metadata.json`，核验模型实际内容、校准凭据和输入绑定。运行中的发布观察只读取有界元数据，按档位核对 Tomorrow 和 D25 各自的达标目标，保留已加载的预测器。D25 磁盘目标不符时报告 `d25_probability_target_mismatch`，与工件缺失区分。磁盘有新模型时提示重启采用。旧结构工件须重新训练，不补字段或改写历史冻结。

启动维护可在同一次检查内共享 `InspectD25Publication` 读取的发布身份和训练输入绑定。`ReadD25Metadata` 不解码模型权重。服务评分加载和训练复用都要另行验读完整模型。

Tomorrow 的最新成熟信号日取冻结日历上源截止日的前一交易日。四档分别训练诊断和生产模型，两者各有完整的 N 日拟合窗口，V1/V2/V3/V5 默认分别为 250/250/250/30 日。诊断模型按时间依次拟合、校准、评价，V3 另有 20 日早停窗口，以按日分组的 NDCG@6 选择树轮数，各区间留出隔离日。生产模型单独拟合并固定权重，以最近 20 个成熟信号日校准概率。这 20 日的标签用于校准，更早的完整 N 日用于学习权重。工件和训练回执分别记录生产窗口及受评价的诊断模型身份和窗口。生产与诊断的校准凭据各自保存。四档都报告诊断模型在独立验证期的 Brier 分数，并以诊断拟合期命中率为常数计算同批样本的基准 Brier。

Tomorrow V2/V3/V5 的日线诊断按未舍入概率和板限选席，统计席位数、命中数和待结算数。V1 只训练和验证达标概率。日线样本缺少计算本地分所需的证据，无法重现 V1 选席。工件和训练回执的 `hits`、`seats`、`unsettled` 均为 `null`，回执在 `diagnostic.seat_assessment_unavailable_reason` 中注明 `local_score_unavailable`。加载、发布观察和复用时均核对该档席位统计是否适用，不能用概率前六或零席代替缺失的验证结果。

D25 在冻结市场日历上从价格源截止日回退 5 个交易日，得到最近成熟信号日，作为验证末日和 `label_cutoff`。两个策略都可用价格源末日的收盘凭据判定到期标签，缺少历史时由下载流程补齐。

D25 V2/V3/V5 跨价格快照比较修订时，以旧模型实际使用的 `source_cutoff` 为上界，并受两份快照的可用日期限制。修订日 D 的退出价影响 D−5 至 D−2 的四个交易日信号，另按档位追踪 D 起的特征依赖。跨快照到期观察绑定该价格截止日。启动时找不到相同范围的既有观察则显示未知，显式维护后更新，原记录保留。

Tomorrow V5 的 60 步历史序列与荐股共用交易日历、上市区间和停牌对齐规则。信号日与次日标签仍取原始发布行，序列填充不会把缺乏证据的次日收益变成已知结果。

例如价格源截止2026-11-06、相关日期按冻结市场日历正常交易时，Tomorrow最新成熟训练信号为11-05，D25为10-30；11-06价格仍可提供标签观测及最新已完成历史特征。预测按合法信号各自的特征锚点和实时锚点取数，未来目标价格无需先存在。以11-06信号为例，Tomorrow目标是11-09，D25对应第2–5个市场日11-10至11-13；11-09等后续信号须重新按实际市场日历定位，不能沿用该例目标日期。价格截止、成熟训练信号和预测输入分别核对，行业规则切换不改变这些日期或预测公式。

D25 V2/V3/V5 由 `BuildProductionDiagnosticDatePlan` 划分。V2 默认依次为 36 日预热、500 日拟合、5 日隔离、18 日校准、5 日隔离、18 日验证及最后 5 日标签成熟，至少需要 587 个交易日。两段隔离均至少 5 日，校准和验证合计最多 36 日。V3、V5 各保留 20 日校准和 20 日验证。V3 在拟合与校准间另用 20 日早停，相邻分区各隔离 5 日，按全市场同日分组的 NDCG@6 选树轮数。V5 拟合与校准间保留 30 日空档，验证前隔离 5 日。V1 见[第3.6节](#36-v1独立样本)。

V2 和 V5 按行业训练，至少有 20,000 行和 1,250 行有效拟合样本，且每个通过训练门的行业须覆盖三类。覆盖不足的行业跳过并保留诊断。V5 以三分类交叉熵默认拟合 12 轮。在同一次拟合中每 6 轮及末轮分别取权重、校准并在同一验证期统计概率误差及前六席日线代理命中。固定末轮作为候选，验证结果不参与拟合或自动切换。各档校准、验证只计有模型支持的有效标签，另报样本总量、已标注和已评分行数。验证结束后直接发布这套固定权重与校准参数。研究的确认和留出日期保持原身份。

CLI的`train`通过唯一组合根 `bootstrap.ExecuteSelectedTraining`独立启动，只使用本地已发布资料，不补下载。入口、训练诊断及历史消费者的核对见[第9.2节](#92-p61训练检测清单与a交接)；旧基线只作历史定位，交付状态统一见g。

### 1.1 命令进度与诊断

命令取得历史和档位锁后，先检查本次选中的策略与档位所需的源码，在读取历史之前计算本进程的实现摘要。默认先检查明日和 D25 共六个组合，单选只检查所选组合。同一进程再次启动训练也要逐文件确认可以打开读取，已缓存的摘要仍按进程固定。依赖文件缺失或不可读时立即停止，错误标识包含策略和档位。训练期间应使用固定源码和配置，更新实现后用新进程训练。

`./run.sh train`及直接CLI训练的stderr统一为`整体耗时HH:MM:SS | train·档位·策略头·阶段 HH:MM:SS | 状态 | 诊断详情`。环境／配置／存储／资源准备也使用同一前缀。多档位共用命令启动的单调时钟，阶段各自从首次出现计时，切换行业、轮次或批次不重置展示时间。默认stdout不打印完整结果。直接`trader-cli train [档位列表] [tomorrow|d25] --json`显式输出完整JSON结果流。省略策略时检查两个策略，省略档位时检查 V1、V2、V3。Bash `./run.sh train v3 tomorrow`和PowerShell `.\run.ps1 train v3 tomorrow`只检查所选组合的工件并按需训练。D25 使用相同语法。

`trader-cli train [档位列表] --diagnostics /tmp/train-diagnostic.json`将本次各档完整结果及最终汇总写入一个`reports`数组，含完整日期明细及安全异常证据；可与`--json`组合。命令读取配置和启动训练前以排他创建打开新文件，父目录须已存在；已有文件、符号链接或并发创建均拒绝覆盖。成功、失败及正常取消均关闭文件，写入或关闭失败明确报告且退出失败；强制终止或I/O失败可能留下部分文件，不能把文件存在当完成。默认仅报告资料／标签成熟截止、拟合范围、有效／所需天数及至多两个缺失日期示例。

正常合训在回收首个进度线程前逐档核验 D25 到期状态。核验完成后，进度线程回收、维护失败提示、逐档报告写出和执行器关闭共用原关闭期限。收到取消信号时立即开始计时，跳过尚未开始的维护核验，后续清理沿用同一期限。

异常证据在捕获处冻结为具名对象，保留至多8层原因（显式cause优先，其次未抑制context）及每层末16个产品源码位置，投影相对路径、函数、行号、异常类型、单个规范错误标识及OS errno；不输出任意异常文本、绝对路径、局部变量或外部载荷。任务失败保留最后阶段／头／已知行业，拟合转换为blocked、发布后通知／清理、维护和关闭失败分别说明，不能因交付失败改写已发布结果。

合训进入 D25 前若行业资料不可用，终端按档位汇总明日已训练、已复用和失败结果，说明 D25 未开始。仅在资料过期或尚未发布时给出 `./run.sh sync history` 和核实后按原档位单独执行 D25 的命令。不会自动下载或重训，诊断报告与失败退出码保留。

每个运行档位正常每5秒最多输出一条当前阶段，开始、完成、失败、取消、首次行业跳过及真实进入验证立即输出；跳过附原因，同一阶段／头／行业重复通知不重复计数。无新事件的等待心跳每30秒一次；行业切换及普通批次不逐条刷屏，也不重复父阶段等待。各档位共用总起点，短阶段名及固定列按中文显示宽度对齐；等待保留真实计数，只有实际工作量或阶段／行业／轮次／批次推进才重置“未推进”，诊断值或总量上界变化不重置。配置和资源准备只同步报告实际阶段，环境启动脚本保留自有准备反馈，不另建脱离训练关闭scope的观察线程。完成、失败或取消后停止对应心跳，命令沿原有关闭期限回收观察线程，未完成回收显式登记且不报告成功。

Tomorrow 在打开历史、准备模型、构建样本、拟合、校准、验证及发布时报告进度。共享样本组仅向参与该组的档位报告同一实际扫描日和行数。明日验证显示已完成和计划验证行数。模型符合当前合同且可复用时直接报告模型复用。

明日 V5 先按交易日对齐窗口前的历史，只更新后续日期需要的状态，保留停牌、缺失及上市区间的处理规则。终端单列已完成和计划对齐天数、最近日期及累计实读行数。以 800 个交易日、142 天输入窗口为例，先对齐 658 天，再从窗口首日计入本档进度。前置对齐推进会更新等待计时。诊断拟合和最终重拟合分别报告轮次、轮内批次和本轮剩余时间估算。

明日训练首次核验年库时会顺序读取文件。HDD 上同一读取器再次扫描已经核验过的同一年库，且本次连续跨月时，在首月按可用内存和进程组限额扣除预留量后判断能否顺序预读。空间不足或无法核实系统可用内存、进程组余量时跳过。预读按 1 MiB 分块检查取消，每秒复核内存余量，余量耗尽、无法继续核实或用时达到 90 秒即结束预读，继续正常的 SQLite 查询。取消请求直接中止训练。拟合单独核定预算，无法核实进程组约束时拒绝拟合。各月仍按已发布快照取数，读完年库或中途退出时释放文件页。

命令只从实际stderr检测一次终端列宽，非终端或检测失败用180列；全部档位共享冻结的四列布局。详情过长按中文显示宽度续行，对齐详情列，每个事件含续行只写入并刷新一次；完整原生行业名、数字和错误不截断，不展示内部`capco:`身份或空占位列。行业名称只取本轮已冻结映射，不从内部ID猜测。

进度按实际单位显示扫描行、生成样本数、缓存 MiB、行业数、有效模型数及可用的轮次与批次。仅有上界或分子分母单位不一致时不报百分比。D25 的 `event_model_fit` 记录达标拟合进度。V1/V3 训练全市场模型，V2/V5 按行业计数，行业处理完毕后还需完成校准、验证和发布。

行业拟合分别统计成功和跳过。V5 轮内百分比按当前轮已完成批次计算，`轮6/10` 表示当前轮及总轮数。行业覆盖按证券股数和缺失原因报告，样本剔除按股日统计。资源预检列出配置预算，实际占用和预约等待须另行计量。

训练进度输出与拟合逻辑的职责独立。正式工件按策略和档位核验实现摘要，覆盖范围见[第1章](#1-输入固定双头独立)。

样本准备统一显示`本档输入处理 已完成/计划交易日（百分比）`、实际处理行数和生成样本数；分母来自本次冻结的实际输入日期集合，不用数据库行数上界或预计产出样本数。原扫描／生成两种事件合并到`history_conversion`阶段计时，不保留重叠的生成阶段耗时。一个交易日所有输入行处理完才计入完成，最后一天在正常读完并完成待成熟样本收尾后计入，取消或失败不补满；输入日期缺失时保留小于100%的事实并显示缺日数。百分比向下取一位小数，不把799/800日四舍五入成100%，它只表示该输入处理阶段，不表示整个训练耗时或拟合完成比例。

多档共用输入时，同一条样本日志另列`共享扫描 已完成/计划交易日（百分比）`；按实际发布日历对齐前置输入，各档只接收原窗口，未收到本档窗口时显示“等待本档窗口”，共享扫描推进不会被误报为本档生成停滞。进入拟合等后续阶段后共享扫描事件不覆盖本档阶段或重置其停滞计时。本档按实际输入分别显示预热／生成、预热输入行数和候选待标签数；生成仍为0时附累计缺价格、缺行业、窗口不足、特征无效及标签缺失，不据零产出推断正常或失败。独立样本诊断若注入已对齐流，必须同时提供该流的冻结日期集合，不能用生产档位较短窗口冒充诊断完整输入分母。物理读取原有取消／超时检查继续生效，不为统计比例重复扫描价格或更改样本计算。

### 双策略基线与训练回执

`research-baseline --training-diagnostics` 只读取同一次三档合训完成的回执或已有四档完整回执，按回执确定评价范围，核对历史快照、行业摘要、输入、目标、模型身份和校准证据。合训总耗时使用该作业汇总的实际经过秒数，区分全部新训、部分复用和全部复用。缺回执时训练字段为空，不能从各头局部时间推算合训耗时。

每档的收盘验证样本、Brier、基准 Brier 和校准参数与正式席位的结算表现分列。Tomorrow 独立诊断模型保留自身身份。V1 按本地分选席，不使用概率排序代理填充正式命中。对照回执时剔除生产模型身份不符、训练晚于冻结或资料截止晚于信号日的记录，冻结中带有的质量证据也须匹配。

<a id="training-profiles"></a>

## 2. 四档比较

拟合日期和参数取自 [training.json](../config/training.json)。下表按策略和档位列出八组达标模型，列数只计模型输入。行业、样本键和未来标签分开核对。排名和动作规则见[评分设计第7章](c_评分设计.md#7-第6层达标预测与四档差异)。

![两策略各四档使用哪些信号日特征、历史窗口和序列](diagrams/model-fields.svg)

| 项目 | V1 | V2 | V3 | V5 |
| --- | --- | --- | --- | --- |
| Tomorrow 达标模型 | 全市场 L2 多项 Logistic | 全市场 LightGBM 三分类 | 全市场按日分组 LambdaRank | 全市场 TCN 三分类 |
| Tomorrow 输入 | [信号日 6 项](#training-parity) | 同 V1，6 项 | 同 V1，6 项 | 信号日 6 项＋此前 [60 步 × 6 通道](#35-有序输入列与v5序列)，共 366 项 |
| D25 达标模型 | 全市场 L2 多项 Logistic | 分行业 LightGBM 三分类 | 全市场按日分组 LightGBM LambdaRank | 分行业 TCN 三分类 |
| D25 输入 | 前 251 个完成交易日形成的[十因子](#36-v1独立样本) | T 前默认 36 个完成日，[6 项](#35-有序输入列与v5序列) | T 前 61 个完成日，[5 项](#35-有序输入列与v5序列) | 5 项辅助输入＋此前 60 步 × 6 通道，共 365 项 |
| Tomorrow 拟合窗口（交易日） | 250 | 250 | 250 | 30 |
| D25 拟合窗口（交易日） | 250 | 500 | 250 | 30 |
| Tomorrow 最少日历长度（交易日） | 301 | 301 | 326 | 142 |
| D25 最少日历长度（交易日） | 581 | 587 | 391 | 171 |

拟合窗口只统计学习权重的信号日。最少日历长度还计入预热、校准、验证、隔离、标签成熟和适用的早停窗口。两策略共享同一份行情。日历足够时，个股和行业仍须满足数据完整性及样本量要求。

两策略的 V1 分别训练 Logistic。荐股核验并展示概率，缺失、非有限或超出闭区间 [0, 1] 的值不通过，0% 有效。通过原有资格及风险等硬门后，按扣除本地风险后保留两位小数的 `local_score` 降序选席，同分按代码升序。概率高低不参与 V1 选席。D25 V2/V5 使用本档达标概率百分位，V3 使用同一达标模型的全市场原始分百分位。

Tomorrow 的六项信号日输入为收盘相对开盘的收益、日内高低价的对数差、收盘在高低区间的位置、成交股数的 `log1p`、创业板标记、科创板标记。V5 另外使用信号日之前的量价序列。V5 三分类模型默认训练 12 轮。D25 V5 的行业样本门为 1,250 行。资源和参数见[第6.1节](#61-trainingjson现有逐叶配置)。[Tomorrow 特征定义](../src/trader/recommendation/domain/market/tomorrow_probability.py)

Tomorrow V5 把六项信号日特征和 60×6 个序列值一起写入 `float32` 样本矩阵。标准化以这些值为准。网络的 `compute_dtype` 只决定后续计算精度。

两策略 V5 和共用这套变换的研究只用拟合段估计标准化参数。辅助特征按列计算，历史序列按通道汇总全部 60 步。每批先在 `float64` 下计算均值和离均差平方和，再按样本数合并各批，计入批间均值差。总体标准差不超过 1e−12 的列或通道用 1 作尺度。输入矩阵保留原精度，校准、验证和推断沿用已拟合的参数。[标准化计算](../src/trader/training/infra/tcn/transforms.py)

<a id="training-fields"></a>

## 3. 用什么数据库、字段做什么

从[数据库总图](b_系统设计.md#db-map)进入本章后，先确认要查的是哪一步。

- **输入从哪里来**　查[发布与价格列](#31-原始历史与参考)、[成交量额](#training-amount)或[当前行业](#training-industry)。由字段反查[八组模型](#training-profiles)。
- **为什么少了一行样本**　先查当时可见的输入，再查[标签何时成熟](#training-labels)、[样本表与计数](#db-samples)和[封存条件](#71-封存样本与模型文件)。[研究库](#db-training-research)与正式训练分开。
- **模型如何影响荐股**　核对[训练和推断的同一列](#training-parity)，再看[荐股字段](c_评分设计.md#decision-fields)、[正式冻结](c_评分设计.md#db-freeze)和[成熟结算](c_评分设计.md#db-outcomes)。[到期与提醒](#db-maintenance)只说明是否需要处理。

![固定历史与当前行业怎样形成样本、标签和模型，哪些记录只用于维护](diagrams/training-lineage.svg)

### 3.1 原始历史与参考

Tomorrow 和 D25 在正常训练入口持有历史输入锁，通过下载侧的正式快照读取器核验 `catalog.sqlite3.sha256`，并核对当前发布序号及其绑定的快照。联合训练在同一次持锁作业内复用本次验读结果。缺少封签、摘要不符或指针与快照不一致时，训练在拟合前报告 `history_manifest_unavailable`，保留 `history_control_invalid` 原因。年度价格分区按其各自的读取合同验读。

路径以 [runtime.json](../config/runtime.json) 的 `data_dir=data` 举例。源表类型、单位、索引和写入规则见各行的下载字典。训练通过[已发布快照读取器](../src/trader/download/infra/history_snapshot_reader.py)固定输入。

Tomorrow 和 D25 的全部档位按所选历史快照的证券集合构样。历史同步发布筛除黑名单后的快照后，新训练在整个窗口排除这些证券。只修改配置不会改变已有快照、已启动训练或已有模型。

| 先查哪份资料 | 用哪些键定位 | 在训练中决定什么 |
| --- | --- | --- |
| [历史目录](d_下载设计.md#db-catalog) `data/history/catalog.sqlite3` | `published_snapshot.sync_sequence/snapshot_hash` 对应 `history_snapshot.id/content_hash`，后者绑定 `calendar_hash/universe_hash/source_hash` 和 `data_cutoff_date/label_cutoff_date` | 固定资料来源、数据与标签截止日。`snapshot_partition` 按年月指向年库文件及分区可见序号 |
| [证券与日历](d_下载设计.md#db-reference) | 由 `calendar_binding`、`universe_version` 绑定的发布取得市场交易日、证券代码和上市退市区间 | 同日股票同区，确定可用窗口、停牌对齐及未来第几个交易日 |
| [年度价格](d_下载设计.md#db-prices) `data/history/prices_<year>.sqlite3` | 同一 `trade_date/code` 下取 `daily_price_observation.sync_sequence` 不超过所读序号的最后一条，按 `revision_id` 关联 `daily_price_revision` | 固定该次发布实际看见的修订。单看修订首次出现的 `first_seen_sequence` 不能知道后来选用了哪一版 |
| [当前行业](d_下载设计.md#db-industry) `data/metadata/industry.sqlite3` | 最新有效完整发布按本轮证券集投影为 `CurrentIndustrySnapshot` | 仅 D25 使用。具体分组及重新训练条件见[行业](#training-industry) |

**年度价格实际选出 19 列。** 对照[读取 SQL](../src/trader/download/infra/history_prices.py#L209)与[逐行解码](../src/trader/download/infra/history_prices.py#L1312)。[HistoryTrainingRow、HistoryTrainingPoint](../src/trader/download/domain/history_revision.py#L95) 是程序对象。行业在读取时另行关联。

[下载读端](../src/trader/download/infra/price_columns.py)按价格列说明日线字段及单位。两列供应商交易状态用于核验，行状态 `status` 投影为 `cell_status`，对外描述共 17 项。[训练读端](../src/trader/training/domain/daily_training_input.py)独立核对供给声明，必需列缺失或单位不符时停止，额外无关列不影响准入。复用时只校验声明与发布身份，不逐库扫描物理列。D25 构样与复用不依赖 Tomorrow 的特征列表。Tomorrow 的采样、交易日和标签边界直接按[实际采样代码](../src/trader/training/infra/tomorrow/training.py)复验。

| `daily_price_revision` 列 | 读入后的名字及使用位置 |
| --- | --- |
| `trade_date`、`code`、`board` | 行日期、证券、板块。Tomorrow 编码板别，D25 V2/V3/V5 计算板块暴露 |
| `status`、`raw_trading_status`、`qfq_trading_status` | 行的 `cell_status` 及两个分支的交易状态决定能否形成价格点。正常交易核验两套开高低收区间。双方确认停牌可保留估值，后续按[日历对齐](../src/trader/training/infra/history/aligned_training_rows.py)和[标签规则](#training-labels)分别处理 |
| `raw_open`、`raw_high`、`raw_low`、[raw_close](d_下载设计.md#field-daily-price-close)、`raw_preclose` | 原始开高低收供 Tomorrow 构造信号日特征。收盘映射为 `raw_close_price`，用于收盘凭据核对。次日昨收还用于核对 Tomorrow 达标判断 |
| `qfq_open`、`qfq_high`、`qfq_low`、`qfq_close`、`qfq_reconstruction_anchor` | 前复权开高低收进入两策略 V5。收盘映射为 `qfq_close_price`，还供 D25 收益和动量、两策略标签使用。重建锚点影响收盘凭据资格 |
| [raw_volume](d_下载设计.md#field-daily-price-volume)、[qfq_amount](d_下载设计.md#field-daily-price-revision-qfq-amount)、`raw_amount` | 前两项分别是股数、金额。原始分支金额也随点读入，不能据此替换下述金额因子 |

<a id="training-amount"></a>

#### 同一笔成交额如何进入不同模型

[下载成交额](d_下载设计.md#field-daily-price-revision-qfq-amount)取 `qfq_amount`，单位元，随前复权价格分支取得，不再乘价格复权比。[下载成交量](d_下载设计.md#field-daily-price-volume)取 `raw_volume`，单位股，不取 `qfq_volume`。与在线口径对照见[荐股量额](c_评分设计.md#decision-amount)。

- **Tomorrow 四档**的信号日六项只用股数做 `log1p`，不直接输入成交额。V5 还使用下述历史序列。
- **D25 V1** 用信号日前 251 个完成日构造[十因子](#36-v1独立样本)。最后 20 日的日均金额须大于零，取自然对数。信号日金额也须为正才能形成信号样本，但不进入这个均值。[构样与准入](../src/trader/training/infra/d25/v1/samples.py#L431)
- **D25 V2/V3/V5** 从信号日前 20 个完成日取均额，任一天缺额、非有限或为负，或总额、信号日金额不为正，均跳过该样本。均额写入 `samples.avg_amount_20d`，用于同日[流动性暴露](../src/trader/recommendation/domain/scoring/residualization.py#L81)。这会影响其他股票的残差动量。[构样](../src/trader/training/infra/sample_builder.py#L329)
- **两策略 V5** 还把历史每天的股数和金额通过 [ProjectSequencePoint](../src/trader/training/infra/price_volume.py) 传给 `PriceVolumePoint`，逐日分别取 `log1p`，写入[第 5、6 通道](#35-有序输入列与v5序列)。这里没有先求均值。

腾讯手转股、万元转元的解析和分支写入见[跨模块交接](b_系统设计.md#51-跨业务供数与消费者核对)与[价格字典](d_下载设计.md#db-prices)。静态追踪只确认读取与计算，不能证明两分支金额逐值相等、各供应商全历史一致或下载审计已完成。实际输入、模型身份及覆盖须核对当批训练报告。

<a id="training-industry"></a>

#### 行业何时影响训练和复用

Tomorrow 四档直接读取固定的价格发布，不读取当前行业快照。合训先处理 Tomorrow，再为 D25 打开同一历史及当前有效的 `CurrentIndustrySnapshot`，将行业映射固定到本次 D25 作业。行业发布缺失、过期或损坏会阻止依赖它的 D25，并保留已经产生的 Tomorrow 结果。D25 的 V1 在全市场拟合达标概率，行业用于准入及诊断。V2/V3/V5 用当前映射计算残差暴露。V2/V5 分行业拟合达标模型。V3 将各行业同日的达标样本合为一个排序组。缺行业的代码保留原因。上市区间、分区日期和样本数继续按各头规则检查。[正式训练入口](../src/trader/training/infra/selected_training.py)

D25 的 `BuildTrainingInputHash` 以价格快照摘要、行业语义摘要和`latest_snapshot`策略共同生成训练输入身份。行业语义摘要只包含分类标准、所选代码到行业ID／中文名称的映射及缺口；发布时间、刷新期限、变更日期、回执和原查询摘要保留为独立凭据，不单独导致重训。同一价格和分组允许按原规则复用完整模型；映射、缺口、价格或其它语义合同变化则不得复用旧样本／模型。模型封存完整所选映射与来源凭据供重建和核查，旧工件不补字段、不重贴身份，也不删除或重建现有数据。此分组规则不证明历史当时行业归属或点时收益验证通过。

用户2026-11-15再次确认 D25 普通训练使用今天的有效行业分组，不采用历史行业分组，也不因缺少历史行业而阻断普通训练。原独立严格点时研究资格仍按真实证据判定：当前发布总体不能证明过去每日完整股票名单，组装报告明确列`historical_universe_not_proven`，不改变完整日库自身的覆盖结果；该诊断不接入普通训练门。

反查时从[荐股行业](c_评分设计.md#decision-industry)核对[模型封存的映射](#71-封存样本与模型文件)，沿[输入摘要](../src/trader/training/domain/training_input_identity.py)回到[训练快照](../src/trader/training/infra/history/history_training_input.py#L84)与[当前行业发布](d_下载设计.md#db-industry)。历史目录的 `history_industry` 区间不替代这份映射。

<a id="db-samples"></a>

### 3.2 样本数据库

从[已固定的输入](#31-原始历史与参考)和 [training.json](../config/training.json) 确定构样窗口。查某一列时先选策略，再区分模型的输入维度和 SQLite 的物理列数。

| 策略和档位 | 样本在哪里生成 | 何时失效，重用时查什么 |
| --- | --- | --- |
| Tomorrow 四档 | [作业内存样本](../src/trader/training/infra/tomorrow/training.py#L523)，列序见[训练和推断对照](#training-parity) | 跨作业核对[模型](#7-缓存复用检查与工件发布)，不查 D25 样本库 |
| D25 V1 | `data/train/samples/v1/` 下[临时作业目录](../src/trader/training/infra/sample_cache.py#L246)，[两张表](#36-v1独立样本) | 退出清理。模型不能复用时重新构样。中断后按[临时目录规则](#72-临时样本和拟合映射的中断恢复)处理 |
| D25 V2/V3/V5 | `data/train/samples/<profile>/samples.sqlite3`。[共有五张表](#34-v2v3v5物理样本字典)，V5 另存序列块 | [TrainingSampleCache](../src/trader/training/infra/sample_cache.py#L45) 核对同目录 [complete.json](#71-封存样本与模型文件) 及库内合同。输入、分区、列序、维度或存储布局不符时拒绝复用 |

**排查样本减少。** V2/V3/V5 先按 `sample_split_dates.trade_date` 查日期分区，再按同日、行业查 `sample_statistics`。每批保持明细的输入顺序，按日期和行业汇总，按键排序后批量累加。若三行标签分别为 `2`、`0`、`NULL`，则 `rows` 计 3，`target_d25_class` 计 2，实际命中 1 行。命中数须回到 `samples` 统计标签为 2 的行。整组无标签时只写 `rows`。[写入统计](../src/trader/training/infra/sample_index.py#L162)与[覆盖诊断](../src/trader/training/infra/sample_index.py#L472)共用这套口径。

<a id="training-labels"></a>

### 3.3 日期与标签

历史下载最多 800 个市场交易日，生产按已发布的实际日历核对所需日期。D25 四档默认分别回看信号日前 251、36、61、61 个完成日，T 另计。各档最少日历长度见[四档比较](#2-四档比较)。拟合窗口上限 500 日，不能容纳完整分区的日历仍拒绝训练。例如 D25 V1 默认另需 251 日预热和 80 日后续分区。仅有 800 日历史时，最多可拟合 469 日，配置为 500 日则需 831 日历史。原研究切分的 200 日终端留出只适用于相应研究。新股不要求上市前有数据。

同一市场日历定位标签。已发布资料中的确认停牌、推定停牌、个股缺行和整市场缺日分别处理；可按合同用此前同源收盘作估值时保留estimated标志，量额为0不等于随意填缺失为0。异常单侧价格不能补造，不能向后借值；原始库事实不改写。

停牌日不生成新的信号样本。以信号日 T 为起点，两个策略按本档固定的目标分别判定，边界相等也计命中。[价格来源](d_下载设计.md#field-daily-price-close)和[荐股收盘依据](c_评分设计.md#decision-prices)须连同当日状态核对。

| 标签与成熟日 | 比较什么 | 哪些情况不能当作未命中 |
| --- | --- | --- |
| [Tomorrow](../src/trader/training/infra/tomorrow/training.py#L398)，T+1 | 可比收盘相对 T 的涨幅，默认至少 5%。目标日确认停牌计未命中 | 推定停牌或缺行情保留待定，待定行从拟合和校准的标签分母剔除。若次日原始昨收和收盘都有值，还要[核对两种口径的命中结论](../src/trader/recommendation/domain/outcomes/tomorrow_target.py#L31)。结论冲突或比较所用的前复权收盘有重建标记时也保留待定 |
| [D25](../src/trader/training/infra/d25/labels.py)，T+5 | T+2、T+3、T+4、T+5 各自相对 T 的可比累计涨幅，四期算术均值默认至少 1%。结果写入 `samples.target_d25_class` | 信号日及四个期限都要同日来源的有效原始收盘和未重建的前复权收盘。确认停牌的期限也须有这两项凭据。前收估值可参与历史特征，任一期缺证时标签为 `NULL` |

未来价格只用来判定标签。训练的 `0/1` 不能替代[正式冻结身份](c_评分设计.md#db-freeze)、[实际结算](c_评分设计.md#db-outcomes)或[成本后收益验收](c_评分设计.md#155-独立验收与一次终端留出)。

D25 训练与结算共用[精确判定](../src/trader/recommendation/domain/outcomes/prediction_target.py)。四个收盘价按十进制原值通分，以整数交叉相乘比较收益和基点阈值，恰好达到阈值计命中。需要实际收益时才把同一分子和正分母转换为分数。缺价、非正价格和非有限价格仍为待定。

训练准入按每个策略的全局有效日期核验拟合、适用的早停、校准和验证分区。缺日不得静默缩短分区，也不要求每个证券或每个行业都拥有全部日期。上市前无数据、个别股票某期限缺标签分别按原合同处理，缺 T+1 不自动删除有效 D25。

模型无法复用时，Tomorrow 先检查市场日历是否覆盖拟合、诊断与校准所需日期，以及 V5 序列的预热天数。D25 按冻结日历、上市及退市区间和当前行业成员，求可成样信号日上界，扣除本档特征预热及 5 日标签成熟时间。这两项预检都只读元数据，实际覆盖仍由样本核验。

Tomorrow 独立报告不足的窗口与所需、实际日期数。D25 使用 `TrainingDateCoverage` 区分 `metadata_upper_bound` 和 `sample_index`，分别记录元数据估算与实际分区的所需、可用和缺失日期。运行时预测仍按合法信号的最新有效特征取数。

### 3.4 V2/V3/V5物理样本字典

[表定义](../src/trader/training/infra/sample_schema.py#L42)和[读写 SQL](../src/trader/training/infra/sample_index.py#L73)按源码核对，未检查活动库。[BuildTrainingSamples](../src/trader/training/infra/sample_builder.py#L237) 调用 `SQLiteTrainingSampleIndex` 写[本档样本库](#db-samples)，拟合、校准和评价通过同一接口读取。训练覆盖诊断只读相同统计和列合同。[日期编解码](../src/trader/infra/sqlite_codec.py)使用距 1970-01-01 的整数日，读出恢复为 `date`。

| 表与物理列数 | 主键、索引和生命周期 | 读取者 |
| --- | --- | --- |
| `sample_contract` 3 列 | 单行 `singleton=1`，封存前写入分区摘要 | 初始化和复用校验 |
| `samples` V2 为 15 列，V3 为 11 列，V5 为 12 列 | `(trade_date,code)`，`WITHOUT ROWID`。分区准备时建立 `samples_industry_date(industry,trade_date,code)`，封存后只读 | V2/V5 按行业、V3 全市场按日读取。V5 按批取序列，另有显式样本与读取诊断 |
| `sample_split_dates` 2 列 | `trade_date`，`WITHOUT ROWID` | 拟合、早停、校准和评价按日期关联 |
| `sample_statistics` 4 列 | `(trade_date,industry,target)`，`WITHOUT ROWID` | 各行业样本行数、非空标签数和有效日期覆盖 |
| `sample_day_diagnostics` 6 列 | `trade_date`，`WITHOUT ROWID` | 每日候选及标签缺口归因、training-coverage。同一行可缺多个期限，不能把四列直接相加当缺标签行数 |
| V5 `sample_sequence_blocks` 3 列 | `(code,block_id)`，普通 rowid 表 | [SampleSequenceReader](../src/trader/training/infra/sample_sequences.py#L103) 从同一封存库批读、缓存、还原重叠序列 |

除上述行业日期索引外，这组schema没有另建二级索引。样本库是可重建中间产物，构建使用独立事务，统计随样本写入，日期分区和索引准备后提交；正式模型的持久性和发布边界另见第7章，不能把样本库的可重建写策略套到正式库。

| 表/列 | 类型、单位与空值 | 中文含义、来源和使用 |
| --- | --- | --- |
| `sample_contract.singleton` | INTEGER主键，固定1 | 单份列合同 |
| `feature_hash` | BLOB非空，32字节 | [有序特征名和序列布局的 SHA-256](../src/trader/training/infra/sample_schema.py#L28)，表结构另核 |
| `split_hash` | BLOB可空，32字节 | 构建期可空；分区准备/封存后必须匹配split身份 |
| `samples.trade_date` | INTEGER非空，日 | 信号日；同日股票必须进入同一分区 |
| `code` | TEXT非空 | 六位证券代码，与日期构成行身份 |
| `board` | TEXT非空 | 板块暴露，来自历史窄投影 |
| `industry` | TEXT非空 | 本轮固定最新行业，供残差化及行业模型选择 |
| `avg_amount_20d` | REAL 非空，元 | [前 20 个完成交易日均额](#training-amount)，供对数流动性暴露。写入前检查有效性 |
| [具名特征列](#35-有序输入列与v5序列) | REAL 非空、有限数 | 按合同顺序生成，不能用 0 填必需缺失 |
| V5 `sequence_start` | INTEGER非空，≥0，时间步 | 当前证券的60步序列在重叠块流中的起点；不是BLOB字节偏移 |
| `target_d25_class` | INTEGER可空，0、1、2 | 按四期可比涨跌幅均值分类。缺少有效价格凭据时为空 |
| `sample_split_dates.trade_date` | INTEGER主键，日 | 分区的信号日期 |
| `split_name` | TEXT非空，枚举 | `training/early_stopping/calibration/validation/holdout`；由split写入，不能由模型自行切行 |
| `sample_statistics.trade_date` | INTEGER非空，日 | 同日统计，不重新读全部宽行 |
| `industry` | TEXT非空 | 统计所属行业 |
| `target` | TEXT非空 | `rows` 为样本行数，`target_d25_class` 为达标标签统计 |
| `sample_count` | INTEGER非空，行 | 有效标签数；`rows`项为样本行数 |
| `sample_day_diagnostics.trade_date` | INTEGER主键，日 | 每日缺口归因的日期 |
| `candidate_count` | INTEGER非空，股 | 构造当日特征总体的候选数 |
| `missing_t2` | INTEGER非空，股 | 当日T+2未来收益缺失数 |
| `missing_t3` | INTEGER非空，股 | 当日T+3未来收益缺失数 |
| `missing_t4` | INTEGER非空，股 | 当日T+4未来收益缺失数 |
| `missing_t5` | INTEGER非空，股 | 当日T+5未来收益缺失数 |
| `sample_sequence_blocks.code` | TEXT非空 | 与样本证券身份一致 |
| `block_id` | INTEGER非空 | 每块64步的逻辑块号，末块可不足64步 |
| `sequence_bytes` | BLOB非空 | 小端float64、每步6通道；`SampleSequenceWriter`无损编码、reader解码 |

[_finalize_sample_day](../src/trader/training/infra/sample_builder.py#L396) 先按当日特征总体计算暴露和残差，再由 `D25HitLabel` 根据[可比价格](#training-labels)独立判定标签。缺失标签保留为空，训练和评价按有效标签读取。缺标签者仍参与当日特征总体计算。

<a id="training-parity"></a>

### 3.5 有序输入列与V5序列

![训练和在线推断从不同时间点取值，按同一特征顺序交给模型](diagrams/feature-parity.svg)

对照[在线输入](c_评分设计.md#decision-parity)时先核同一策略、档位、交易日、价格基准和可见时间，再按列核对。盘中价格和累计量随时间变化，不能拿收盘后的整日数值补入当时的预测。回查异常榜单可从[荐股轨迹](c_评分设计.md#db-traces)核对当轮输入，再追到[模型身份](#71-封存样本与模型文件)和[历史发布](#training-fields)。

| 输入 | 训练如何生成 | 推断时到哪里核对 |
| --- | --- | --- |
| Tomorrow 四档的信号日 6 项 | [历史原始行情](../src/trader/training/infra/tomorrow/training.py#L523)交给 [BuildTomorrowFeatures](../src/trader/recommendation/domain/market/tomorrow_probability.py#L46) | [BuildQuoteFeatures](../src/trader/recommendation/application/pipeline/local_score/tomorrow_probability.py#L157) 将当时开、高、低、现价、累计股数和板别交给同一函数 |
| D25 V1 的 10 项 | [滚动构样](../src/trader/training/infra/d25/v1/samples.py#L346)只用信号日之前 251 个完成日 | [历史预载](../src/trader/recommendation/infra/market_data/published_history_cache.py#L905)使用同一套[十因子](#36-v1独立样本)，不以实时报价替换前日收盘 |
| D25 V2/V3/V5 的 6 或 5 项 | [构样](../src/trader/training/infra/sample_builder.py#L335)用信号日收盘和历史锚点，按当日总体计算残差与适用的市场均值 | [在线量价计算](../src/trader/recommendation/infra/normalization/features.py#L552)用当时报价与已完成日锚点。另核[行业](#training-industry)、[均额](#training-amount)和参与计算的证券总体 |
| 两策略 V5 另加的 360 项 | [Tomorrow](../src/trader/training/infra/tomorrow/v5/samples.py) 与 [D25](../src/trader/training/infra/sample_builder.py#L348) 都截止信号日前一完成日 | [历史预载](../src/trader/recommendation/infra/market_data/published_history_cache.py#L881)与训练共用[序列公式](../src/trader/recommendation/domain/market/v5/features.py#L60)，按日期及通道逐项核对 |

**先核入样资格，再核列值。** D25 V2、V3 的[生产构样](../src/trader/training/infra/sample_builder.py)和[研究构样](../src/trader/training/infra/research/study_features.py)与[线上历史资格](c_评分设计.md#decision-parity)一致，默认分别要求 T−36 至 T−1、T−61 至 T−1，连同 T 共 37、62 行。上市晚一天或对齐后仍少一天即移出当日总体，不参与同行残差或市场均值。合法估值按对齐合同处理。最长动量锚默认是 T−35、T−60，均额仍取 T 前 20 日。

**重训与复验。** 前置日数参与训练合同、切分和缓存身份，历史修订从 T−N 起计入依赖。D25 V2、V3 按新总体重新构样。V5 仍要求 T 前 61 日、默认训练 12 轮，因共用构样实现，[实现摘要](../src/trader/training/infra/implementation_identity.py)也会改变。三档均须使用当前合同重新构样、拟合、校准和验证，旧工件无法通过[加载校验](../src/trader/training/infra/d25/probability_model.py)。本次窗口调整不要求 D25 V1 或 Tomorrow 四档重训。复验先比较逐日成员，再核同股锚点、均额、残差和市场均值，最后独立验收选席和成本后收益。封存副本、既有发布和冻结保留原始身份，不改写历史证据、不补签、不自动发布。旧模型和旧收益不能证明新口径已通过。

<a id="d25-history-audit"></a>

**如何量出这一日的影响。** 只在此诊断中另算允许少一个前置日的对照总体。生产及研究拟合只用严格总体。下列命令取开发段末 30 个交易日，只读指定发布。要复核固定日期，把 `--evaluation-days 30` 换成 `--dates` 和按升序逐个列出的交易日。省略 `--fit`。

```bash
trader-cli --config "$CONFIG" research-models --evidence-dir "$EVIDENCE_DIR" --profiles v2,v3 --evaluation-days 30
```

`CONFIG` 和 `EVIDENCE_DIR` 分别填配置文件与隔离发布根目录的绝对路径。先核报告里的日期和发布摘要，再查 D25 两档基准的 `input_audit.completed_history`，展开 `daily` 查逐日统计和成员摘要。无拟合审计保留 `fit_not_requested`，退出码 1 时还要检查 `gaps` 和资料覆盖。

| 读数顺序 | 如何判断 |
| --- | --- |
| 分母 | `retained` 保留资格和过热等过滤后的全部行。当前 `complete_features` 应等于共同可构样股日 `common_rows`。宽松对照的分母还要加上市不足 `removed_short_listing` 和其余历史缺口 `removed_gaps`。合法估值保留。任一日期缺足够的市场日历时，整段对照留空。 |
| 共同股票 | [重算残差和市场均值](../src/trader/training/infra/research/study_features.py#L234)后，按研究矩阵的 `float32` 精度统计 `residual_changed` 和 `market_changed`。每类每股每日最多记一次，两类可重叠。V3 没有市场均值列。逐日最大绝对差沿用动量小数，0.01 表示 1 个百分点。 |
| 被移除股票 | 计算特征时不看标签。之后才数 `removed_hits` 和 `removed_pending`。研究会读取至 T＋5，待定不算未命中。改变模型输入的股日数量不能换算成换席或收益，实测范围见[开发日复核](f_人工审核.md#d25-history-development)。 |

**Tomorrow 列序。** 按 [TOMORROW_FEATURE_NAMES](../src/trader/recommendation/domain/market/tomorrow_probability.py#L13) 依次为 `close_to_open_return`、`high_to_low_log_range`、`close_in_range`、`log_volume_shares`、`is_chinext`、`is_star`。含义见[四档比较](#training-profiles)。最高等于最低时区间位置取 0.5。非正股数、无效价格范围或不支持的板别不能形成向量。V5 在六列后按步追加序列。

**D25 列序。** 下表按 [V2](../src/trader/training/infra/d25/v2/contracts.py)、[V3](../src/trader/training/infra/d25/v3/contracts.py)、[V5](../src/trader/training/infra/d25/v5/contracts.py) 的[特征定义](../src/trader/recommendation/domain/market/feature_contracts.py#L300)列出。收益和动量都是小数。以信号日 T 和 20 日窗口为例，[原始动量](../src/trader/recommendation/domain/market/feature_contracts.py#L242)为 T−5 收盘除以 T−20 收盘再减一。1 日收益参与原始特征检查，未进入下表中的模型输入。

| 列 | 中文用途 | 当前使用 |
| --- | --- | --- |
| `qfq_return_3d` | 3日收益 | V2/V3/V5 D25 |
| `qfq_return_5d` | 5日收益 | V2/V3/V5 D25 |
| `qfq_residual_momentum_20d_skip5` | 剔除市场、板块、行业及对数均额暴露后的20日动量，跳过近5日 | V2/V3/V5 D25 |
| `qfq_residual_momentum_40d_skip5` | 同定义40日残差动量 | V3/V5 D25 |
| `qfq_residual_momentum_60d_skip5` | 同定义60日残差动量 | V3/V5 D25 |
| `qfq_residual_momentum_35d_skip5` | 默认35日残差动量 | V2 D25 |
| `market_qfq_momentum_20d_skip5` | 当日有效样本总体20日动量等权均值 | V2 D25 |
| `market_qfq_momentum_35d_skip5` | 默认35日市场动量均值 | V2 D25 |

V2 使用两列收益、20 日和 N−1 日残差动量及对应的两列市场均值，N 是配置的回看日数。V3/V5 使用前 5 列。列名、列序与窗口参与合同校验。

V5 在各自的辅助输入后附上 360 个序列值。生产 Tomorrow 的前六项取信号日原始量价和板别，生产 D25 的前五项取上表的收益与残差动量。过去 60 步都按时间从旧到新、每步按下表通道排序。D25 的 SQLite 样本块使用 float64，存辅助列、`sequence_start` 与重叠块；Tomorrow 用作业内的样本数组。

| 通道顺序 | 原始输入 | 每步含义及单位 |
| --- | --- | --- |
| `open_return` | `qfq_open`、前日 `qfq_close_price` | 开盘/前收减1，收益小数 |
| `high_return` | `qfq_high`、前日qfq收盘 | 最高/前收减1 |
| `low_return` | `qfq_low`、前日qfq收盘 | 最低/前收减1 |
| `close_return` | 当日/前日qfq收盘 | 收盘收益小数 |
| `log_volume` | `raw_volume` | 实际成交股数的 `log1p` |
| `log_amount` | [qfq_amount](d_下载设计.md#field-daily-price-revision-qfq-amount) | 输入金额（元）的 `log1p`，见[量额来源及用途](#training-amount) |

序列使用信号日前 61 个完整日生成 60 步，不含信号日。D25 的训练滚动容器另保留信号行，内部需要 62 个点。辅助收益与标签仍以信号收盘为锚，V5 不能直接复用另一档的完整可变输入矩阵。回查 D25 的 [SQLite 物理列](#34-v2v3v5物理样本字典)时，通过 `code` 和 `sequence_start` 定位块，不能把 360 个序列值当成 360 个表列。

### 3.6 V1独立样本

[D25 V1 临时库](#db-samples)按[实际建表语句](../src/trader/training/infra/d25/v1/samples.py#L49)、[十因子顺序](../src/trader/recommendation/domain/market/v1/features.py#L12)和内容身份校验，不使用数字格式编号。`sample_contract` 只有两列，分别为 `singleton INTEGER PRIMARY KEY CHECK(singleton=1)` 和 32 字节非空 `feature_hash BLOB`。`samples` 有 15 列，以 `(trade_date,code)` 为主键，`WITHOUT ROWID`，没有额外二级索引。下表除 `target_d25_class` 外均非空。

| `samples`列，按实际顺序 | 类型/单位 | 含义和消费者 |
| --- | --- | --- |
| `trade_date` | INTEGER，日 | 信号日期，拟合、校准和验证按日期分区 |
| `code` | TEXT | 六位代码，排序/追溯使用 |
| `industry` | TEXT | 本轮固定最新行业的准入及诊断，不据此换成行业V2模型 |
| `return_1d` | REAL，收益小数 | 前一完整日锚点的1日收益 |
| `return_3d` | REAL，收益小数 | 同锚点3日收益 |
| `return_5d` | REAL，收益小数 | 同锚点5日收益 |
| `return_20d` | REAL，收益小数 | 同锚点20日收益 |
| `return_60d` | REAL，收益小数 | 同锚点60日收益 |
| `return_120d` | REAL，收益小数 | 同锚点120日收益 |
| `return_250d` | REAL，收益小数 | 同锚点250日收益 |
| `volatility_20d` | REAL，收益小数尺度 | 最近 20 个单日收益的总体标准差 |
| `drawdown_60d` | REAL，比例 | 前一完成日收盘除以最近 60 个完成日最高收盘再减一 |
| `log_avg_amount_20d` | REAL，对数 | [最近 20 个完成日平均金额](#training-amount)的自然对数 |
| `zero_signs` | INTEGER，0–1023 | 上述十因子的负零位掩码，读取时恢复符号位 |
| `target_d25_class` | INTEGER可空，0、1、2 | D25 V1 多项 Logistic 及校准用三分类标签 |

[BuildLearnedRankSamples](../src/trader/training/infra/d25/v1/samples.py#L346) 用信号日前 251 个完成日生成十因子，以信号日收盘作为[标签锚点](#training-labels)。[LearnedRankSampleIndex.read_matrices](../src/trader/training/infra/d25/v1/samples.py#L240) 按日期和代码排序，按配置分批恢复负零符号。拟合、校准和验证只读取 `target_d25_class` 有效的行。

`BuildLearnedRankDateSplit` 按时间依次安排 250 日拟合、30 日间隔、20 日校准、5 日隔离和 20 日验证。只用拟合段估计标准化参数和 L2 Logistic 系数。拟合与校准先读取两份矩阵，验证单独读取。V1 临时样本库不含 `sample_split_dates`、统计表或 `complete.json`。模型不能复用时重建临时样本，跨作业封存样本复用对 V1 不适用。

<a id="db-maintenance"></a>

### 3.7 训练到期和提醒表

独立库 `data/train/maintenance.sqlite3` 由 [TrainingMaintenanceIndex](../src/trader/training/infra/history/training_maintenance_index.py#L39) 管理。组合根经 `DataPaths.training_maintenance` 注入。指定外部训练目录时使用该目录的 `maintenance.sqlite3`。训练维护不写入、不重封[下载历史目录](d_下载设计.md#db-catalog)和年库，重排历史时也不复制维护库。

- [到期检查](../src/trader/training/infra/history/history_training_due.py#L208)保存 `training_due`（8 列），[启动维护状态](../src/trader/training/infra/history/history_training_due.py#L603)按身份读取。实际模型能否复用另查[工件校验](#7-缓存复用检查与工件发布)。
- [领取与结果接口](../src/trader/training/infra/history/training_maintenance_index.py#L124)分别写 `training_reminder_claim`（4 列）和 `training_reminder`（6 列）。[提醒状态](../src/trader/training/infra/history/training_reminder_status.py#L18)读取三表及已发布历史状态。当前产品入口可追到状态查询，领取与结果写入只查到[测试调用](../tests/training/research/unit/infra/test_training_maintenance_index.py#L39)，不能据表结构认定已自动通知。

三个业务表都是 `WITHOUT ROWID`，没有额外二级索引。领取表与提醒表的 `due_id` 外键指向 `training_due`。

日期仍用整数日，时刻用UTC纪元微秒并在程序边界解为上海时区；不能按文本或毫秒猜测。

| 表/列 | 类型、空值 | 用途 |
| --- | --- | --- |
| `training_due.due_id` | TEXT主键 | 不可变到期身份，含档位/头等业务身份编码 |
| `reason` | TEXT非空 | 到期/未到期/资料不足等类型化原因，具体枚举由domain校验 |
| `baseline_date` | INTEGER可空 | 上次有效训练标签截止，无基线可空 |
| `cutoff_date` | INTEGER可空 | 当前可用标签截止，资料不足可空 |
| `matured_days` | INTEGER非空，≥0 | 自基线以来新增成熟标签日数 |
| `input_revision` | INTEGER非空，0/1 | 输入是否发生真实语义修订 |
| `observed_at` | INTEGER非空，微秒 | 本次到期观察时刻，不冒充拟合时间 |
| `content_hash` | BLOB非空，32字节 | 记录完整性，读取解码后复核 |
| `training_reminder_claim.due_id` | TEXT非空 | 已领取的到期身份 |
| `reminder_date` | INTEGER非空 | 上海提醒日期，与due_id组成主键 |
| `claimed_at` | INTEGER非空，微秒 | 先持久提交领取，再做桌面通知；同日first-wins |
| `content_hash` | BLOB非空，32字节 | 领取证据完整性 |
| `training_reminder.due_id` | TEXT非空 | 通知结果所属到期身份 |
| `reminder_date` | INTEGER非空 | 与due_id组成主键 |
| `outcome` | TEXT非空 | 仅 `sent/notification_degraded` |
| `attempted_at` | INTEGER非空，微秒 | 实际尝试通知的时刻 |
| `failure_code` | TEXT可空 | 通知降级原因，不含完整异常载荷 |
| `content_hash` | BLOB非空，32字节 | 通知结果完整性 |

独立维护库只保存上述三类业务记录，不另设格式合同表。缺失库的只读查询返回无维护记录且不创建文件；首次写入在一个事务中安装完整当前结构并保存记录。已有库必须先只读校验结构再建立writer，误传history catalog、不兼容结构、特殊文件及符号链接均拒绝，不补列、不改写其主库、已提交WAL或发布凭据；SQLite只读打开仍可能建立临时共享索引或空WAL，不将它们当成正式内容修订。确认维护库归属后，writer使用独立`maintenance.lock`及SQLite WAL/FULL持久事务，提交前中断丢弃未提交内容并允许重试，已提交记录由新实例重读并按原身份幂等；无需另写文件摘要或封存下载资料，同日提醒认领仍first-wins。原catalog内的旧维护记录不自动搬迁、回读或清空，新库缺失不能冒充旧提醒状态已延续；活动资料和旧记录的实际切换仍需具体授权。仅完成训练模型可读不能替代到期状态检查；提醒领取也不代表训练或桌面通知已经成功。

<a id="db-training-research"></a>

### 3.8 独立研究使用的 SQLite 表

[研究入口](../src/trader/training/entrypoints/commands.py#L98)按研究根目录读取快照。即使文件也叫 `samples.sqlite3`，表名、身份和用途都与[正式训练样本](#db-samples)不同。下面按实际建表顺序列出字段，类型简写为 I（INTEGER）、R（REAL）、T（TEXT）和 H（32 字节 BLOB 摘要），问号表示允许空值。`trade_date` 用整数日，`observed_at` 用 UTC 纪元微秒，见[编解码](../src/trader/infra/sqlite_codec.py)。三组表分别按自己的键读取，不能跨组只按代码拼接。

**历史筛选。** [SQLiteHistoricalScreeningSnapshot](../src/trader/training/infra/research/historical_screening_snapshot.py#L51) 在 `experiments/<research_identity>/samples.sqlite3` 登记总体、保存逐股行情或失败原因。[表定义](../src/trader/training/infra/research/historical_screening_snapshot.py#L550)供覆盖核查、[筛选日期与历史样本读取](../src/trader/training/infra/research/historical_screening_snapshot.py#L390)使用。

| 表与列数 | 列名和类型 | 主键与用途 |
| --- | --- | --- |
| `screening_spec` 2 | `research_id` T、`spec_hash` H | 研究标识为主键，绑定实验定义 |
| `screening_universe` 7 | `research_id/code/board/name` T、`is_st/is_suspended` I、`content_hash` H | 前两列为主键，研究标识引用定义，保留证券状态 |
| `screening_price` 14 | `research_id/code` T、`trade_date` I、`open/close/high/low/volume/amount/change_pct` R、`turnover_pct` R?、`adjustment/source` T、`content_hash` H | 前三列为主键，前两列引用总体。另有索引 `screening_price_date(research_id,trade_date)`，按日读取量价及复权来源 |
| `screening_download` 6 | `research_id/code/status` T、`bar_count` I、`content_hash` H?、`failure_code` T? | 前两列为主键，逐股记录 `complete/failed`、行情条数和失败原因 |

**H1 点时快照。** [SQLiteH1PointInTimeSnapshot](../src/trader/training/infra/research/h1_point_in_time_snapshot.py#L70) 在 `experiments/h1_point_in_time/samples.sqlite3` 按策略登记总体、保存观测与下载结果。[表定义](../src/trader/training/infra/research/h1_point_in_time_snapshot.py#L592)供[覆盖与标签元数据核验](../src/trader/training/infra/research/h1_point_in_time_snapshot.py#L241)使用。

| 表与列数 | 列名和类型 | 主键与用途 |
| --- | --- | --- |
| `h1_spec` 3 | `strategy/research_id` T、`spec_hash` H | 策略为主键，绑定研究标识与定义 |
| `h1_universe` 7 | `strategy/code/board/name` T、`is_st/is_suspended` I、`content_hash` H | 前两列为主键，记录证券身份和状态 |
| `h1_price` 23 | `strategy/code` T、`trade_date/observed_at` I、`open/close/high/low/volume/amount/change_pct` R、`turnover_pct` R?、`adjustment/source` T、`anchor_price/anchor_volume/anchor_amount` R、`security_state_hash/sector_hash/risk_facts_hash` H、`tail_field_hash` H?、`content_hash` H、`utc_offset_us` I | 前三列为主键。保留观测时刻、原时区偏移（微秒）、量价锚点和状态证据摘要 |
| `h1_download` 6 | `strategy/code/status` T、`record_count` I、`content_hash` H?、`failure_code` T? | 前两列为主键，逐股记录状态、条数和失败原因 |

**历史残差账本。** [SQLiteHistoricalResidualLedger](../src/trader/training/infra/research/historical_residual_ledger.py#L53) 由调用方指定文件，分别追加预测和结果。[两表](../src/trader/training/infra/research/historical_residual_ledger.py#L362)均以首列为主键。[关联身份](../src/trader/training/infra/research/historical_residual_ledger.py#L161)包括策略、交易日、锚点、代码、期限和父分区，预测还区分模型摘要。源码提供 `read_joined` 和 `read_predictions`，未查到常规训练入口实例化此账本。

| 表与列数 | 列名和类型 |
| --- | --- |
| `historical_prediction` 9 | `prediction_id/strategy` T、`trade_date` I、`code` T、`horizon` I、`model_hash/parent_split_hash/content_hash` H、`prediction_json` T |
| `historical_outcome` 8 | `outcome_id/strategy` T、`trade_date` I、`code` T、`horizon` I、`parent_split_hash/content_hash` H、`outcome_json` T |

**核对研究范围。** 普通八组模型不直接读取[短窗行情库](d_下载设计.md#db-market)、[公司发布](d_下载设计.md#db-company-published)、[原件](d_下载设计.md#db-company-sources)或[同步账本](d_下载设计.md#db-company-sync)。核查公司因素改变哪些席位时，分别追[质押来源](d_下载设计.md#field-company-facts-pledge-pct)与[质押处理](c_评分设计.md#decision-pledge)、[财务来源](d_下载设计.md#field-company-finance)与[财务处理](c_评分设计.md#decision-finance)、[解禁来源](d_下载设计.md#field-company-unlock)与[解禁处理](c_评分设计.md#decision-unlock)、[事件来源](d_下载设计.md#field-company-events)与[事件处理](c_评分设计.md#decision-events)。研究表存在不能证明[点时证据及留出条件](#82-正式证据与终端预检)已满足。

## 4. 一次作业如何并行

```mermaid
flowchart TD
    S[锁定所选档位和历史快照] --> T{选择 Tomorrow}
    T -->|是| TR[逐档检查 Tomorrow 工件复用]
    TR --> TF[仅对待训档按目标与序列需求分组读取并拟合]
    T -->|否| D{选择 D25}
    TF --> D
    D -->|是| DI[加载当前行业映射并逐档检查 D25 复用和日期上界]
    DI --> DR[仅需构样的档位共享一次历史扫描和日历对齐]
    DR --> DF[通过有界队列分发给各档独立构样和拟合]
    D -->|否| E[汇总所选策略结果]
    DF --> E
```

同时选择两策略时先处理 Tomorrow，再进入 D25。Tomorrow 只扫描缺少可复用模型的组，分组内存请求超出容量时，先剔除单档也无法容纳的请求，再按剩余档位重算预算。D25 固定当前行业映射并检查各档复用，按第3.3节核对日期元数据上界。需要构样的 D25 档位共享一次扫描，能复用封存样本的档位可直接核对样本。日期上界通过后仍须验证真实样本分区及各段有效日期。两策略全部复用时原始价格扫描为零。

D25 的 `application/selected_training.py` 按注入的 `TrainingFanoutSettings` 分发不可变批次。当前配置每批256行、每档队列容量2，各档独立构建特征与样本。综合作业的扫描次数与总行数等于 `history_reads_by_strategy` 中 Tomorrow 和 D25 各自实测值之和。资源配置见[第6.2节](#62-作业资源配置与仍待核对的常量)。

D25 共享源扫描失败时中止本次 D25 执行，已进入拟合的缓存消费者也接收同一内部取消，已提交模型及原始源失败保留；一档自身准备或拟合失败仍沿原规则独立报告，不扩散给其它合法档位。等待失败任务前建立关闭期限，CLI复用原ManualCancellationScope，直接诊断使用配置的关闭预算；正常等待也持续检查外部取消。超期只报告回收未完成，训练锁、历史锁及native运行环境在最后一个实际任务退出后按原顺序关闭，不提前恢复线程限制或允许新作业进入相同目录。

慢消费者会背压公共扫描。先量出是哪档计算、写入、资源等待造成背压，再比较“先算公共基础量”“调整批次”“隔离慢消费者”等候选。不能为了取消背压引入无限队列或四份完整历史。

## 5. 什么能共用

| 工作 | 共用条件 | 保持独立的部分 |
| --- | --- | --- |
| 历史扫描与解码 | 同快照、时间范围取并集 | 每档取自身有效日期和列 |
| 日历对齐 | 同日历与停牌/估值语义 | 原始事实、估值标志、标签 |
| 基础收益、均额、波动等 | 同窗口、公式、末日、缺失规则 | V1完成日与其它实时锚点定义 |
| 市场/板块/行业统计 | 同日期、同资格总体及公式 | 不同历史长度和输入集合 |
| 标签 | 同期限、目标、价格凭据和成熟定义 | 两策略的达标阈值及有效标签过滤 |
| 样本读取 | 同一价格快照及日历 | 各档特征、日期切分、可变矩阵和模型 |
| 存储/内存 | 只读批次、连续数组或映射 | 不共享会被模型原地修改的矩阵 |

不能只因名称相同就共享。每个候选先记录当前重复次数、CPU、读写字节、RSS，再证明结果一致和总时间改善。

## 6. 怎样让四档全部尽快结束

当前CPU预算按实际亲和性和cgroup约束，拟合总预算为`max(1, 可用CPU-cpu.coordinator_cpus)`，再由非null的`cpu.maximum_threads`收紧；默认预留1个CPU。原生基线和各档请求线程也由配置注入，并限制BLAS/OpenMP线程。现有内存原子预约、批读和临时映射避免四档同时膨胀；这些机制先复用，不另建资源中心。

“慢档多分资源”是待测策略。先测每档/算法随线程数变化的边际收益：I/O或Python单线程瓶颈加模型线程可能无用；小任务获得太多线程也会挤压长任务。比较现有固定申请、长任务优先、有空闲时借用等候选，以全部完成的时间裁决。

下表是资源说明，不是数据库字段。训练窗口和拟合参数来自`config/training.json.profiles`，CPU、内存、共享扫描、队列和样本I/O预算来自同文件的`resources`；通用SQLite策略来自`config/sqlite.json`，介质选择来自`config/runtime.json`。CPU/cgroup、RSS和队列等待是运行时测量，已接线的资源字段及保留常量分别列在[第6.2节](#62-作业资源配置与仍待核对的常量)。

| 资源 | 要测什么 | 配置化核对 |
| --- | --- | --- |
| CPU | 模型原生线程、等待、超额竞争、实际利用 | 总预算、每算法上限、协调预留；不得每档各占全CPU |
| 内存 | 只读共享、矩阵、张量、缓存、换页、预约等待 | `resources.<介质>.memory`已提供3GiB上限、1.5GiB预留和256MiB宿主低水位；实际容量仍受宿主及cgroup收紧 |
| 磁盘 | 公共顺序扫描、样本写入、映射随机I/O | HDD/SSD各自批次和并发，保持唯一策略来源 |
| 队列 | 长度、阻塞、批次字节和取消清理 | 批次、容量、最大驻留 |

`training.json`、`features.json`逐叶字段要写当前值、类型、单位、范围、各档含义、解析和最终消费者、身份影响及生效时机。V5 轮数和拟合日期属于质量相关配置，不能作为纯工程参数随意缩减。

### 6.1 training.json现有逐叶配置

`config/training.json`根对象精确包含`profiles`和`resources`：前者是四档拟合设置，后者是HDD/SSD两份作业资源策略，字段见[第6.2节](#62-作业资源配置与仍待核对的常量)。本节先列`profiles[]`；它是按`profile`选择的对象数组。记`V1=profiles[profile=v1]`、`V2=profiles[profile=v2]`，其它同理；这只是文档定位写法，不是新增JSON字段。

`LoadTomorrowFitSettings` 读取所选档位的 Tomorrow 拟合参数。D25 V1 经 `LoadV1TrainingSettings → ParseV1TrainingSettings` 加载独立设置，D25 V2/V3/V5 经 `LoadD25TrainingSettings` 加载拟合设置与 D25 特征合同。V5 的 TCN 参数由 `ParseTcnParameters` 校验。下表列出各档共用的配置来源与主要消费者。Tomorrow V1 与 V3 均使用信号日六项输入，各自独立拟合和校准。

| JSON叶字段 | 当前值 | 类型/单位、范围 | 具体用途/最终消费者 |
| --- | --- | --- | --- |
| 各档 `.profile` | `v1/v2/v3/v5` | string，选中档位必须唯一 | profile选择；不是随意改名的显示文本 |
| V1 `.fit_dates` | 250 | int，1–500，市场日 | Tomorrow 及 D25 的 V1 拟合窗口 |
| V1 `.calibration_gap_dates` | 30 | int，≥`embargo_dates`，日 | D25 V1 拟合末日与校准首日之间的空档 |
| V1 `.calibration_dates` | 20 | int，≥1，日 | V1 独立校准分区 |
| V1 `.validation_dates` | 20 | int，≥1，日 | 工程评价分区 |
| V1 `.embargo_dates` | 5 | int，≥5，日 | V1 分区隔离天数，D25 用于校准与验证之间 |
| V1 `.minimum_training_rows` | 1000 | int，≥1，行 | V1训练覆盖准入 |
| V1 `.l2_penalty` | 10.0 | number，≥0.000001 | 两策略全市场 L2 多项 Logistic 的惩罚参数 |
| V2 `.fit_dates` | 250 | int，1–500，日 | Tomorrow 全市场 LightGBM 拟合窗口 |
| V2 `.d25_fit_dates` | 500 | int，1–500，日 | D25 分行业 LightGBM 拟合窗口 |
| V2 `.calibration_gap_dates` / `.embargo_dates` | 5 / 5 | int，各≥5，日 | D25 校准前及验证前隔离 |
| V2 `.calibration_dates` / `.validation_dates` | 18 / 18 | int，各≥1，合计≤36，日 | D25 独立校准与验证 |
| V2 `.minimum_industry_training_rows` | 20000 | int，≥1，行 | D25 每行业训练覆盖门 |
| V2 `.lightgbm.learning_rate` | 0.05 | number，≥0.000001 | 行业LightGBM学习率 |
| V2 `.lightgbm.max_depth` | 3 | int，≥1 | 行业树深 |
| V2 `.lightgbm.num_leaves` | 7 | int，≥2 | 行业叶数 |
| V2 `.lightgbm.minimum_leaf_rows` | 20 | int，≥1，行 | 单叶覆盖 |
| V2 `.lightgbm.boosting_rounds` | 200 | int，≥1，轮 | 最大拟合轮数 |
| V2 `.lightgbm.maximum_bins` | 63 | int，≥2 | 分箱 |
| V2 `.lightgbm.histogram_pool_mib` | 64 | int，≥1，MiB | 直方图池 |
| V2 `.lightgbm.seed` | 0 | int，≥0 | 随机种子 |
| V3 `.fit_dates` | 250 | int，1–500，日 | 两策略全市场达标排序器拟合窗口 |
| V3 `.lambdarank.learning_rate` | 0.05 | number，≥0.000001 | 两策略全市场达标排序器学习率 |
| V3 `.lambdarank.max_depth` | 3 | int，≥1 | 两策略全市场达标排序器树深 |
| V3 `.lambdarank.num_leaves` | 7 | int，≥2 | 两策略全市场达标排序器叶数 |
| V3 `.lambdarank.minimum_leaf_rows` | 20 | int，≥1，行 | 两策略全市场达标排序器单叶覆盖 |
| V3 `.lambdarank.boosting_rounds` | 200 | int，≥1，轮 | 两策略全市场达标排序器最大拟合轮数 |
| V3 `.lambdarank.early_stopping_rounds` | 20 | int，≥1，轮 | 两策略全市场达标排序器独立早停区耐心 |
| V3 `.lambdarank.maximum_bins` | 63 | int，≥2 | 两策略全市场达标排序器分箱 |
| V3 `.lambdarank.histogram_pool_mib` | 64 | int，≥1，MiB | 两策略全市场达标排序器直方图池 |
| V3 `.lambdarank.seed` | 0 | int，≥0 | 两策略全市场达标排序器随机种子 |
| V5 `.fit_dates` | 30 | int，30–500，日 | 两策略 TCN 拟合窗口 |
| V5 `.minimum_industry_training_rows` | 1250 | int，≥1，行 | D25 每行业训练覆盖门 |
| V5 `.tcn.learning_rate` | 0.001 | number，≥0.000001且≤1 | TCN优化器学习率 |
| V5 `.tcn.weight_decay` | 0.0001 | number，0–1 | 优化器权重衰减 |
| V5 `.tcn.dropout` | 0.1 | number，0≤值<1 | 训练dropout，工件保存网络参数 |
| V5 `.tcn.batch_size` | 256 | int，1–256，行 | 张量批次，不是共享扫描批次 |
| V5 `.tcn.epochs` | 12 | int，1–100 轮 | Tomorrow 和 D25 共用，每 6 轮及末轮诊断，以末轮为候选 |
| V5 `.tcn.seed` | 0 | int，≥0 | 网络随机种子 |
| V5 `.tcn.hidden_channels` | 8 | int，仅4/8/16 | 网络隐藏宽度，不是6个输入通道 |
| V5 `.tcn.compute_dtype` | `float32` | string，仅float32/float64 | 拟合计算精度，不改变样本块float64编码 |
| V5 `.tcn.compute_threads` | 2 | int，1–4，线程 | D25 V5 的请求线程数。Tomorrow V5 实际取 `cpu.native_threads` 与本字段的较小值 |

拟合日期还须满足历史预算和分区约束。模型复用比较所选策略和档位的实际拟合参数、输入及实现摘要。D25 V1/V2/V3 的请求线程数、V5 的 TCN 参数进入相应身份；Tomorrow 使用该档的拟合设置和目标身份。配置变化对已发布模型的影响在下次显式训练检查复用时体现。

`config/features.json.model_contracts[]` 指定 V2/V3/V5 的 D25 特征合同，`heads.d25` 给出标量特征的有序清单。Tomorrow 信号日特征与 D25 V1 十项完成日特征分别由各自的源码合同定义。

| 字段 | 当前值V2 / V3 / V5 | 类型与约束、最终用途 |
| --- | --- | --- |
| `profile` | v2 / v3 / v5 | 唯一选中profile |
| `history_sessions` | 36 / 61 / 61 | V2 允许 22–36 个完成日，V3/V5 为 61 日 |
| `momentum_horizons[]` | V3/V5 `[20,40,60]` | V2 从回看 N 自动生成 `[20,N−1]` |
| `market_state_momentum_horizons[]` | V3/V5 `[]` | V2 两个期限均计算市场均值 |
| `heads.d25[]` | V3/V5 各 5 列 | V2 六列随窗口生成，V5 另外读取历史序列 |

`factor_index/factor_contract/news_signal`由A维护公式与解析，C只提出列、单位、锚点和缺失需求，不修改这些公共配置。

### 6.2 作业资源配置与仍待核对的常量

`config/training.json.resources`必含`hdd`及`ssd`两份独立机器策略，每份具有下表字段；CPU 和内存上限仍由各自配置和宿主资源决定。两台个人电脑分别依据自身实测调整对应策略，另一策略不随之变化。组合根按runtime的`disk_medium`或原磁盘探测结果选取，unknown明确沿用现行保守HDD策略；无静默补默认值，任一机器段缺字段、未知字段、bool冒充整数或非法范围均拒绝。

| 每机器策略字段 | 默认值、单位与范围 | 最终消费者 |
| --- | --- | --- |
| `cpu.coordinator_cpus` | 1，整数≥0，CPU | 从当前进程亲和性/cgroup可用CPU中预留；至少留下1个拟合槽 |
| `cpu.maximum_threads` | null或整数≥1，线程；null不另加配置上限 | 总拟合预约容量再受当前机器可用CPU收紧 |
| `cpu.native_threads` | 2，整数≥1，线程 | 环境变量及全作业原生库基线，实际不超过总预约容量 |
| `cpu.profile_threads.v1/v2/v3` | 各2，整数≥1，线程 | D25 三档各自请求的拟合 CPU，D25 V5 从 `tcn.compute_threads` 读取；Tomorrow 组预约 `cpu.native_threads`，V5 拟合另受 `tcn.compute_threads` 限制 |
| `memory.maximum_bytes` | 3221225472，整数≥1，字节 | 拟合预约上限，不是RSS硬隔离 |
| `memory.reserve_bytes` | 1610612736，整数≥0，字节 | 当前宿主 MemAvailable 及各级 cgroup 当下可用余量分别扣除此预留 |
| `memory.minimum_available_bytes` | 268435456，整数1–maximum_bytes，字节 | 宿主低水位延续原行为；不抬高更紧的cgroup限制 |
| `fanout.batch_rows` | 256，整数≥1，行 | 公共历史流每次取数/派发行数 |
| `fanout.queue_batches` | 2，整数≥1，批/档 | 每档独立队列容量；另外有一个接收中批次及公共派发批次 |
| `samples.sqlite_cache_bytes` | 33554432，整数≥1024且为1024倍数，字节 | V2/V3/V5样本连接页缓存；连接边界转换为KiB |
| `samples.sqlite_mmap_bytes` | 0，整数≥0，字节 | V2/V3/V5样本SQLite mmap；不控制NumPy映射 |
| `samples.matrix_memory_bytes` | 268435456，整数≥0，字节 | 单行业独立矩阵超过此值用受管文件映射；0允许强制映射 |
| `samples.sequence_cache_bytes` | 33554432，整数≥0，字节 | 每个V5序列reader的已完成块缓存；另有原256窗在途批次 |
| `samples.sequence_writer_codes` | 8192，整数≥1，证券 | 序列writer保留尾部的证券数；逐出只减少压缩机会，不改变值 |
| `samples.v1_sqlite_cache_bytes` | 16777216，整数≥1024且为1024倍数，字节 | V1独立临时样本连接页缓存 |
| `samples.v1_batch_rows` | 4096，整数≥1，行 | V1具名矩阵有序流每次取行；跨批日期、代码顺序和负零不变 |
| `samples.reuse_window_state` | 布尔值，SSD 为 true，HDD 和未知介质为 false | D25 只向分发器输出最早需求日及以后的对齐行，V1 滚动维护 20 日收益和 60 日最高收盘价。Tomorrow 与 D25 的 V5 在同股相邻有效窗口复用前 59 步 |

`training/infra/resource_settings.py` 由 `ReadTrainingConfiguration` 核对根键，`LoadTrainingResourceSettings` 校验两份介质策略后选择一份。组合根在训练启动时把资源设置传给准入、训练请求和 D25 分发器，配置在下次作业生效。D25 V1/V2/V3 默认各请求2线程，V5 按 `tcn.compute_threads` 默认请求2线程。Tomorrow 按 `cpu.native_threads` 预约，V5 TCN 实际线程取该值与 `tcn.compute_threads` 的较小值。模型实现摘要按策略和档位计算，详见第6.4节。调整线程前须核对数值、质量和同输入下的实际耗时。

两种策略均保留前置历史读取和停牌估值。D25 开启复用时，前置日只累计实际读取的行数和天数，不向各档投递多余数据。共享读取器负责向前扩展对齐日期，V1 按首个信号日前 251 个交易日至资料截止日申请输入。新下载的完整 800 日历下，默认 V1 接收其中 581 日。V1 的进度分母取实际计划分发的日期集合，注入已对齐行时必须同时提供覆盖所需窗口且不超出对齐日历的日期集合。独立读取仍按完整扫描报告。窗口遇到缺点或交易日断档时重新检查完整日期。两种策略的 V5 序列仍截止信号日前一交易日，均不跨作业复用窗口状态。

七项样本I/O运行参数和窗口复用开关由同一解析器生成不可变`TrainingSampleSettings`，训练组合根显式传到四档、缓存及所有读写者；普通生产构造不补默认值。完整`hdd/ssd`段都须符合schema，缺字段、未知字段、bool/小数冒充整数及非法字节单位明确拒绝。阶段345的HDD验收与SSD那台PC的进度分别保留在g，不把配置接线解释为任一介质的最优值或性能验收。训练诊断从同一配置边界注入，历史对照worker只按明确选定的冻结checkout及其已声明配置schema使用对应API，不向产品安装兼容分支。

纯I/O参数不加入拟合参数或样本语义身份；配置变值不会单独强制重训，训练源码变化仍沿既有implementation identity生效。七项值与窗口复用开关在`selected_training_result.sample_resources`按白名单报告。任何改值仍需数值、质量与完整资源/性能对照；软件内存预算不是OS隔离，不保证任意增大缓存或批次均满足RSS门。

下表区分已迁运行参数、保留安全估计及格式/算法常数，不能将参数接线视为性能通过。

| 实现与现值 | 实际消费者/作用 | 给A的要求及身份边界 |
| --- | --- | --- |
| CPU现值留1、原生基线2 | `TrainingCpuBudget`及训练启动环境/原生上下文 | 已由cpu资源段注入；普通拟合请求2仍保留独立算法合同 |
| 每档队列2、公共批次256行 | `_TrainingFanout`发送/接收与取消清空 | 已由fanout资源段注入；不是V5张量batch_size |
| 拟合容量最多3GiB、预留1.5GiB、宿主低水位256MiB | `FittingMemoryCapacity → TrainingMemoryBudget` | 已由memory资源段注入；实际cgroup各级上限继续收紧，约束不可核验时拒绝 |
| `engine.py` 拟合内存预约 | V3 取全市场拟合与早停行数，V2/V5 取最大行业拟合行数。按特征和标签估算矩阵，另计每条校准与验证记录 64 字节 | V5 预留 512 MiB 加矩阵和批次数组，校准每行 128 字节、验证每行 512 字节，其余两档预留 256 MiB 加四倍矩阵。估算值与实际 RSS 分开记录 |
| `sample_index.py` 页缓存、mmap 和独立矩阵阈值 | 样本索引及行业拟合矩阵 | 由 `samples` 前三字段注入 |
| V1 `samples.py` 页缓存及具名批读 | V1 临时样本及拟合、校准、验证矩阵 | `samples` 的两个 V1 字段独立注入，临时矩阵使用文件映射 |
| `sample_sequences.py`reader缓存及writer尾部证券数 | V5重叠序列读写 | 已由samples.sequence两字段注入所有入口；256窗在途上限为批次安全边界，保留 |
| 序列块64步、float64小端；序列60×6 | 样本codec/特征合同 | 格式/算法合同，暂不列为自由运行参数；变化需重建身份和全部消费者 |
| 序列查询每组400对键；每批最多256窗 | SQLite变量可移植性及在途内存 | 安全/结构边界，保留原值，不开放为绕过999变量上限的参数 |
| `cpu_admission.py/memory_admission.py`预约心跳0.25秒，fanout队列轮询0.1秒 | 等待与取消 | 停止响应约束；是否开放配置须有用途和等待证据 |

### 6.3 预约顺序与资源生命周期

当前 `engine.py` 在样本检查完成后，先预约CPU，再估计并等待内存，预约持有到达标模型拟合及后续准备范围退出；这是源码顺序，不是等待耗时实测。可用CPU为4时容量3、原生基线2，每项至少预约2，两个拟合无法同时入场；若隔离实验把 D25 V5 请求改为1，预约仍受原生基线约束。限制原生线程有正确性作用，不能只删门让四档竞争宿主。

| 资源 | 创建/唯一owner | 消费与退出 |
| --- | --- | --- |
| 执行器 | `bootstrap.ExecuteSelectedTraining`，按所选档数创建 | entrypoint启动；取消后停止、等待，不在工作任务中同步提交并等待同池任务 |
| CPU/原生线程限制 | bootstrap创建 `TrainingCpuBudget`；`TrainSelectedProfiles`统一上下文 | 全部worker结束后才恢复原生库；reserve的finally归还额度 |
| 内存额度 | bootstrap创建 `TrainingMemoryBudget` | context退出归还，超预算明确拒绝；预约前/等待中进度回调检查取消 |
| 固定历史/训练锁 | `TrainSelectedProfiles`的ExitStack | 所选profile锁和历史维护锁覆盖作业，退出释放；不随新发布切换输入 |
| 每档有界队列 | `_TrainingFanout` | 消费者退出后停止派发；异常等future退出，finally清空遗留批次 |
| V2/V3/V5样本/矩阵 | `TrainingSampleCache`及 `SQLiteTrainingSampleIndex` | 已封存样本可复用，临时矩阵上下文关闭；异常不能把未封存样本当成功 |
| V1临时库/矩阵 | `TemporaryTrainingSamples`与V1 ExitStack | 映射关闭后清理临时目录，不承诺跨作业样本恢复 |

Linux cgroup路径由training内部`ReadTrainingCgroupScopes`唯一解析，CPU和内存共用membership、mountinfo、挂载根及可见父级，支持v1/v2和挂载路径转义；不受无关bind mount影响，不越过可见挂载根猜测宿主限制。CPU无法核验仍按1核保守运行；内存约束无法映射、读取或解析时抛出`training_memory_limit_unavailable`并保留原因，不退回宿主3GiB预算。内存容量和预约都要求正整数，拒绝bool、小数及非有限值。

内存 v1 将 `memory.limit_in_bytes` 与本级 `memory.usage_in_bytes` 配对，v2 将 `memory.max` 和 `memory.high` 与本级 `memory.current` 配对。创建作业预算时，在每个有限层级扣去当下占用和配置预留（默认 1.5 GiB），再收紧现有拟合预算；没有启用控制器或明确无限值不增加限制。`memory.high`用于保守预算，不是硬隔离，语义见[Linux cgroup v2文档](https://docs.kernel.org/admin-guide/cgroup-v2.html)；v1字段见[Linux内存控制器文档](https://docs.kernel.org/admin-guide/cgroup-v1/memory.html)。预约顺序、安全常量和调度策略不因资源配置接线而改变；线程/RSS峰值及性能由C唯一后台按[g第4.5节](g_施工进度.md#45-codexc后台承接原d全部性能实测)实测。

测量必须分别输出请求、授权和实际原生线程数，预约等待、持CPU等内存时长、实际并行区间、取消至归还时间和最终在途数。`model_fit` 心跳把多种等待放在同一阶段，不能据该阶段总时长反推CPU或内存等待各占多少；现有作业计量按第6.4节分开报告预约与队列区间。

### 6.4 作业耗时的实际计量口径

来源：`training/application/resources.py`的不可变计量类型、`infra/execution_timing.py::TrainingExecutionMeasurements`和 `entrypoints/training_timing_projection.py`的白名单投影。每次所选档位作业一份计量对象，注入单调时钟；不增加后台采样线程、不读取活动数据库，也不参与资源准入决策。

`selected_training_result.timing`在成功、失败和取消报告中提供观测。纯编排测试或没有返回计量的调用保留null；尚未开始的档位起止为null，不能以0秒冒充已完成。现有统一训练诊断把该结果保留在 `summary.initial.execution`和 `summary.repeat.execution`，没有增加第二个入口或改A的公共分派。

| 字段路径，相对timing | 单位与含义 | 不能据此推断 |
| --- | --- | --- |
| `source_read_seconds` | 秒；共享流每批取数的累计耗时，含价格读取、解码、日历对齐 | 不等于纯磁盘I/O，未包含打开历史和前期复用检查 |
| `source_read_thread_cpu_seconds` | 秒；相同来源读取区间中调用线程实际消耗的累计CPU，真实观测无读取为0，手工构造旧计量缺观测为null | 不等于墙钟或整进程CPU，不包含其它线程和原生worker |
| `peak_cpu_reservations` | 同时进入CPU预约体的观测峰值，次数 | 不等于实际同时拟合的模型数或原生线程数 |
| `peak_memory_reservations` | 同时进入内存预约体的观测峰值，次数 | 不等于实际RSS或宿主硬隔离 |
| `profiles[].profile` | v1/v2/v3/v5，保持请求顺序 | 不按完成顺序重排档位身份 |
| `started_after_seconds` | 秒；该档worker相对计量对象创建时点的开始偏移，可空 | 不包括该档worker开始前的准备工作 |
| `finished_after_seconds` | 秒；worker退出偏移，可空；异常/取消也记录 | 不等于全部作业的收尾/提醒完成时点 |
| `native_id`、`thread_cpu_seconds` | 本次worker的操作系统线程号及该任务区间调用线程CPU秒；未开始为null，CPU仅在成功/失败/取消退出后定格，运行中仍为null | 线程号不是业务身份，不能跨作业复用；CPU不包含其它线程或原生库worker，不能把运行中null写成0 |
| `queue_send_seconds` | 秒；向该档队列发送的累计区间，含阻塞、轮询及终止通知 | 不全是纯阻塞时间，不能当特征计算时间 |
| `queue_receive_seconds` | 秒；该档取下一批的累计区间，含空队列轮询 | 不等于源读取时间；不同worker之间会重叠 |
| `sample_build.count/completed_count/inflight_count` | 次；样本构造进入、成功返回及尚未退出的次数 | 构造成功不表示拟合、模型发布或收益验收通过 |
| `sample_build.wall_seconds/thread_cpu_seconds` | 秒；样本构造区间累计墙钟与调用线程CPU，未进入时为null；异常/取消退出也累计 | 墙钟包含输入等待和SQLite，CPU不含其它线程或原生worker；在途快照未包含未退出区间 |
| `sample_build.first_started_after_seconds/last_finished_after_seconds` | 秒；首次进入及最近一次退出相对本作业计量起点的偏移，未发生为null | 最近退出可能是失败或取消，不能当全部作业结束 |
| `first_batch_after_seconds` | 秒；该档首次取得非空数据批的偏移，未收到为null | 结束哨兵不是数据批，也不是样本就绪或拟合开始时点 |
| `queue_full_wait_seconds/queue_empty_wait_seconds`、对应`*_count` | 秒及次数；真实Full/Empty后进入阻塞重试的区间及次数，含成功和超时重试 | 是原send/receive区间的子集且含调用开销，不是纯内核阻塞；不得与总秒数重复相加 |
| `queue_peak_batches` | 批；数据批入队时在原队列mutex内取得的精确占用峰值，结束哨兵不计 | 不是事后qsize抽样，不等于字节峰值或RSS |
| `cpu.wait_seconds`、`memory.wait_seconds` | 秒；进入原预约端口至授权的耗时，失败等待同样累计 | 包含快速路径、心跳与进入开销，不只统计Condition阻塞 |
| `cpu.hold_seconds`、`memory.hold_seconds` | 秒；已授权预约体的累计持有区间，退出体时结束 | 不含底层释放收尾，CPU持有可能包含等内存和矩阵准备 |
| `cpu.acquired_count`、`memory.acquired_count` | 次；成功授权数 | 不是拟合行业数或新训练次数 |
| `cpu.failed_acquisitions`、`memory.failed_acquisitions` | 次；进入预约时未获授权即失败或取消 | 拟合体内失败不计为预约失败 |
| `cpu.inflight_count`、`memory.inflight_count` | 次；快照时尚未退出的预约体数 | 归零不单独证明原生线程、映射和底层资源都已释放；仍需生命周期回归 |
| `cpu_held_while_memory_wait_seconds` | 秒；该档已持CPU时进入内存预约的累计等待，包含失败等待 | 不能把CPU持有整段都当这类等待 |

等待、持有、任务、队列、样本构造和来源区间会相互重叠，不能把所有项相加当墙钟。全作业墙钟仍看 `selected_training_result.elapsed_seconds`；实际请求/授权线程沿用CPU预算字段，真实原生线程及RSS另测。计量只在批次、样本构造和预约边界读时钟，不逐历史行采样。V1及标准三档由既有编排显式注入同一observer；复用样本而未进入构造时次数为0、构造秒数为null，不把未测阶段写成零秒。新增观测开销仍须计入后续同输入性能对照，不能据此签提速。

线程CPU由可注入`thread_time`读取，`thread_cpu_scope`及样本/队列scope白名单说明调用线程、嵌套和观测点边界；observer提供具名类型端口，不参与调度或资源准入。需要从另一个进程监控正常train时，沿`scripts/training/resources/training_process_measurement.py::ReadTrainingProcessSnapshot`读取目标`/proc`累计计数，并以`ProjectTrainingProcessSnapshot`显式投影；前后校验PID出生ticks，后续调用须携带原出生身份，退出/复用返回null、线程消失单列，其它读取/格式错误保留。进程和线程读数位于明确的非原子读取时间窗，分别按相同PID/出生身份、native_id/出生身份计算差值，不拿观察者`process_time`或`RUSAGE_SELF`替代目标CPU/缺页。原`TrainingProcessMeasurement`继续只服务当前诊断调用的自身资源计量；新能力不改变原生线程或模型计算。

计量继续包住原 `TrainingCpuAdmissionPort/TrainingMemoryAdmissionPort`，原请求、授权、心跳、异常及释放语义不变；V1和其它三档都接入。全部工件复用时没有源批读或拟合预约，必须同时看到扫描0和预约授权0，不能只看耗时很短。

生产使用 `LaneTrainingImplementationIdentity` 对每个策略、档位的训练实现和声明的共享输入分别求摘要。改动某档专属文件会影响该档，改动共享依赖会影响引用它的各档。显式离线研究使用 `TrainingImplementationIdentity`，覆盖 `training`、`download/domain`、`recommendation/domain` 和声明的共享文件。复用验收须匹配对应入口实际使用的身份。

### 6.5 调度策略的隔离对照

P53候选仅由既有`training_alignment`worker的`--scheduling-candidate`显式选择，默认baseline；生产组合根及训练准入不导入该诊断模块。fixed使用每档份额上限，long_task_first在当前已就绪的等待者中按C后台提供的拟合耗时降序授权，borrowing允许就绪者一次借用当前空闲容量；都不抢占运行中的拟合，不把尚未就绪的长任务当作必须等待的任务。

份额为max(原生基线, 总CPU预算/本次档数的整数部分)，是每档上限而非各自独立的一份总预算。实际授权始终≤算法请求且≤原CPU容量，原生基线必需预约仍扣除；借用可以在只剩部分空闲容量时少于原请求，不能超请求加线程，模型拟合中不动态升降线程。原`TrainingCpuBudget`仍最终预约及管理原生限制，原CPU后内存顺序和内存预算不变。当前 D25 各档默认请求2线程，原生基线也是2线程，这些设置可能让策略没有可用收益，不能因此删除约束或宣称已提速。

三个非baseline候选都必须另给`--scheduling-evidence <对应PC证据.json>`。输入根字段严格为source_hash、configuration_hash、implementation_hash、medium、available_cpus、cpu_capacity、native_threads及profiles；三个摘要分别匹配本次快照、既有training/features组合摘要与训练实现身份。medium必须是本次已确认hdd/ssd，未知介质拒绝。profiles按本次请求顺序列出唯一profile及有限正数fit_seconds（拟合耗时秒），由C后台在该PC相同输入上实测提供，不用猜测排序或另一台机器的数据填充。CPU三项在实际端口创建时再次比较，不能跨机器预算或在同一计量对象中偷换预算。

候选输出原计量与请求/实际授权/原生扣额/超固定份额借用数，以及规范化证据摘要、候选源码摘要、排队/预约残留。全部复用仍零扫描/零拟合预约；结束时排队和预约不归零不计完整通过。finally恢复计量端口的原绑定；非法模式、错误证据、取消、拟合失败不得使候选留在后续正常作业中。baseline及历史版本比较不导入新候选模块，保留原比较能力。

C后台可在原内部worker命令追加`--scheduling-candidate fixed|long_task_first|borrowing --scheduling-evidence <证据>`，其它历史、四档、样本复用与工件复用参数沿用[第9.1节](#91-三种负载与可复用的测量入口)。HDD/SSD需各自比较全作业关键路径、数值/质量、资源峰值与取消收尾；实际执行哪台PC及暂停条件统一按g第4.5节，不因一台待验阻塞另一台。单个fixture或单档回归不签四档性能。当前只有隔离候选与功能证据，production_enabled/performance_evidence保持false；C后台达标后，C沿原P53记录完成唯一生产owner及全部消费者的原子切换。

## 7. 缓存、复用、检查与工件发布

Tomorrow 的轻量发布观察与启动加载共用本档拟合设置和训练合同摘要判定。观察只读取有界元数据。发布锁忙时等待下次观察，合同不符时提示重新训练，合同有效且磁盘出现新模型时提示重启采用。

两策略的训练完成时刻换算到上海后，日期不能早于资料截止日。发布、恢复、启动加载和轻量观察都要按工件固定的交易日历核验拟合、早停、隔离、校准、验证和标签成熟日期。复用还要与本轮已发布历史核对。自然日跨度不能证明中间有足够的交易日。D25 用拟合正例率和验证期已评分行的正负例数复算常数基线 Brier，绝对误差超过 1e−12 时拒绝该凭据。已评分行数为零时两项 Brier 均为空。

普通样本复用检查当前结构、字段、维度、封存元数据和身份，不重算下载全库内容或每次做样本整文件摘要。完整内容审计单独显式运行。训练、早停、校准、评价的隔离、标签成熟、特征顺序和目标对齐必须保留。

特征公式、历史端点、单位、列顺序和缺失掩码由同一合同维护，训练、在线和回放不能各写一份近似版本。到期判断看成熟标签和真实语义修订；文档提交、纯物理压实和无变化重跑不能伪装成新标签或已重新拟合。

八组训练实现摘要都覆盖训练代码、共享领域公式、下载侧[年度价格训练投影](../src/trader/download/infra/history_prices.py)和它调用的[开高低收验价规则](../src/trader/download/domain/trading_price_range.py)。单独修改 [TCN 标准化](../src/trader/training/infra/tcn/transforms.py)只影响两个 V5。首次纳入公共验价规则会改变八组实现摘要。新进程拒绝加载或复用摘要不匹配的模型，需按相应策略和档位重训，不给旧工件或样本补签身份。正在运行的训练仍使用其已加载的实现。运行中的服务继续使用已加载的模型，既有冻结保持原身份。

D25 V2/V3/V5到期判断与真实拟合共用`BuildTrainingContractHash`，组合根显式注入当前训练设置、有效当前行业快照及实际线程方案，不再省略预期合同。输入身份同时绑定价格及所选证券行业语义，基线比较只投影旧总体，新增证券不会伪装成旧行业修订；映射／训练合同变化分别形成修订／重训原因。缺当前行业或合法设置明确`training_inputs_unavailable`。启动状态只读已存状态及可确定的元数据变化，不扫描价格差异或写到期记录；无法确定就保留未知。服务的模型发布观察只更新重启提示，V1仍明确不支持这套周期到期判断，不借V2/V3代算。

各档独立持有模型、样本和决策身份。V1 按当前配置分 4,096 行批读，V2/V3/V5 使用样本统计小表，V5 读取重叠序列块。缓存命中、数值一致性及退出释放须按实际消费者验证。完整负载性能沿第9章取证。

D25 分行业拟合时，每个行业独占一份训练矩阵。拟合结束或因标签单一而跳过后，先释放矩阵再处理下一行业。V5 先在完整拟合段估计均值和尺度，首轮逐批标准化并转换为网络精度，将结果写回已读取的私有矩阵区域。后九轮直接读取相同批次，无需另分配整份矩阵。标签、校准和验证输入保持原值。每批仍检查取消，轮次、样本顺序、尾批和 CPU 线程预算不变。Tomorrow V5 的共享输入保持只读。

每个档位、策略分别生成 `model.json` 和 `metadata.json`。`PublishD25Probability` 先编码和完整解码本次候选，核对目标、特征、模型、校准及验证凭据，再交给 `PublishStrategyModelFiles` 持锁切换当前策略目录。拟合、校准或写入失败不发布部分工件，同档另一策略和上一份有效工件按原身份保留。

D25 训练按当前已发布历史、行业和配置重建本档 `D25ProbabilityBinding`。`ReadD25ProbabilityReceipt` 要求实际模型完整且输入绑定匹配。配置、目标、训练实现、样本口径或语义输入变化时重新拟合。行业分组未变而发布凭据刷新时，沿用原工件和训练完成时间。

正常训练与服务只识别当前路径及两文件结构。旧工件不兼容时显式提示重新训练，历史研究、已有冻结记录和下载资料保持原身份。目录中断恢复见[第7.3节](#73-单策略模型目录发布的中断恢复)。

`D25ProbabilityReceipt` 返回本次或复用工件的 `probability_hash`、`calibration`、`assessment`、`trained_at` 和 `model_count`。V1/V3 的模型数为 1，V2/V5 为实际发布的行业模型数。训练结果 `model_hash` 与达标模型摘要相同，`report_hash` 由验证记录 `assessment` 计算。复用与重新加载沿用同一份验证和校准证据。

### 7.1 封存样本与模型文件

从文件反查生成过程，按[策略和档位](#training-profiles)选[样本库](#db-samples)，核对[行业身份](#training-industry)、[输入列序](#training-parity)和[标签成熟日](#training-labels)。模型发布后核对[荐股侧输入](c_评分设计.md#decision-parity)。

以下是持久化边界字段，不是内部业务对象要求自行序列化。V2/V3/V5样本缓存的 `complete.json`由 `TrainingSampleCache.seal`写、`inspect/audit`读；六个字段均必需，不允许空值。

| 字段 | 类型/单位 | 作用 |
| --- | --- | --- |
| `identity` | string，摘要 | 当前历史、split、特征与存储语义身份 |
| `sha256` | string，64 位小写十六进制 | 首次封存计算的全文件摘要，显式 audit 重新计算 |
| `sample_format` | string，实际内容摘要 | 绑定真实特征列顺序及序列布局，不是手工格式版本 |
| `split_hash` | string，SHA-256 | 日期分区身份，与库内BLOB解码值一致 |
| `size_bytes` | int，字节 | 封存大小，普通复用检查 |
| `modified_ns` | int，纳秒 | 文件修改戳，普通复用检查；不是训练业务时间 |

普通复用比较身份、布局、split、摘要格式、大小、修改戳和库内合同。大小与修改戳不得用布尔值冒充整数。首次封存执行 fsync 并计算全文件摘要，显式 `audit()` 再次逐字节读。预检和封存成功后记录样本及清单的文件身份、大小、修改戳和状态变更戳。再次打开、准备拟合及发布前复核，期间若被替换或修改则拒用该次观察结果。

模型路径固定为 `data/train/<档位>/<策略>/{model.json,metadata.json}`。Tomorrow 将拟合权重及校准写入 `model.json`，将档位、目标、训练来源及联合摘要写入 `metadata.json`。D25 将达标模型写入 `model.json`，将输入、目标、校准、验证、日期和联合摘要写入 `metadata.json`。发布锁以档位为作用域，每次只切换所选策略目录。

Tomorrow 的 `metadata.json.training_calendar` 保存覆盖本档诊断与生产两次拟合的有序交易日数组，末项为信号标签成熟所需的源截止日。按本档设置从该日回推两套窗口，逐日比对生产与诊断凭据。旧工件缺少交易日历或下列必需字段时须重新训练，保留原文件，不补签日期。

推荐后台观察 D25 发布身份时，`ReadD25Metadata` 在发布锁内读取元数据（最多 32 MiB），释放锁后校验结构、档位、算法、实现、特征、行业、日期、校准、验证和元数据摘要。目标由使用方对照所选档位配置。观察不替换已加载的预测器，也不能代替模型数值验读。各档先预载固定历史输入，再进行训练到期维护。

启动维护沿同一预载器接收取消信号，在档位检查、策略处理、旧行业身份及到期身份计算之间核验；取消后不再进入下一段工作，也不发布半份维护状态，未完成初始化仍可重试。显式refresh保留原行为。取消不改已加载模型、固定历史输入或既有正式冻结；退出仍沿共享30秒期限等待当前有界读返回，不把未完成线程冒充已回收。

D25 四档共用以下 `metadata.json` 字段。`training/infra/d25/probability_model.py` 负责业务校验，`model_document.py` 负责文件边界和联合摘要。日期按 ISO 格式持久化，身份摘要为 SHA-256。

| 字段 | 类型/中文含义 | 来源和消费者 |
| --- | --- | --- |
| `profile` | string，v1/v2/v3/v5 | 与所选档位一致 |
| `algorithm` | string | 按档分别为 `l2_logistic`、`lightgbm_binary`、`lambdarank`、`tcn_bce` |
| `target` | string | 本档 D25 达标期限和阈值身份 |
| `features` | 有序 string 数组 | 训练与推断共用列序，V5 含历史序列 |
| `input_hash` | string，训练输入身份 | 由价格快照、行业语义和 `latest_snapshot` 政策重建 |
| `price_snapshot_hash` | string | 原发布价格快照摘要 |
| `industry_content_hash` | string | 所选代码行业映射与缺口的语义摘要 |
| `industry_snapshot` | object | 所选成员、缺口、分类及来源发布凭据，内容须匹配行业语义摘要 |
| `training_contract_hash` | string | 本档训练合同摘要 |
| `training_run_hash` | string | 本档确定性作业身份，供复用核对。V2/V3/V5 加载时用训练输入、目标、分区和合同复算作业身份 |
| `implementation_hash` | string | 当前档位的 D25 训练实现及其共享依赖摘要 |
| `source_cutoff`、`label_cutoff` | 日期 | 价格源截止日与最近成熟信号日，后者等于验证末日 |
| `training_calendar` | 日期数组 | 本轮固定的有序市场交易日，含预热、隔离及五个成熟日，末项等于价格源截止日 |
| `date_settings` | object | V1 保存本次 `V1TrainingSettings`，按训练合同核对。V2/V3/V5 保存 `fit_dates` 的交易日数。读取时用对应训练计划重建分区，逐日核对日期数组 |
| `fitting_dates`、`calibration_dates` | 日期数组 | 权重学习与独立校准的有序日期。V3 的前一数组含选轮使用的早停日期 |
| `calibration` | object | 校准方式、系数及样本凭据，见第1章 |
| `assessment` | object | 独立验证日期、实际可评分日期、覆盖及 Brier 指标，见第8章 |
| `trained_at` | 带时区时间 | 训练完成时刻，复用保留原值 |
| `model_hash` | string | 除两个摘要外的元数据与模型文档的联合摘要 |
| `metadata_hash` | string | 包含 `model_hash` 的其余元数据摘要 |

D25 的 `model.json` 唯一顶层字段为 `models`，每项依次保存行业标识和模型。V1/V3 各只有一项，以空字符串表示全市场。V2/V5 的行业标识按升序排列、唯一且属于工件固定的行业映射。缺少可用行业模型时无该行业预测。模型文件读取上限为 160 MiB，解码时核对字段、特征维度和数值合法性。

V1 保存标准化变换、截距与 Logistic 系数。V2/V3 保存原生 LightGBM 模型，分别核验三分类和 LambdaRank 目标。V5 保存输入变换和 TCN 网络参数。V3 的 `rank_raw` 与校准概率来自同一个 LambdaRank 模型，校准器只负责将原始分换算为概率。

### 7.2 临时样本和拟合映射的中断恢复

临时对象仍由 `training/infra/sample_cache.py`负责，调用者在整个使用与恢复期间持有该档训练锁。正常完成或取消先退出样本连接、映射和资源上下文，再清理临时目录；进程硬退出由操作系统释放连接、映射和锁，下次显式训练在取得同一锁后恢复遗留对象，不依赖旧进程执行清理。

V1临时样本位于 `data/train/samples/v1/.temporary-training/training-<32位十六进制标识>/`，仅识别 `samples.sqlite3`及其journal、`d25-probability/0` 和 `d25-probability/1`下的 `features.bin/targets.bin`。空命名空间和部分创建的上述对象也可恢复；重启后重新建样本，不把临时样本升级为可复用封存缓存。清理前先核对全部受管工作目录，发现未知文件、目录或符号链接就拒绝清理并保留全部现场；旧版或用户自有文件不能仅因位于v1目录被删除。

共用样本索引的拟合矩阵由 `sample_index.py` 创建，恢复由 `TrainingSampleCache` 负责。`sample-fit-<8位标识>` 只包含 `training/early_stopping/calibration/validation` 各自的 `-features.bin/-labels.bin`。标识仅含小写字母、数字及下划线。空目录或固定文件的部分创建可恢复，名称不符合、未知文件、子目录或符号链接均拒绝清理。目录名只有前缀相似不能证明归属。

固定缓存路径`complete.json`、`samples.sqlite3`及其`-journal`在检查、打开、审计和清理入口共用普通文件/符号链接预检。清理先核对全组路径，随后仍按完成标记优先的原顺序删除；预检发现DB或journal为符号链接、目录等异常类型时，完成标记和其它临时映射都保持原样。实际删除遇I/O错误或再次硬退出仍可能留下已核对布局的部分残留，下次按同一合同恢复。不增加数据库行或完整内容扫描；实现与验证证据只记g对应阶段。

上述临时样本恢复不处理模型发布目录；模型发布使用下节独立边界。全市场训练的实际资源峰值、SSD和性能对照仍需各自验证，不能用恢复夹具代替。

### 7.3 单策略模型目录发布的中断恢复

正常训练按所选策略在发布锁内恢复。正式策略目录缺失时，只接纳唯一的 `.<profile>.<strategy>.replaced.<32位小写十六进制标识>` 备份。验证固定文件、策略模型与元数据后移回原路径。证据歧义或损坏时保留现场。正式策略与其备份并存时，正式模型仍可读，该策略下一次替换需先解决遗留备份。

Tomorrow 在锁内直接解码备份文件，沿用启动加载的模型、校准和日期检查，保留备份原有达标目标。校验失败不移动备份。恢复成功后仍由正常加载流程核对本次目标和复用资格。

正常选档训练中，正式模型通过完整复用核验时直接复用。D25 标准档的直接拟合入口始终准备替换模型。需要拟合的组合在准备样本前短暂取得发布锁。若仍有同档位的 `.<profile>.previous.*` 或本策略的 `.<profile>.<strategy>.replaced.*`，按档位或策略报告备份冲突，保留现场，停止该组合的拟合。其它策略的独立备份不阻止当前策略。拟合期间不占用发布锁，实际切换目录前持锁复查。

`PublishStrategyModelFiles` 在同一文件系统写入独立暂存目录，按固定文件名落盘并同步，复读核对两份文件。持锁将旧目录改为备份，再将暂存目录移入正式路径并同步目录。切换失败时按现场状态恢复旧目录。服务加载保持只读，不在观察或推断时执行恢复。

### 7.4 公共计算与校验的隔离候选

P52/P55的候选由既有`sample_comparison_worker --construct-features`或完整作业`training_alignment`注册worker显式选择，生产训练不导入`computation_candidates.py`。`--computation-candidate`为`baseline/indexed_anchors/schema_cache/combined`，缺省baseline；样本worker离开特征构建模式、完整worker处于inputs-only模式均不能启用候选。C后台从同一冻结checkout、配置和输入在当前PC运行，数值摘要一致后再比较整作业成本；两台PC进度分别保留，不能把单轮报告或fixture当性能通过。

- indexed_anchors在同一次纯计算中构造一次只读lag索引，再调用现有`CalculateProfileQfqAlpha`，不重写公式，也不跨股票、日期、总体或档位复用原始特征。V1独立完成日输入不切换，V2不同窗口及V3/V5不同总体不会被合并。
- schema_cache最多保留64个完全相同的不可变列序/序列布局校验摘要；实际摘要仍由`SampleFeatureHash`首次校验/计算。列序、布局值与标量类型均区分，异常不缓存。库内schema、feature/split身份、样本形状/值、标签成熟和防泄漏检查全部保留，不把“曾校验”当作跳过逐行或外部内容审计的资格。
- `combined` 只组合上面两项。D25 精确标签由共用的目标判定函数计算。比较其耗时时，分别指定改动前后的冻结源码，沿用同一配置和输入。
- 候选只允许在隔离worker主线程安装；完整作业的四档线程沿原执行器运行并在退出候选作用域前收尾，计数加锁，LRU允许并发首次计算同一键。样本构建/拟合过程中可按原语义失败或取消，退出时恢复本次替换的调用绑定并清空本轮缓存。报告按候选投影调用计数，production_enabled及performance_evidence均为false；计数锁与钩子开销包含在候选耗时内，完整对照另行裁决。

使用既有统一入口的内部worker参数，在外部输出目录运行：`python3 -m scripts.tools --internal-worker scripts.training.samples.sample_comparison_worker -- --checkout <冻结版本> --root <全新仓库外目录> --size 64 --sessions 2000 --medium ssd --construct-features --computation-candidate combined --runtime-config <对应PC配置>`。`--medium`必须明确选择本轮hdd/ssd，并透传给样本资源配置；上层采用探测后的介质，不能仍硬编码另一机器段。baseline及各单候选分别运行，不能只测组合后将收益归给某一项；该fixture最大128代码，不替代真实完整负载。

在 `--construct-features` 下加 `--include-tomorrow-v5`，同一批合成行情在 D25 四档构样后再交给 Tomorrow V5。单列 `tomorrow_v5`，以最后一个前置交易日的进度通知分隔前置对齐和样本窗口计时。前段含数组分配，后段含窗口预热与生成。按选定源码的训练配置取窗口，核对前置日期、累计行数和生成样本数。摘要覆盖特征、标签、代码、板块及三组逐日偏移。计时不含行情读盘、摘要计算或拟合，不与 `--profile-functions` 同用。两个版本须使用相同参数和输入。

分项对照沿用内部 worker，每次将 `PYTHONPATH` 指向所选冻结目录的 `src`，基线和候选分别启动。以下两项仅用于筛选，不读取正式行情或发布工件。

- `scripts.training.samples.sample_comparison_worker` 单独使用 `--statistics-industries 83 --size 4399 --sessions 24`，保留上述源码、输出、介质及配置参数，去掉特征构造参数。按股票序号循环分配行业，只计 D25 V2 每日 `add_final` 样本和统计写入。封存后用明细表独立核对每日各行业总行数及非空标签数，0 也计入非空，整组缺标签时只记总数。另核整个样本库的 SHA-256。最多 6,000 股、128 个行业、64 天，行业数不能超过股票数。
- `scripts.training.models.v5_training --tomorrow-fit-checkout <冻结目录>` 使用同一份只读合成矩阵，按所选 V5 配置划分诊断拟合与重拟合窗口。每天 12 行含 1 个缺失标签，按配置轮数（默认 12）保留批次顺序和末批。两次拟合分别计时，不含后续预测、校准或发布。先确认代码身份有别、拟合配置与输入摘要一致，再逐窗口对比标准化参数和权重的联合摘要及全矩阵原始预测摘要。单次成功只表示该次探针完成。
- 历史对照，当前禁止通过该入口拟合 V5。`.venv/bin/python3 scripts/tools.py training v5 training --v5-window-comparison --v5-probe-directory <全新仓库外目录> --command-timeout-seconds 1800` 只读已发布历史，选当前最大行业中上市最早的至多 128 股，同日按代码排序。按研究配置取嵌套拟合窗口，共用最长窗口的局部残差样本、校准期和最近 20 个成熟验证日。在生产窗口另将序列或辅助列置零，逐组重新拟合与校准。每日前六按组内概率降序、代码升序统计。`training_prior_shift_brier` 仅估算将截距加上拟合期与校准期达标率的对数几率差后的误差，不使用验证标签计算偏移。完成状态只表示诊断跑完，不授权模型采用，也不替代全市场、完整选席和独立确认。

仅在上述特征构造模式显式加`--profile-functions`，用进程CPU时钟的cProfile在四档实际样本builder调用期间启用，报告最多30项调用次数和自身/累计CPU；夹具准备、配置和摘要扫描在启用区间之外，不执行模型拟合。不保证线程隔离：解释器事件覆盖随Python运行时而异，较新运行时可记录同进程其它Python线程，进程CPU计时也包含其它线程及原生计算。已有`sys.getprofile`状态或解释器保留的profiler槽已占用时明确拒绝，避免覆盖调用者；成功、失败及取消均退出本轮profiler作用域。源码路径只给相对checkout/工具路径，运行库绝对路径省略；累计时间相互重叠且含插桩开销，始终标fixture/instrumented、性能与生产授权false。默认不开 profiler。构样工具按各档生产窗口切分，完整四档夹具须同时容纳各自所需日期。V2 默认 500 日拟合，含预热、隔离、校准、验证和标签成熟共需 587 日。

完整三负载沿用同一个注册worker：`python3 -m scripts.tools --internal-worker scripts.training.jobs.training_alignment -- --history-root <本机合法历史> --work-root <全新仓库外目录> --profiles v1,v2,v3 --product-checkout <冻结版本> --runtime-config <冻结且绑定本机资料的配置> --published-history-read-only --sample-cache-transfer hardlink --computation-candidate combined`。同一候选覆盖首次全训练、全工件复用及样本复用重拟合，保留每次资源计量、数值/指标指纹、源只读守卫和身份核对；V1样本复用仍明确不适用。baseline不安装候选钩子，单候选及combined分别与同输入baseline比较；这里只提供诊断选择，不授权生产启用、活动模型切换或调整生产参数。

### 7.5 四档总耗时的执行候选

`training_alignment`及公开`training models alignment`支持显式`--execution-candidate`和`--cpu-candidate`。普通训练请求的两项执行选项均为false，不从环境变量或另一份配置暗中开启；诊断作用域只在主线程安装，等待四档工作完成后恢复函数绑定与原生线程环境。输入检查模式拒绝这些候选。

| execution候选 | 对照内容 |
| --- | --- |
| baseline | 使用默认 CPU 和内存预约、释放顺序 |
| resources | 先预约内存再预约CPU，内存等待不占拟合CPU；完成评价及暂存后，在目录发布前归还CPU，内存保留至原作用域退出 |
| selected | `--execution-components` 当前仅接受 `resources` |

CPU候选为baseline、two_plus_one及three_single。后两者仅在诊断作用域将原生线程基线设1；two_plus_one保留配置中的三档请求（默认各2），three_single将前三档请求各设1。实际预约仍受可用CPU、协调者预留、总容量及原生floor约束，名称不保证任意机器都能同时运行相同数量任务。诊断排除 V5，不缩短数据窗口、修改质量门或保留成功样本来制造收益。

`--fanout-candidate`仅用于隔离诊断：baseline保持配置，batch_double只将当前batch_rows倍增，queue_double只将当前queue_batches倍增；实验上限分别2048和8，超限拒绝，不能同时倍增两个维度。只调整fanout时保持原CPU配置。先按本机完整baseline的分段及背压证据判断是否值得试验，慢消费者问题不能用扩大队列冒充解决；报告记录实际batch_rows/queue_batches和明确选择的执行子集。

完整worker同时覆盖首次全训练、全工件复用与样本复用重拟合（V1样本复用不适用），每次报告所用选项及有效预算。公开`training resources performance`可给`--baseline-checkout <独立冻结基线>`、上述两项候选和`--training-benchmark-rounds 5`；每组顺序为baseline_before、candidate、baseline_after，候选参数只传candidate。基线必须支持同一必填配置schema；比较这些执行选项时，采用同一冻结源码的默认路径与显式候选，不能将新配置交给不识别它的旧版本。

计算候选仍沿7.4的`--computation-candidate`，与资源预约候选分开记录。首个完整baseline完成后先核对热点；最终五组固定已测执行子集、CPU、计算和可选fanout组合，各角色的源码与有效配置跨组冻结，不默认把全部执行项合并。

五组汇总锁定三档完整输入、配置、六头数值/指标和各自冻结实现/候选，核对源未改及复用零扫描；每组取前后基线较快值，至少4组初训胜出、初训比值中位数≤0.90、另外两负载比值中位数≤1.05才通过timing_acceptance。该值只证明计时门；performance_acceptance与生产授权仍为false，尚须C后台核对独占窗口、CPU/RSS/I/O/换页/空间和取消回收后裁决。样本/模型身份校验、按发布日历因果预热、实现身份范围及成功清理规则均保留。

正常训练结果投影本次实际CPU容量、三档线程、内存与fanout预算；五组按基线和候选各自冻结，缺失或漂移拒绝比较。逐负载资源记录增加VmSwap采样峰值、当前进程major/minor缺页增量和整机pswpin/pswpout页数增量，无法取得时保留null；缺页包含文件映射读取，整机换页包含其它进程活动，采样峰值只表示已观察下界，核对时保留各自范围。

完整三负载曾在同机耗9113秒，不能套通用工具外层7200秒上限。持久后台沿已注册`training_alignment`内部worker逐child执行，另设6小时监督上限并立即落盘stdout、stderr、GNU time和核对记录；不缩负载躲超时。核对成功才原子固定输入/配置/数值身份，恢复时重验原报告摘要；候选纯数值差异明确拒绝该候选，源/配置/缺证据或基线失败停止依赖轮次。只停止本队列实际拥有的子树，跨session也按进程出生身份核对，不按名称停止其它进程；监督期限使用持久单调起点，重启不重置，跨boot先核验再续。

已有`benchmark_process.py`通过`RunTrainingBenchmarkProcess`监督单个真实负载，复用同文件的受管进程树取消；调用方先核算实际输出盘和峰值预算，再显式传入恢复空间下限。监督每秒检查剩余空间、累计墙钟及stdout/stderr大小，超限只取消该child并保留日志，观察失败或Python的`KeyboardInterrupt`也先回收；返回实际退出码、退出原因、完整墙钟和观察到的最小可用空间。单child期限至多6小时，默认日志上限64MiB，日志采用独占新建，已有报告不得覆盖；这些是运行保护和诊断证据，不是性能或质量通过结论。

`scripts/training/models/model_fingerprints.py` 从同一代已核验工件取得发布身份和数值指纹。两策略的 V2/V3 用 LightGBM SDK 导出全部树，保留目标、树值、特征和类别信息，排除拟合线程数等非预测信息。V1/V5 保留完整数值参数。D25 同时核对各模型所属行业、校准凭据、验证记录和 `report_hash`。指纹只用于诊断比较，不更改正式模型或其身份。

## 8. 质量和收益的边界

D25 四档在独立验证日期内计分。`assessment` 分别记录计划与实际评分日期、样本行数、有效标签数、已评分数、已评分正例数、拟合行数和拟合正例数。在同一批已评分行上比较模型 Brier 分数与常数基准 Brier 分数，常数只取拟合期正例率。无标签、无模型覆盖或评分日期不完整时，分别给出 `validation_labels_unavailable`、`validation_model_coverage_missing` 或 `validation_dates_incomplete`。没有可评分行时两个分数均为空。V1 的概率验证不能用于还原依赖本地分的选席。

工程可读、预测诊断合格、收益验证通过和人工允许生产是四种独立结论。拟合成功、Brier 分数或 Rank IC 不证明收益。样本外研究、成本、风险及一次终端留出统一按[收益准入](c_评分设计.md#155-独立验收与一次终端留出)核对。

图中上半部用默认目标说明[标签成熟](#33-日期与标签)，下半部展示独立研究的一折。T+1 不计入 D25 的四期均值，评价交易路径时仍需核对这一天。分区按交易日划分，早停段的使用按具体实验执行。

![Tomorrow 等到下一交易日，D25 等到第五个交易日。拟合、早停预留、校准和评价按日期隔离，之后另做独立确认和一次终端留出](diagrams/study-split.svg)

研究/回溯的字段和存储字典由其实际owner核对：训练拥有样本与工件，推荐拥有决策及结果评价，不为了文档分篇搬动业务owner。历史研究身份、参数和留出记录不能改写成新候选通过。

### 8.1 只读日线研究与隔离拟合

**Tomorrow V1、V2、V5 单项对照。** 通过 `.venv/bin/python3 scripts/tools.py training models tomorrow-selection-study --report <仓库外新文件> -- --config "$PWD/config/runtime.json" --batch v1-v2` 运行 V1 与 V2，改为 `--batch v5` 单独运行 V5。固定 2025 年 3 月 27 日至 5 月 13 日的 30 个开发评价日，校准和早停预留段各 20 日，区间各隔 5 个交易日。三个模型都不靠早停预留段选参。每批按最多 3 GiB 的拟合预算估算准入，计算期限 3 小时，只读已发布历史，保留终端留出。

- V1、V2 共享同日原始六列和资格范围，独立拟合。V1 截取最后 500 个拟合日训练 Logistic，保持有效概率门。在同一批股上比较日线本地分代理的固定 40%／20%／40% 权重和拟合末 60 日估计的约束权重。风险扣分和代码升序规则不变。
- V2 使用 750 个拟合日。固定达标模型及其校准结果，单独拟合和校准次日可比收盘跌幅至少 5% 的概率。跌幅标签按原精度界定，缺价不补。仅研究候选按达标概率减下跌概率排序，两项概率分列。
- V5 历史对照曾用 120 个拟合日和 10 轮 TCN，原始六列和历史序列保持一致。候选只增加一列，用过热过滤前有当日涨跌值的合格股计算上涨占比（0 至 1），乘个股原始开盘至收盘涨幅（%）。

**V2 波动率重排。** 同一工具指定 `--batch v2-volatility`，只跑原开发第三折 2024 年 11 月 12 日至 12 月 23 日。固定 750 个拟合日，早停预留、校准、隔离与资源约束同上。两组共用一次达标拟合与同一组未舍入概率，不另拟合下跌模型。候选只在前 20 名中调整已知波动率的股票，按信号日前 21 个连续收盘算 20 个日收益的总体标准差。低于 4% 者在前，其余在后，组内保持原序。缺值原位保留。过滤前和过滤后各取自己的前 20 名，选席时重算板限。逐日 `rank_bands` 给出原序 1–6、7–20 的结果和两侧实际入选情况，区分前 20 缺波动值与全体可排序股缺值。该段已用于后来模型拟合，仅属开发检验。

**高概率大跌与漏选。** Tomorrow 的 V1、V2、V5 单项对照均输出 `comparison.failure_analysis`。只分析已排定的对照榜。合格股当日有值的涨跌幅等权均值至少 1% 为强市，至多 −1% 为弱市，其余为中间组。原概率至少 20% 只作描述分组。按市况分列入选高低概率组的实际命中、大跌、平均涨跌幅和缺价数。预期命中数是有概率也有结果的同一批席位的概率之和，与对应实际命中数对比。漏选按首次退出环节拆分，另列过滤前前 20 名中的落选股。已知命中召回率的分母为当日合格总体中已知达标的股票累计数。逐日列全部高概率入选大跌及最多三只漏选达标股。漏选先按原名次，未排名者排在最后按代码取例，名次留空，不用结果改写排名。

**V2 大跌样本加权。** `--batch v2-loss-weight` 复用波动率研究的 30 个开发日，原版与候选使用同一批股票、六列特征和标签。仅在 750 日拟合期按原精度识别次日收盘跌幅至少 5% 的未命中样本，权重为其余行的两倍，整体归一到均值 1。已确认停牌且无价者保持普通权重。校准、评价不加权，保留原概率排序、过热过滤和板限。同时记录权重摘要、共同样本误差、换席、分市况结果和扣费对照。

`--batch v2-loss-weight-independent` 只接受 2027 年 1 月 5 日至 2 月 23 日完整 30 个交易日，距 2026 年 12 月 25 日最后已观察日隔开 5 个交易日。之后还要预留 5 个隔离日及至少 200 个终端交易日。按当日 15:00 可见的原发布逐股核对应下载范围，明确 ST 或曾 ST 可排除，未核实的股票仍须核实资料。进入公司风险判断的股票逐股核对当时可见的完整风险公告和两项否决字段（财务造假史、强制退市风险），包括已经被排除的股票。完整核验后无事件可接受。V2 六列特征不使用财务评分，这项验证不证明财务资料齐全。资格过滤前检查真实昨收，腾讯缺值只接受上一交易日真实成交的替代价。缺交易日、原始名单、上述公告或价格证据、成熟标签时拒评。只作独立时段的日线对照，不授权替换模型或打开终端留出。

**Tomorrow 四档共用口径。** 先按过热和公司否决前的合格总体比较 20 bp 后净超额 NDCG@6，再按实际过滤和每板最多四席比较榜首、前三及六席。V1 在两个总体分别计算本地分。逐日 `seat_changes` 记录换入、换出股在两侧的入池排名、去留原因、达标结果和涨跌幅。入池排名在板限之前，换席按最终六席成员判断。

`first_exit_or_selected` 将每股只计入首次退出的环节或入选组。分列缺当日涨跌、过热、公司否决、特征不全、无有效预测、板限、排名落后和入选各组的命中、未知、收盘跌幅至少 5% 及缺价数。缺价与命中未知分别统计，例如确认停牌可判未中但缺可比价格。分市况统计时，30 日只供排查，达不到每类至少 40 日的要求。20／50／100 bp 分别扣费，缺完整基准时相应超额留空。日线对照不能证明历史落选股在当时能入榜、实际成交收益或生产采用。

**Tomorrow V3 同窗对照。** 用 `.venv/bin/python3 scripts/tools.py training models tomorrow-rank-study -- --config "$PWD/config/runtime.json" --signals-file <仓库外新文件.jsonl>` 启动一次开发诊断。每次将二元 LambdaRank 与一项候选配对。共用六列输入、500 日拟合、20 日早停、20 日校准及 2025 年 3 月 27 日至 5 月 13 日的 30 个评价日，各区间隔离 5 个交易日。双方只在拟合与早停时共同剔除缺可比涨幅的样本，保留剔除计数。V3 研究矩阵的涨幅列使用双精度，避免不同涨幅在求秩前被合并。特征仍为单精度。

| 命令末尾的 `--challenger` 选项 | 拟合和早停时检验的改动 |
| --- | --- |
| `lambdarank_graded`（默认） | 按绝对涨幅 −5%、0%、3%、5%、8% 分档 |
| `lambdarank_percentile` | 在每个信号日的可比监督样本内按次日涨幅求平均秩，映射到 0 至 1，单股取 0.5。按 0.50、0.80、0.90、0.95、0.99 分档，同涨幅同档 |
| `rank_xendcg` | 保留 0／1 达标标签，仅用 LightGBM 的整榜交叉熵排序目标替代 LambdaRank，固定目标随机种子为 0 |

两种分档在边界处均取较高档。三项均按次日涨幅至少 5% 校准和评价，以未舍入概率选席。研究程序在扫描前加载拟合模块，拟合时及出报告前复核实现摘要，源码改变则中止。每次运行须用新信号文件。通用 `research-models` 的默认候选和窗口不变。

**四档如何比较固定六席。** `comparison.fixed_six_inference` 用同日相同基准比较，连续日期按 5 日移动区块抽样 10,000 次，保留 95% 区间与 Holm 校正。V3 未在当次运行的另外两项仍占检验名额。日期断档不跨缺口重采样。20／50 bp 分别检验，100 bp 只看压力。`seat_diagnostics` 按固定六席及实际入选股次分别列成本后收益。空席不扣费，入选股缺价或待结时全期收益留空。仅持仓日基准缺失时仍可给绝对净收益，净超额与回撤留空。开发报告不授权切换。

工具绑定研究实现、历史发布、公司资料、矩阵和校准证据。逐日逐组保存原始树分、未舍入概率、入池排名、席位和同分竞争代码，汇总附文件摘要、早停曲线和换席明细。按日线合格总体在过热与公司否决过滤前计算 20 bp 后净超额 NDCG@6，缺预测、价格、基准或理想折损收益为零时注明原因，任一侧缺日则两侧全期均值留空。入榜指标另按过滤和板限计算。计算预算最多 3 GiB、3 小时，输出文件独占创建，不写生产模型或开启终端留出。

以下命令接在 `trader-cli --config <配置文件绝对路径>` 后。四个入口都可用 `--dates` 指定升序、无重复的开发期交易日，或用 `--evaluation-days` 取末尾若干日，默认 60 日，最多 366 日。默认输出到标准输出，`--output` 可指定与输入和运行目录分离的仓库外绝对路径。

| 入口 | 读取范围 | 如何看结果 |
| --- | --- | --- |
| `research-data-qualification --offline --history-root <绝对路径/history>` | 已发布历史及同一数据根下的点时证据 | 核对覆盖和缺口。省略 `--offline` 会探测外部供应商 |
| `research-heat` | 两策略、四档各跑 A 至 F 六组，以 B 为对照 | 默认只统计过滤前后与剔除原因。加 `--fit` 才逐组重建模型输入和选席 |
| `research-factors` | 160 项登记候选和 80 项生产因子，可用 `--features` 指定候选 | 检查覆盖和滚动样本外表现，不自动写入模型 |
| `research-models` | 默认审计四档双策略的候选、内存需求和基准特征覆盖，`--profiles` 可缩小档位范围 | 先读审计列出的试验键，再显式指定 `--fit` 拟合 |

后三项的 `--evidence-dir` 指向已发布数据根，省略时使用配置中的数据根。过热和模型审计未加 `--fit` 时，即使审计正常完成，报告也会列出 `fit_not_requested`，整体状态为 `historical_data_insufficient`，退出码为 1。应同时检查 `gaps` 与各候选的 `unavailable`。

`study_history` 按已发布日历逐日读取价格，保留 120 或 251 个前置交易日和标签所需的后续 5 日。信号时点为上海时间 15:00，证券身份、财报及事件均核验当时可见性。公告资料首次核验摘要失败或读首日时切换发布，会丢弃该来源并标记整轮不可拟合。首日交付之后资料发生变化则中止。仅在同一次作业和同一发布内复用已核实的公司资料可见时间和同一时点全体无财务记录的查询结果，仍校验发布。证券总体、前收、历史限幅、当时复权版本或盘中锚点缺证时，报告逐项列出。

`research-models` 开始时按上海时钟核验一份当前行业发布，按价格总体投影后固定给 D25。登记和输入摘要绑定该分组，报告的 `d25_industry_grouping` 列出发布日期时间、发布和内容摘要、覆盖及缺码数。当前映射失效时 D25 不改用历史分类。逐日历史行业资格和 Tomorrow 仍只认当时可见证据。研究的资格与过热过滤会改变建模总体，不能由个股特征对照推断与正式训练全量逐值相同。

研究端将历史估值与原始交易、信号资格及未来标签分开。D25 各档和 Tomorrow V5 的模型历史按市场日历保留位置。窗口开头需要前收时，仅对相关代码在同一发布内向前查找，核验市场日有记录、上市区间及价格有效性，再按原日期正序对齐。整日无行、无效交易、单侧缺价及研究端排除的重建价格不延续前收。个股缺行、未知缺失与推定停牌可用前收估值，确认停牌优先用自身有效估值。估值不补来源昨收、不证明成交，也不补标签。无拟合审计按档列出恢复特征、上市不足及复牌数。D25 分行业拟合按折列出行业样本、正例、有效日数及未获模型的原因。拟合先验仅计算实际建模的行业，合计有效日期必须覆盖拟合分区。

因子每组至多四列。行业和市场环境按过滤前有效总体计算，个股排名和残差按过滤后总体计算。20 日滚动统计只使用成熟标签，另隔离 5 日。

离线 V1 的逐日标准分和百分位 Logistic 先对当日特征可计算的股票做截面变换。整体均值和尺度只从拟合期的可计算样本取得，校准和评价沿用该尺度。缺未来行情的行参与特征变换，只有已知标签行参与监督拟合、拟合命中率和校准。拟合、早停或校准有整日缺少有效标签时，在拟合前拒绝本折。校准还须逐日核实有对应的有效预测，评价期保留待结算股票。

`research-models --fit` 每档每策略保留一个基准和至多三个挑战项。`--trials` 最多指定三个不同的试验键，与 `--algorithms`、`--window` 互斥。配合 `--features` 时须选中 `features` 试验。CatBoost 属于可选依赖 `study`。

日线研究按价格发布序号固定每股最近一次明确的来源。腾讯交易行缺昨收时，在内存中使用同股上一市场交易日的未复权收盘。前日须在上市区间内、有完整非重建行情且成交量额为正。连续日期复用刚读过的上一日，窗口首日和不连续日期只对需要的股票读取紧邻前一日。来源未知及其他供应商不替代。报告逐日和汇总列出来源缺失 `raw_preclose_missing`、腾讯替代 `tencent_previous_close_used` 和仍不可用 `preclose_unavailable`。替代价不写回历史，不用于 Tomorrow 次日原始涨幅复核。

默认 `research-models --fit` 按开发期实际涨跌分布运行，三类日数在读取开发期输入时一并统计。即使某类不足 40 日也保留所有日期、拟合及逐日对照，报告 `development_regimes.sufficient=false`。此时模型比较仍在推断中保留 `regime_days_insufficient`，不能认定收益改善或自动进入独立确认。限定开发期时仅传 `--dates` 指定开发日期，不登记确认。

只有显式加上 `--fit --confirm-days N --require-regimes` 时才使用提前停止的预检。同一作业内各档和两策略共读开发期信号，按 c 第 15.2 节计数。任一状态不足时保留登记和分折，跳过完整构样、拟合、收益及确认。此时 `development_regimes.signal_only_no_labels` 为真，标签统计留空。通过预检后还须核实完整扫描与预检的逐日市场状态一致。

日线研究保留原先登记的固定对照，便于与换窗前的结果比较。正式训练使用第 6.1 节的配置。

| 档位 | 基准拟合日数 | 可登记窗口 | 未指定试验项时的对照 |
| --- | ---: | --- | --- |
| V1 | 750 | 500、750、1000 | 等权、去风险、滚动权重 |
| V2 | 1000 | 750、1000、1250 | 近期权重、CatBoost、扩展特征 |
| V3 | 750 | 500、750、1000 | 两种排序截断、多级标签 |
| V5 | 61 | 61、120、250 | 历史对照另比较 120 和 250 日，均为 60 步、18 轮 |

显式试验中，V1 具名交互按登记列计算，V2 双树和辅助目标限 Tomorrow，V3 可单独选择 RankGLU。`--window` 必须是所选每一档都登记的窗口。

#### D25 V5 窗口和序列收益对照

单独运行 `.venv/bin/python3 scripts/tools.py training models d25-window-study -- --config <runtime.json绝对路径>`。可在 `--` 前加 `--report <仓库外新文件>`，在 `--` 后加 `--progress-file <仓库外另一新文件>`。开始读历史前先加载 V5 研究网络及依赖，导入失败返回 `d25_window_network_import_failed`。并行修改源码时用同一份固定源码运行整次研究。只读已发布历史、公司资料和当前行业，先登记发布摘要、训练实现、试验项、分区与内存预算。同一进程依次拟合，限时 3 小时，外层另留 60 秒。只在内存中构样和拟合，不加载或写入生产模型。

此处为历史 V5 研究设计，当前研究入口禁止拟合 V5。固定开发期 2025 年 3 月 27 日至 5 月 13 日共 30 个交易日，保留末尾至少 200 日及标签隔离。目标固定为第 2 至第 5 个交易日相对信号日的平均涨幅至少 1%。以 120 日 TCN 为对照，依次试 61 日、250 日和 120 日去序列。四组共用一次 250 日构样，短窗口按市场交易日取末段。早停预留 20 日、校准 20 日和评价日相同，分区间各隔 5 日。每行业至少 5,000 个拟合样本，两类标签均须存在。各组独立拟合 10 轮，分别校准，拟合器看不到校准和评价标签。

去序列试验 `tcn_no_sequence` 仅供 D25 V5 使用。用同一批通过序列完整性检查的股票，在归一化参数估计、训练和预测时将批次副本的 60 步 × 6 列历史清零。保留五列辅助特征、网络和随机种子。这样可单独检查序列数值的贡献。普通 `research-models` 的默认对照仍是 61 日，单行业 `--v5-window-comparison` 仍只看组内诊断。

报告位于 `checks[0].summary`。`windows` 列出各组分区起止和日数。`d25_industry_grouping` 标明按当前行业分组回测，缺行业保留缺口。构样末日、每次拟合后和出报告前核对行情、公司、当前行业发布及研究实现，变化或过期时终止。内存申请按本机可用预算和 3 GiB 中较小值限制。

- `industries` 分行业列出过热前合格、进入模型总体、可评分、入榜、命中、待结算与相对对照的换入换出席次。`comparison.arms` 分列缺特征、缺模型、板限、名次落后和选席，另列共同已结算股票的 Brier 差和各自拟合期常数基准。
- `seats` 按入榜顺序列每日代码、板块、行业、达标概率、命中和涨幅。候选的 `seat_changes` 逐股列出两侧名次及退出环节。`priced_heads` 分别以榜首、前三和六席满员且都有价格的日期为分母。`common_coverage` 对当日双方均能评分的股票重算百分位和板限，保留原合格总体等权基准。
- `seats[候选].industry_changes` 核对两侧日期、行业、共持股结果与换入换出名单。按全期及发生换席的行业列出两侧席次、命中、待结、缺价及收盘跌幅至少 5% 的席次。每侧把逐席扣费后涨跌幅加总，除以评价日数乘以六的总席位数，空席贡献零。换入减换出的 `delta_net_pct` 表示该行业对固定六席日均净收益差的贡献，单位为百分点。20／50 bp 分列，100 bp 只作压力测试。任一换席缺价时该侧贡献及相关差值留空。共持股抵消，这项分解不证明相对市场的净超额。
- `common_coverage.no_overlap_dates` 列出两侧可评分股票没有交集的日期。原始逐日记录保留，只有存在交集的日期进入共同覆盖的两组汇总和配对。缺日不计空仓、零收益或未命中，连续未命中和相邻换手从缺日后重新计算。存在缺日时，共同覆盖的全期平均换手及累计超额最大回撤留空。
- `common_coverage.fixed_six_attribution` 依次把对照限制到共同覆盖、在共同覆盖内改用候选排序、恢复候选全部覆盖。三段变化之和等于候选减对照，分别列固定六席命中率百分点和三档成本后净超额之差。任一日无交集或四步中有待结席位时不报全期分解，超额另要求价格和基准齐全。分解依赖这条路径，不能单独证明因果。
- 各组按过滤后总体计算残差并选席。另在评价日按过热和公司否决前总体重算残差，由同一模型预测，单独比较按 20 bp 净超额计算的 `full_population_net_return_ndcg_at_6`。全体特征不齐、预测或基准缺失、理想值为零时留缺口。任一侧缺日，两侧全期均值和改善判断均留空。`comparison.arms` 逐日的 `ndcg_at_6` 仅描述可评分股票的二元命中排序。
- `seat_summary` 按 20／50／100 bp 分别统计全期固定六席和实际入选股次的成本后收益，空席贡献零。待结算或缺价时不报全期收益，持仓日基准不全时不报全期超额及回撤。另报空席、换手、连续未中及收盘收益代理跌幅至少 5% 的情况。`comparison.paired.overall` 只在双方均满六席的日期配对，分别列出已结算、有价和有超额的天数。统计推断保留全期缺证。

共享构样要求最长拟合窗口的每个交易日都有有效训练行，整日缺样本会终止本轮。构样成功后，拟合失败的候选保留原因和 Holm 检验名额。30 日不足以满足每种市场状态至少 40 日，日线收盘价模拟不能证明盘中可成交或授权切换。

#### D25 V2 和 V5 跨行业校准诊断

使用 `.venv/bin/python3 scripts/tools.py training models d25-industry -- --config <runtime.json绝对路径> --profile v5`。V2 单独传 `--profile v2`。需要留存时在 `--` 前指定 `--report <仓库外新文件>`。以当前加载器核验模型、目标和实现身份，使用工件绑定的行业映射和匹配的已发布价格。读取模型时短暂获取发布锁。临时目录构样，不拟合行业模型，不写入生产样本和模型。内部限时 90 分钟，外层另留 60 秒。

沿用工件的校准、隔离及验证日期。V2 默认依次为 18、5、18 日，V3 为 20、5、20 日。仅为复用构样时序保留末个拟合日及前置历史。校准和验证均按日期重建完整残差总体，再按行业模型覆盖取可评分行。两组对同一批股票打分，待结算股票参与排序。校准已知样本数、正例数和平均概率，以及验证总体、已知标签、已评分日期、已结算预测数、正例数和 Brier 与工件核对。概率均值和 Brier 的绝对容差为 1e−7，核对通过只说明汇总复现。

对照使用原概率。候选只用校准期，每行业每天在已结算股票上分别算实际命中率和平均预测概率。两者按日等权，各加入相当于 20 日的全局先验（全体正例数加 0.5，除以全体已结算数加 1），取收缩后实际与预测的对数几率差。验证期将该差值加到原概率的对数几率上。没有校准证据的行业报告 0 天，偏移为零。两组保留原来无法评分的行业缺口。

报告在 `checks[0].summary`。按日计算同一行业内及跨行业的达标与未达标股票对，AUC 按配对数加权，同分计半。按达标概率百分位、同分代码升序及每板最多四席选六席，报告换入换出、命中、待结算和行业占席。该对照未重放完整荐股资格、公司、动作和交易成本，不能证明真实收益或启用候选。

<a id="sealed-d25-coverage"></a>

#### 如何核对 D25 各行业的模型覆盖和前置历史

先用[开发日对照](#d25-history-audit)判断同日股票增减会影响哪些特征。再用下面的命令核对**符合当前合同的已发布模型自己的完整拟合期**。每档单独执行一次，`CONFIG` 是配置文件绝对路径，`SAMPLES` 是仓库和活动数据目录外的封存副本根目录，各档子目录内保留 `samples.sqlite3` 的原修改时间和配套 `complete.json`。

```bash
.venv/bin/python3 scripts/tools.py training models d25-industry -- \
  --config "$CONFIG" --profile v2 --sealed-samples "$SAMPLES/v2"
```

V3、V5 同时替换档位和样本目录。V3 只支持封存模式。工具按模型绑定的历史、行业、训练设置和原日历重算样本身份，核对文件摘要、表结构与日期分区。任一身份不符、验证缺评分日或公布指标无法复现都会停止。指定封存目录后不会重建样本或运行行业偏移实验。

| 在 `checks[0].summary` 依次查看 | 判断依据 |
| --- | --- |
| `coverage.partitions` | 每个分区的 `all` 含无模型行业，`covered` 只含模型覆盖范围。分别列全部、标签已知和达标股日。V2、V5 按行业核训练期已知标签行数及正负类。V3 全市场按日分组，早停另列。 |
| `coverage.industries` | 同股 T 前 N 个市场日内有封存样本，即使当时标签待定，也可证明 T−N 的历史存在。否则查同源行情。市场日历或上市窗口不足直接拒绝该封存样本，无法单独证明的估值只保留在上界。V2 默认取 N＝36，V3 取 N＝61，V5 原序列已要求 61 个前置日。 |
| `prior_lower/upper` 与 `covered_lower/upper` | 前者按完成日证据统计，后者再按各自训练行数重判行业门。核对 `lost_industries` 和 `uncertain_industries`，并检查各分区是否有日期失去全部已知标签。只表示样本与行业资格范围。 |
| `published` | 用原特征和原模型逐日预测，V3 按原始排序分，其余按达标概率选席。每板最多四席，待定参与选席。固定分母含空席，预计命中只累加已知标签席位的概率。验证期 Brier 只看已评分且已结算的股票。 |

见[同源复核结果](f_人工审核.md#sealed-d25-results)。收紧窗口后须重算同行特征并另验拟合、校准和独立收益，不能把原模型六席当成改动后的结果。

<a id="d25-listing-impact"></a>

#### 如何核实上市窗口不足一天对验证总体的影响

在[封存复查命令](#sealed-d25-coverage)末尾加 `--listing-impact`。每档使用同批原模型及其封存副本，先核文件、内容摘要、模型绑定、验证日期和分母。验封后只分析验证分区，不重新拟合、打分、校准或做换席实验。它与 `--rank-returns` 分开运行。

先在移出任何股票前，按日期、行业将 `samples` 与 `sample_statistics` 对账。`rows` 计全体，`target_d25_class` 的统计值计标签为 0、1 或 2 的股日。某行业全待定时只应有 `rows`。任何一组缺失、多出或数量不符，都停止检查。

1. **核成员。** 在 `checks[0].summary.listing_impact.daily` 逐日读 `before`、`after`、`removed`。V2 默认取 N＝36，V3 取 N＝61。上市日恰在 T−N 可保留，晚于 T−N 则与当前合同冲突。少一天时保留诊断影响量，`short_listing_rows` 非零即拒绝通过。上市更晚直接拒绝。V5 原序列已要求 61 个前置日，作为对照不再多扣一天。待定和无行业模型的行都参与计算，`uncovered` 是原总体中没有模型的行，`removed_uncovered` 是移出且无模型的行。
2. **核价格。** 只在成员变动日取同源 T−5 与各动量期限的可比收盘。分段读取时各段独立对齐。遇到停牌或缺行且缺前值，先补读前 2 个连续交易日，仍缺再扩至前 20 日。每轮合并重叠区间，逐个起点按自身窗口对齐。20 日仅是本次检查的读取上限。不得跨未读日、上市边界或无效成交沿用旧价。看 `initial_gaps` 区分原始状态，`prefix_dates` 只计原请求之外新增的不同交易日。
3. **核输入。** 按原板块、行业和封存的 20 日平均成交额重算原总体的动量残差及 V2 市场均值。原列必须逐值复现，再以同一原始动量重算保留组。未变动日沿用封存列。`residual_changed` 按生产矩阵的 `float64` 每股日最多计一次，不能与市场均值变化数相加。`other_industry_residual_changed` 只数当日没有移出成员的行业。整日缺失、仍缺价或原列不符时检查失败。只有通过封存及前后发布核验，才保留 `validation_listing_members_only` 下的成员与标签证据，不输出残差结论。
4. **核范围。** 上市时间只能解释一类移出原因。须与同身份完整复查的 `prior_lower/upper`、`covered_lower/upper` 核对行数、已知和命中，不可把行情缺口算作新股。对比 V3 保留组与 V5 时，还须先核历史、行业、验证日期及目标，再逐日核代码顺序摘要 `members_hash`、板块／行业／均额／两列收益输入／标签摘要 `facts_hash` 和含重算特征的 `features_hash`。V5 只取五列辅助输入，三项一致也不能推断两档的序列、行业门或预测相同。

参阅[共同股日复查](f_人工审核.md#d25-listing-impact)与[30 日研究的不同分母](#d25-history-audit)。

<a id="d25-rank-returns"></a>

#### D25 榜首的落差出在原始排名，还是板限递补

在[原模型封存复查](#sealed-d25-coverage)命令末尾加 `--rank-returns`，逐档查看 `checks[0].summary.rank_returns`。先把报告中的模型、输入、行业、样本摘要和验证日期与要复查的那一批核对。模型已更新时须使用与原样本匹配的隔离副本。工具不会自行寻找替代模型。

| 比较顺序 | 如何解读 |
| --- | --- |
| `first_six` 与 `next_fourteen` | 每天按原分排序后，先比较互斥的 1–6 名与 7–20 名。`daily` 列边界同分和各席原名次。再读每板最多四席的 `selected`，其中可能已有 7–20 名或更后的递补股。 |
| `same_board` 与 `selected` | 每个原席按次序从 7–20 名里挑同板、未入选、尚未用过的第一只。无匹配就留原股。原名次按原席位置对齐，可逐日复核换入、换出。 |
| `diversified` 与 `selected` | 独立从原席出发，保留各行业前两席。仅尝试替换同业第三席及以后的位置，仍限同板，换入行业加入后不超过两席。缺配保留，故仍可能集中。`unmatched` 只数尝试后未能换出的席位。 |
| `paired_delta` 与 `paired_industries` | 前者是试验组减原组的逐日等权差。两组都满额且全有价的日期才参与。换席的行业净贡献也只取这些日子，扣各自成本后除以（配对日数 × 6），每档成本均可加回总差。剔除贡献最大的一日或一个行业只作归因，不重新选席。 |

排序与换席均不读取未来涨跌。按同源市场日历复算所有已评分股日的标签，包含待定。任一股日与封存标签不符即停止。收益用小数，`gross` 取 T+2 至 T+5 四个可比收盘相对 T 收盘的涨跌幅均值，`net` 每席扣一次 20、50 或 100 bp。`hits` 依原目标逐席判，`at_target_days` 判当日整组均值。`drops` 统计扣费前均值 ≤−5% 的已知席位，`known_drop_sum` 是这些席位的涨跌幅之和。`worst_known_mae` 只用 T+1 至 T+5 五天低价齐全的席位，起点为 T 收盘。

日内各组按实际行数计算，遇待定保留名次和分母。整段有空位或待定时整段均值留空。已结算评分总体仅供比较当日背景。未复原盘中准入、成交和完整同期基准，不能据此认定真实可交易收益或净超额。见[三档复查与停止判断](f_人工审核.md#d25-rank-returns)。

#### D25 V2 树模型滚动诊断

全市场树以行业作为分类特征。`lightgbm_market` 对各行等权，`lightgbm_recent_market` 对较早样本按每 250 个市场交易日减半再归一到均值 1。`lightgbm_recent_125_market` 和 `lightgbm_recent_500_market` 仅改变半衰期。`catboost_market` 按日期顺序拟合。这些候选只在研究中显式选择。正式 V2 仍按行业独立拟合 LightGBM，V5 的 TCN 与训练轮数不变。

在安装 `study` 可选依赖的环境中，用 `.venv/bin/python3 scripts/tools.py training models d25-tree-comparison -- --config <绝对配置路径> --samples <已封存的诊断样本目录> --prefix <仓库外独立目录>` 复核最近五折。计算时限三小时，外层进程另留一分钟用于启动和交付报告。统一报告的 `checks[0].summary` 包含样本身份、重叠行数和 `folds`。指定 `--report` 时放在 `--` 前，报告须与两份样本目录和配置文件分离。样本目录使用活动数据目录外的 D25 V2 完整副本，保留清单、内容及文件修改时间。程序核对本机模型、历史、行业及样本身份，首次在新目录补前四个验证窗口（默认 72 日），复跑只读验封。新旧样本交界处另取五日逐列核对。不会重写现有样本或保存模型。

每折以相同的六项单精度特征比较上述三组与分行业 LightGBM。切分按 V2 配置，默认拟合 500 日、隔 5 日、校准 18 日、隔 5 日、验证 18 日。使用各折拟合期已知行业，验证期按未舍入概率降序、代码升序和板块上限固定六席后才核算标签。标准输出按各自可评分范围和四组共同范围分别给出结果，`rows` 和 Brier 只计已结算行，待结算或缺席的每日命中数记为空。按当前行业分组的近期生产样本回看未重放全部荐股资格、动作、成本和风险门，不用于确认收益或启用候选。

在上述命令追加 `--industry-recency`，单独比较分行业等权 `lightgbm` 与分行业近期加权 `lightgbm_recent`，无需安装 CatBoost。两组每折按同一拟合期执行每行业至少 20,000 行且同时存在正负标签的准入。加权组每提前 250 个市场交易日权重减半，在各行业内归一到均值 1。校准和验证的可评分行逐行比对，有差异即停止。两组各自的命中数保留不完整日的已结算席位。`paired_days` 只比较双方均满六席且全部结算的日期，胜平负按加权组相对等权组的当日命中数统计。

#### D25 V2 全市场近期权重分段回看

`.venv/bin/python3 scripts/tools.py training models d25-market-recency -- --config <绝对配置路径>` 只读已发布日线和公司资料，以当前行业分类回看历史。固定 2023-04-28 至 2024-07-24 共 300 个市场交易日。前 180 日分三折比较全市场等权与 125、250、500 日半衰期，间隔五日后，后 115 日分两折只复核预先选定的 250 日和等权。日期必须在开发范围内，末日 T+5 必须早于原开发期。两段都不承担独立确认。内存准入上限为 3 GiB，运行时限六小时。

命令默认向标准输出交付统一报告，结果在 `checks[0].summary`，执行完成不表示候选达标。需要保存时在 `--` 前指定 `--report <仓库外新文件>`。长任务可在 `--` 后追加 `--progress-file <仓库外新文件绝对路径>`，父目录须已存在，另开终端用 `tail -f` 查看。首日、每 25 个样本日和最后一日记录已处理日期数、去重后的总日数及累计耗时。每次拟合评估完成也会记录进度。进度文件不记录股票明细，不可覆盖报告、配置和已有文件。

独立研究各折沿用日线研究的 B 组过热门、750 日拟合及 20 日校准。LightGBM 不使用预留的早停段。同折共用六项特征和行业分类，分组独立拟合、校准。拟合期未见的行业不评分。各组按达标概率百分位选六席，校准和评估的可评分范围必须相同。跨折按信号日期去重后顺序扫描，报告的 `sample_days` 统计实际构样日期数。相邻交易日沿用每只股票按配置回看窗口中重叠的部分，跨日缺口或新上市时按日历重新取齐。

相邻折沿用重叠拟合行。后续折仍需使用的其它日期只缓存数值特征、市场状态、行业和结算输入，计入内存准入，最后一次取用后释放。当前折的隔离日不得进入本折矩阵。每折按自己的拟合期重新编码行业，独立筛选已结算行，评分前遮蔽校准和评估的标签与收益。跨折核对价格及公司资料的发布身份，作业结束不保存缓存。历史读取和特征准备耗时归入首次构样所在折的等权组，比较模型计算耗时单看 `scoring_seconds`。

标准输出只含汇总。按当日过热门前合格股票的平均涨跌幅划分下跌（≤−1%）、中间和上涨（≥1%）三种状态。`settled_days` 要求双方各六席全部结算，`priced_days` 进一步要求两组价格齐全。按每席 T+2 至 T+5 可比收盘均价相对信号日收盘的涨幅扣除 20、50、100 bp 往返成本，先算当日六席均值，再按日等权。超额只计合格总体同样有完整价格的 `excess_days`。缺失不填零。分段描述统计不替代完整日期的配对推断和每种状态至少 40 日的要求。当前行业回填和日线机会收益均不能证明实际可成交收益。

#### Kronos-mini 离线试验

此处保留历史试验条件，当前 `research-models --fit` 不允许 V5。仅当拟合范围含 V5、显式选择 `kronos_mini` 并提供下列五项参数时接入。例如使用 `research-models --fit --profiles v5 --trials kronos_mini`，也可改用 `--algorithms kronos_mini`。默认审计和其他试验不打开编码器。外部预先导出的分词器和冻结权重只在 CPU 推理，输出与 V5 原输入拼接后拟合 TCN。输入为信号日前完成日序列 `float32[B,60,6]`，按开、高、低、收相对昨收的收益率及成交量、成交额的 `log1p` 排列。每批 1 至 256 行，输出为有限的 `float32[B,K]`，固定 1 至 128 列。不下载模型，不保存逐股向量。

- 工件审核须确认分词和编码逐行独立，同一行的输出不随同行样本、排列或批次变化，禁止跨样本聚合和跨批保留状态。拟合、校准和评价时按信号交易日分批调用编码器，再按原顺序合并回训练或预测批次。只接受可直接转换为 NumPy 的稠密张量，同一研究内所有折、行业和策略共用固定列数，输出不符时拒评该候选。
- `--kronos-encoder` 指向至多 128 MiB 的 TorchScript 普通文件，`--kronos-probe` 指向至多 4096 字节的 UTF-8 实测 JSON 普通文件。均用仓库外绝对路径。两份文件各自提供独立审核并固定的原始字节 SHA-256 小写十六进制值，分别使用 `--kronos-sha256` 和 `--kronos-probe-sha256`。只接受已核实来源的工件，摘要一致仅能证明字节未变。
- `--kronos-cutoff YYYY-MM-DD` 是权重和分词器所用预训练资料的最晚日期，须早于本候选所有折的首个拟合交易日。实测 JSON 只含 `encoder_sha256`、`cutoff`、`device`、`threads`、`batch_rows`、`cpu_seconds`、`peak_rss_bytes` 和 `disk_bytes`。前两项须匹配独立登记，实测环境固定为 `cpu`、单线程和 256 行。单批 CPU 秒数须为正有限数，峰值 RSS 和工件实际文件字节数须为正整数。
- 组合根先核验实测记录。研究登记绑定两份摘要、截止日和实测数值，不登记文件路径。候选内存预约另计实测峰值和两份工件读取缓冲。通过预算和日期检查后，才限量读取编码器并核对长度与摘要，直接从同一份已核验字节加载。证据缺失、不符或超预算均拒评。合成编码器接口验证不证明真实权重、实测来源、质量或性能达标。

#### 日期隔离与资源预算

预留末尾至少 200 个交易日，另隔离 5 日，避免 D25 结算进入留出。`--folds` 取 1 至 12，默认 1。每折按拟合、20 日早停、校准、评价排序，相邻分区至少隔离 5 个交易日。校准比较 20、60、120 日与保序回归。评分器无法读取校准和评价标签。先固定候选集合再做配对统计，失败项保留 Holm 名额。`research-models --fit --confirm-days` 从开发期末尾留出独立确认期，隔离后两段均须足够分折。先固定通过的单项，再按每类首个通过项形成组合，至少两类才组合。

同批按候选顺序预约内存，预算取资源设置、当前可用容量与 3 GiB 的较小值。超预算拒评并保留需求估算。V1 进入拟合前释放行情窗口和当日总体，按构样与拟合两阶段的较大需求加上两个阶段共用的矩阵、预测及工作区预约。V5 按同股相邻信号在交易日历上的间距存放 60 步序列，重叠部分逐位核对，保留独立行索引。按各折实际跨度最大值计内存，未固定日程时按不重叠估算。模型仍按最多 256 行还原输入、标准化和拟合。

`research-models` 中V1、V2、V3 的同一候选在相邻折中，仅复用上一折拟合末尾和下一折拟合开头完全相同的连续一段日期，按新折重建行业顺序。早停、校准和评价逐折重读，标签隔离方式不变。需要分折学习本地权重的 V1 单独构样。汇总按折记录历史扫描、样本构造、模型与校准耗时和进程 CPU 秒数。总耗时与原生库峰值 RSS、HDD 读写及实时 P95 仍需同输入独立实测。逐股向量、概率和训练矩阵不写入长期存档。

无附加因子且采用默认本地分的逐折构样，按 V1／V2／V3／V5 顺序，信号日之前 Tomorrow 保留 21／1／1／61 日、D25 保留 251／36／61／61 日，均另含信号日。其他组合按原完整窗口读取。交易日对齐、复牌识别和估值回查不变。V1 只在评价日计算选席本地分，滚动权重所需的拟合期排名单独计算。折内 D25 V1 和两策略 V5 只在核实同股相邻窗口的重叠行情一致后追加新点，跳日、缺行、涉及估值或历史变化时重新计算。缓存限当折，容量按每股分别增加 32 KiB、16 KiB 预约。

### 8.2 正式证据与终端预检

`research-selection --evidence-dir <证据目录>` 读取封存的 `plan.json` 和 `rows.jsonl`。选择与留出都要求不可变候选登记和逐日状态来源证据，读取收益前核对档位、策略、总体、模型、特征、训练、成本及日期身份。日线代理报告不能取得正式留出资格。

`research-terminal-holdout` 使用互不重叠的仓库外绝对目录。用 `--parent-artifact-dir` 指定含 `terminal_parents.json` 的父目录，`--evidence-dir` 指定留出证据目录。两个策略的父凭据必须属于同一档位。登记路径绑定和开启规则见[评分设计第 15.5 节](c_评分设计.md#终端留出预检与防重开)。

配对父凭据的 `population_rows` 每行包含交易日、代码、`board` 和原行摘要。终端每个就绪策略在父凭据及 `plan.json` 分区内均须提供 `board_membership_hash`。从当日发布名单独立取得总体成员，按交易日、代码和板块排序，以 `ResearchRowsHash` 计算三元组序列的摘要。预检先对照两份摘要，实际开启后再核对收益行的成员。没有当日来源时不得用今天的名单补证。

配对与终端证据中，凡以事件树排名并提供 `event_rank_model_hash` 的一侧还须提交有限数值 `event_rank_raw`，其他侧不提供该字段。终端报告同步保存 `baseline_rank_ic`、`baseline_ndcg_at_6` 和 `baseline_top_bottom_quintile_spread`，缺证以空值表达。新研究按当前结构独立封存，旧报告及已开启回执原样保留，不补列、不重开。

| 二选一 | 读取与写入 | 结果边界 |
| --- | --- | --- |
| `--preflight` | 只输出到标准输出。有正式候选才查开启记录和 `plan.json`，不打开收益文件、不预约内存、不写登记 | 双策略核验通过返回 `terminal_metadata_verified` 和退出码 0。仅一项通过返回 `terminal_metadata_partially_verified`，均无资格返回 `historical_data_insufficient`，两者退出码均为 1 |
| `--output-dir <报告目录>` | 重新核验，仅固定获准策略的 `tomorrow.jsonl` 或 `d25.jsonl`，预约工作集并登记成功后读取收益 | 分别写入 `tomorrow/`、`d25/` 和 `cross_strategy/`。预检成功不保证收益行有效、内存充足或收益达标 |

实际开启前先检查三个报告位置，预约内存后再检查一次。已有报告、路径含链接或目录不可写时拒绝开启。无就绪策略时仍可重放同内容的阻断报告。预检查不到开启后的磁盘故障，已登记开启的分区不会因写报告失败而恢复。

## 9. 先测再实施的执行顺序

所有性能基线、候选对照和完整负载资源实测统一由C唯一后台按[g第4.5节](g_施工进度.md#45-codexc后台承接原d全部性能实测)顺序执行，不另设D或第三组执行者。原D历史报告保留原责任与输入身份，不改署名或补签；当前机器、可用输入、暂停条件和欠项只在g维护。

1. 固定真实历史、八头参数、代码、硬件和介质，测首次全训练、样本缓存复用、工件全部复用三种负载。
2. 拆出扫描、对齐、队列阻塞、每档特征、样本写入/封存、矩阵读取、CPU/内存预约等待、全市场或行业达标拟合、校准、评价、发布与收尾。
3. 找出最后完成的一档和真正瓶颈，量化重复计算占比。先做低风险、可证明相同的共享，再比较资源调度和存储候选。
4. 同输入、覆盖、参数、质量、输出语义做同介质交替或夹测对照；HDD与SSD分别测，不能只改配置名。
5. 达标后原子切换实现和全部消费者，再做必要回归和总耗时复测。验证取消、资源归还、失败保留、部分工件、重启复用。

原V1读取回退、Parquet候选及V5质量失败依各自输入保留。当前状态和不同负载的真实结果见[g第4.4节](g_施工进度.md#44-任务c输入正常训练及工件交接344347)及[g第4.5节](g_施工进度.md#45-codexc后台承接原d全部性能实测)。

长任务进度还要面向日常操作：当前阶段、真实行/日期/行业/头的单位、已完成工作、预约等待和心跳。未知总量不显示假百分比；软件资源目标和实际宿主硬限制分别报告。

### 9.1 三种负载与可复用的测量入口

以下是三负载测量合同，实际运行状态和结果只记g对应阶段。每次在同机独占测量窗口固定代码提交、配置摘要、发布快照/日历/总体、模型与样本状态、实际磁盘类型和宿主限制；配置写ssd不是设备证明。历史默认从仓库外冻结副本读取；显式选择下述已发布历史只读模式时，可以直接使用配置指向的历史，不复制整套价格文件。训练输出始终使用新建且与历史不嵌套、在项目和活动数据之外的仓库外目录，不清空活动数据或当前模型。

已有`training_alignment`内部worker支持`--published-history-read-only`和`--sample-cache-transfer hardlink`，统一入口的参数由A按P61维护，338已交付对应训练参数与路由。前者只接受配置指向的已发布历史，真实训练继续取得原历史/档位锁；诊断边界强制源目录的SQLite连接使用`mode=ro`，将到期提醒查询的`persist`改为false，实际拟合函数保持原样。整次测量前后核对源快照及catalog/价格/参考文件、非空WAL和`.sha256`发布凭证的身份、大小、mtime与ctime；等长改写后恢复mtime仍算变化，凭证为符号链接或非普通文件明确拒绝。变化后报告不可比，不写源库或切换模型。只读模式的这两项守卫在报告中明确标记，不把它写成无诊断干预的产品整链。

硬链接选项只连接本轮隔离准备目录中的合法封存样本，不能连接活动样本或模型；失败明确报告，不隐藏回退为复制。目标执行真实重新拟合及成功清理，前后用流式摘要核验保留的源缓存不变；单列`linked_bytes`，`copied_bytes`必须为0，V1仍不适用。成功核验后仅释放本轮受管准备样本，报告保留前后摘要与释放标记，下一轮不累积整套缓存；发现未知对象先全量拒绝，不删除任何准备样本。该选项减少诊断额外副本，不改变生产样本生命周期或模型参数。资源报告采样文件系统开始及最小可用字节；它包含同盘其它进程的占用，不能冒称本作业精确文件峰值。

隔离历史复制通过SQLite在线备份携带已提交WAL内容，只复制catalog、年度价格及catalog绑定的`company_st.sqlite3`参考，不要求下载准备使用的`industry.sqlite3`缓存。复制前验证源catalog与价格库已有的发布凭证，缺失或损坏直接拒绝；复制后仅为本轮新建副本生成与备份字节匹配的凭证，不补签源文件。前后核对源文件签名及发布/参考身份，副本必须能由当前训练读取者读取；复制、源校验和副本封存共用同一deadline，报告分别列出数据库和凭证数量。

| 负载 | 输入状态 | 必须证明 |
| --- | --- | --- |
| 首次全训练 | 新输出目录，合法历史和原参数完整 | 四档八个策略模型均需训练时，分别核对 Tomorrow 至少一次、D25 恰好一次价格扫描，总次数与行数等于两策略之和；同时记录结束时点、质量、总墙钟和峰值 RSS |
| 样本复用后拟合 | D25 V2/V3/V5相同有效封存样本，模型确需训练 | 仅从封存样本读取，单列矩阵/序列/拟合成本；V1记不适用。准备该负载需显式隔离布局，不能删除活动模型 |
| 全工件复用 | 同配置/输入，八头工件合法 | 原始价格扫描0次、拟合0次、原工件身份/拟合时点不刷新 |

现有`tools.py training resources performance`由`scripts/training/commands.py::BuildCommands`调用 `BuildTrainingBenchmarkCommands`，继而运行 `training_alignment`；不能仅看profile映射就判成无完整训练。它支持串行前/并行/串行后夹测，或指定隔离baseline checkout作基线前/候选/基线后；子进程的 `_train_once`调用 `ExecuteSelectedTraining`，初次与重复训练会检查八头可读、复用、数值/指标指纹及源身份未变。

D25 生产训练成功后会清理封存样本，样本复用负载对应的是失败后合法保留的缓存。该入口在首次及全工件复用后，用独立准备目录构造V2/V3/V5的这一状态：仍调用真实训练编排，仅在准备期间于拟合入口注入明确失败，核对三档均完成样本封存及覆盖检查、各自恰好到达一次拟合入口、没有生成模型，并恢复原拟合函数。准备报告明确标为故障注入，不能算作正常训练成功，也不计入首次或复用拟合耗时；取消、缺依赖或未到拟合入口不能当成准备完成。

随后把准备目录的`samples.sqlite3`与`complete.json`复制到新的隔离子目录，核对摘要、大小及修改时间，不复制模型，调用恢复后的 D25 三档真实训练用例。报告分别保留准备运行、复制核对和重新拟合的耗时及失败原因；复用拟合必须证明原始价格扫描及读取均为0、模型确实重新拟合、输入身份和模型数值/验证指标一致。准备目录的源封存样本保持不变，复用目标样本在成功后按生产合同清理，不要求成功后仍保留缓存。V1没有封存样本缓存，明确记为不适用，不补造样本命中。

每次训练调用另外采样当前进程的RSS与操作系统线程数，并记录进程CPU时间及`/proc/self/io`物理读写字节差。采样周期0.25秒，峰值是观测下界；线程数包含一个诊断采样线程，不能证明原生线程实际忙碌数量。三个负载及额外准备在同一进程内执行，后续RSS可能包含前一负载保留的内存；整进程峰值单列，不能当成各负载独立峰值。操作系统缓存未主动清空，准备扫描、复制及摘要核对会预热输入和样本，报告保留这一条件。

CPU/内存预约、队列与源批读已有第6.4节计量，但真实全量分段基线、实际拟合重叠及原生线程利用率仍须实测；`stage_seconds`或采样线程数不能替代。重放的工件/报告指纹一致也不等于独立输入上的全部预测回放一致。历史准备复用同一诊断模块的SQLite只读在线备份能力，镜像 catalog、年度价格分区及 catalog 绑定的 `company_st.sqlite3`，备份前后核对发布输入身份；备份超时或来源变化不产生成功凭据，不能将目录存在当作冻结完成。实现与实测状态只记g中的对应阶段。

长作业在显式`work-root/workload-checkpoints/`逐段原子保存`initial.json`、`all_artifacts_reuse.json`、`sample_preparation.json`、`sample_refit.json`及`sample_reuse.json`，只写实际已返回的步骤；后续中断不删除已保存结果。初训未完成时不生成复用文件，V1仍没有样本重拟合步骤。每份使用`training-workload-checkpoint`，`audit_state`始终为`pending_final_source_and_reuse_audit`，性能/生产授权均为false；它保留局部事实，不替代整轮最终报告。审核须同时绑定该作业冻结清单、配置/输入/模型身份和最终源稳定性、数值及零扫描复用核对；缺最终报告时继续保留未验。目录/文件符号链接及既有同名报告会被拒绝，不覆盖旧证据。原子落盘发生在对应训练/准备返回之后，工具总墙钟包含其开销，比较仍须统一工具版本和计量口径。

已注册的 `scripts.training.jobs.training_alignment` worker 可显式加 `--measure-sample-components`。封样检查点逐档报告窗口特征、截面与标签、SQLite 样本追加、准备索引及提交的墙钟和线程 CPU。SQLite 追加包含样本编码和统计，封存仍读原封存阶段。各档并发，耗时分别解释。此开关用于定位，正式性能对照使用默认计量。

### 9.2 P61训练检测清单与A交接

公开命令与现行参数见[工具说明](../scripts/README.md)。A归口公共入口、执行和报告，C维护 `scripts/training` 的不可变参数、校验、命令构造及训练worker。旧路径与逐调用者清点见 `git show 32ba049e:docs/e_训练设计.md` 第9.2节。

隔离比较显式绑定历史／配置／样本根、档位、基线检出和独立输出，保留期限、取消及失败／不适用状态。区分纯检查、合成写入、真实隔离拟合。内存检查输出 `tomorrow_training_memory_gate` 供 `ReadTomorrowTrainingMemoryEvidence` 核对重排证据，字段、摘要及身份要求继续适用。

正常入口由唯一组合根调用训练用例。独立验收覆盖零供应商请求、下载断点保全、缺资料明确失败、八头工件、取消归还资源，以及单头／校准／部分落盘失败保留旧模型。各切片实际回执见g原325／333／334／337／343–347。

### 9.3 V1/V5专项数值与相对质量验收

D25 V1 检查具名列的 float64 位模式、负零、缺失标签及按日期和代码的行序。跨批取消或非法值失败后须关闭映射。V5 核对宽列与重叠序列、行业读取和 TCN 拟合批次的数值、顺序及异常退出。功能验证不替代 C 后台的完整负载性能实测。

`scripts/training/models/v5_lite.py` 的 `--quality-only` 模式跳过内核性能探针。`--reference-config` 和 `--candidate-config` 固定拟合日数和行业行数门相同的两组 D25 配置。按达标训练行数及行业名排序，在训练覆盖合格、校准和验证均有样本的行业中选择最小、中位、最大三组。各组拟合后分别校准并验证，比较概率 RMSE（Brier 的平方根）和日均 Rank IC。候选 RMSE 不超过参考的 1.05 倍，日均 Rank IC 下降不超过 0.01，三组均通过才形成相对质量证据。失败即停，不以此授予收益或生产资格。

阶段457 前的 V5 默认与后台方案均为10轮，当时 `training.json` 设定120个拟合日、每行业5000行、8通道、float32、批量256和 `compute_threads=2`。旧质量实验使用1线程。30轮恢复/参考运行已撤销，当时未启动该轮作业，旧30轮报告保留。C27 的10轮 D25 未过当时的相对质量门；10对10不能补签，也不在同一确认区继续调参。历史 HDD 诊断使用本机独立样本，SSD 保留原质量结论。介质与作业状态见 g 的最新接续记录。

已有诊断封存样本直接以--sample-root配合--quality-only使用，不传--prepare-samples，不从完整历史重新生成，也不改旧清单/生产者身份以迎合新实现或拟合配置。显式输入须按当前 SampleFormatId、split、源清单摘要及只读复制保护核验，报告保留原来源身份；这不授予新普通训练缓存的复用资格。双副本和缓存使用仓库外独立目录并核对实际设备/文件系统；/tmp是否tmpfs必须逐机核实，不以路径名判介质。质量结果和完整全负载性能分别记录，争用观测不当性能通过。

`--largest-only` 使用显式候选配置、封存样本和新的仓库外工作目录，选择 D25 训练行数最多的合格行业。拟合一次后编码和严格解码 TCN，逐批检查验证期预测有限且重载前后精确相等。该模式输出独立诊断，不能发布正式模型。

该模式跳过内核探针和相对质量比较。`--cancel-after-batches <正整数>` 在指定训练批次完成后协作取消，未抵达取消点明确失败。取消时 `fit_completed=false`，不能计为成功拟合。数值和取消两种检查均须复核输入身份及清理边界。

缺少封存输入时显式使用`--prepare-samples --sample-root <配置samples下的独立子目录>`；`--prepare-only`只准备输入，并明确`quality_evidence=false`。`v5_quality_samples.py`复用同一生产日历/对齐/特征/标签/切分owner，只读已发布历史，在历史及V5训练锁内构建独立诊断身份的封存缓存，保留`samples.sqlite3/complete.json/quality-input.json`供后续复核。正式窗口前的因果预热也报告物理行进度并检查预算，所有源迭代器由调用者关闭。已有目录身份或摘要不符时保留现场并拒绝；合法封存缓存可显式审计后零扫描复用。

质量比较只在新外部工作目录创建两份快照，先检查空间、源文件/完成标记身份、修改时间与ctime，校验两份摘要后再按相同日期读取；源样本及活动模型保持只读。Torch设置在比较退出时恢复，快照仅按确切文件名清理，源缓存和报告保留。执行仍经过唯一`tools.py`入口的已注册内部worker，高层参数解析及统一投影由A拥有。实际命令、冻结实现、输入及配置身份、功能和真实质量结果按 g 原阶段记录。
