# 文档导航

打开 [A 股研究看板](index.html) 可离线阅读六篇文档、播放业务流程和搜索全文。直接在 HTML 对应篇章维护正文及图表。删除前的 Markdown 原稿可从提交 `6f0fd6a8` 回查。

**先看荐股收益。** 在同一批交易日，扣完买卖成本，固定六席相对合格可交易股票的等权基准表现如何？换方案后，比原方案多了多少净超额，损失和回撤有没有变大？先看[原榜证据](f_人工审核.md#八组收益与重构判断)，再查[独立验收](index.html#c-155-独立验收与一次终端留出)和[待补证据](g_施工进度.md#1-待完成任务)。

安装和日常操作见[根 README](../README.md)。接续工作只看[施工进度第 1 章](g_施工进度.md#1-待完成任务)。[取消范围](g_施工进度.md#其它未完成事项)、[原 P 号队列](g_施工进度.md#原-p-号实测队列)、旧断点和人工审核中的历史建议仅供回查。

## 收益研究图解

| 先问什么 | 放大看图 | 查证据与口径 |
| --- | --- | --- |
| 跑赢基准就值得换方案吗 | [01 · 同日配对](diagrams/paired-returns.svg) | [怎样决定改不改](index.html#a-7-怎样决定改不改) · [逐日复核](review.md#51-荐股收益独立复核) |
| 当时真能用到这份资料吗 | [02 · 时点证据](diagrams/point-in-time.svg) | [跨业务交接](index.html#b-51-跨业务供数与消费者核对) · [四组回放](index.html#c-154-研究特征和各道门的增量) |
| 训练时会提前看到结果吗 | [03 · 标签与日期隔离](diagrams/study-split.svg) | [标签定义](index.html#e-33-日期与标签) · [隔离拟合](index.html#e-81-只读日线研究与隔离拟合) |
| 只有四只入选，收益除以几 | [04 · 六席核算](diagrams/six-seat-return.svg) | [样本、成本与风险](index.html#c-155-独立验收与一次终端留出) · [图 01 第一天的算例](diagrams/paired-returns.svg) |
| 命中更多，平均涨幅就更高吗 | [05 · 八组冻结榜](diagrams/frozen-sample.svg) | [两天的历史样本](f_人工审核.md#3214-原榜漏选和结算可信度2026-12-27)，未扣基准和交易成本 |

## 数据库与字段导航

[按库名找表和列](index.html#b-db-map)　·　[从模型反查输入](index.html#e-training-fields)　·　[从股票去留反查原因](index.html#c-decision-fields)　·　[字段核对记录](f_人工审核.md#field-audit)

**用成交额走一遍。** 从[年库中的成交额](index.html#d-field-daily-price-revision-qfq-amount)出发，可以查到[哪些档位使用它](index.html#e-training-amount)。从一只被过滤的股票出发，先看[流动性门用的是均值还是中位数](index.html#c-decision-amount)，再回到原始列核对单位和时间窗口。

| 想弄清的问题 | 图解，可单独放大 | 直接查字段和代码 |
| --- | --- | --- |
| 谁写库、谁只读，哪个时点能用 | [01 数据库地图](diagrams/database-map.svg) · [02 读写边界](diagrams/database-access.svg) | [库与模块](index.html#b-db-map) · [交接说明](index.html#b-51-跨业务供数与消费者核对) |
| 同一天的价格后来修订过，旧模型用哪一条 | [03 行情关系](diagrams/history-relations.svg) | [发布目录](index.html#d-db-catalog) → [年库](index.html#d-db-prices) → [标签](index.html#e-training-labels) |
| 公告已下载，为何质押仍显示未知 | [04 公司三库](diagrams/company-stores.svg) · [05 正式事实](diagrams/company-facts.svg) | [采集材料](index.html#d-db-company-sources) → [质押原件](index.html#d-field-company-facts-pledge-pct) → [过滤与动作](index.html#c-decision-pledge) |
| 同一份历史，八组模型为什么输入不同 | [06 训练数据流](diagrams/training-lineage.svg) · [07 八组矩阵](diagrams/model-fields.svg) | [行业用途](index.html#e-training-industry) · [特征与样本](index.html#e-db-samples) · [八组输入](index.html#e-training-profiles) |
| 训练和盘中计算是否使用同一口径 | [08 输入对齐](diagrams/feature-parity.svg) | [训练窗口](index.html#e-training-parity) ↔ [盘中推断](index.html#c-decision-parity) |
| 哪些字段影响去留，怎样核对历史结算 | [09 字段与决策](diagrams/field-decisions.svg) · [10 冻结与结算](diagrams/freeze-outcomes.svg) | [决策](index.html#c-decision-fields) → [原榜](index.html#c-db-freeze) → [审计](index.html#c-db-traces)或[结算](index.html#c-db-outcomes) |

## 规划、审查与复验

| 要做什么 | 从哪里开始 | 在哪里查结论 |
| --- | --- | --- |
| 判断一项改造值不值得做 | [总体目标](index.html#a-7-怎样决定改不改) → [需求依据](index.html#h-1-依据和冲突处理) → [方案取舍](review.md#22-工程规划与取舍) | [当前排期](g_施工进度.md#1-待完成任务)与[历史实验](#历史与证据)分开读 |
| 做全工程或变更审查 | [选择范围](review.md#每次如何审查) → [七轮检查](review.md#1-审查顺序与分工) | [报告格式](review.md#91-每次报告使用的格式) · [修复计划要求](review.md#92-从审查发现到修复计划) |
| 核对工程质量 | [模块划分](review.md#21-框架与模块职责) · [命名](review.md#71-命名与可读性) · [测试](review.md#72-测试覆盖与有效性) · [脚本](review.md#73-脚本与工具入口) | 核实职责、调用者、实际断言、执行权限和副作用 |
| 判断提速与收益 | [性能对照](review.md#81-性能对照与瓶颈定位) · [收益复核](review.md#51-荐股收益独立复核) | 分别核[交付预算](index.html#b-10-性能与交付证据)和[收益准入](index.html#c-155-独立验收与一次终端留出) |
| 复核问题是否修完 | [逐项核对方法](review.md#93-如何回答是否全部修复) | 以一次体检为例，分别看[修前反例](f_人工审核.md#修前反例)、[修后复验](f_人工审核.md#修后按原反例复验)和[整体验收缺口](f_人工审核.md#五项核心结果与其它门禁) |

## 按问题查图表

点击图名可单独放大 SVG。第一次了解系统，可先看总览，再沿下载、训练、荐股和评分四张详图阅读。

| 想了解什么 | 放大看图 | 查规则和例外 |
| --- | --- | --- |
| 哪些数据能进入看板 | [01 · 业务架构](diagrams/system.svg) | [数据流](index.html#b-1-三条业务的输入输出和边界) · [模块与依赖](index.html#b-2-模块与依赖) |
| 同一只股票为什么在不同档位排名不同 | [02 · 四档选席](diagrams/selection.svg) | [八组模型](index.html#c-7-第6层达标预测与四档差异) · [六席约束](index.html#c-10-第9层固定六席) |
| 哪一步会消耗一次性留出资格 | [03 · 一次性留出](diagrams/holdout.svg) | [防止重复开启](index.html#c-终端留出预检与防重开) · [命令与凭据](index.html#e-82-正式证据与终端预检) |
| 行情和公司资料怎样采集、核验、发布 | [04 · 下载流程](diagrams/download.svg) | [下载入口](index.html#d-1-两个模块下载什么) · [中断续传](index.html#d-56-普通同步与年度公告补采怎样续传) · [退出判定](index.html#d-11-公司同步与年度补采的退出判定) |
| 如何从历史快照得到各档模型 | [05 · 训练流程](diagrams/training.svg) | [训练输入](index.html#e-1-输入固定双头独立) · [日期与标签](index.html#e-33-日期与标签) · [模型发布](index.html#e-7-缓存复用检查与工件发布) |
| 一轮荐股如何发布，输入失败时显示哪一批 | [06 · 荐股流程](diagrams/recommendation.svg) | [一轮的起止](index.html#c-1-一轮怎样开始和结束) · [动作与冻结](index.html#c-12-第11层动作整批发布和冻结) |
| 本地分如何计算，同分为何动作不同 | [07 · 评分逻辑](diagrams/scoring.svg) | [本地评分](index.html#c-8-第7层本地评分) · [算例与边界](index.html#c-164-可执行公式缺失与边界例子) · [风险扣分](index.html#c-165-riskjson全部规则与一次扣分) |

切换档位、断线或榜单为空时，查[页面状态](index.html#b-81-页面展示)和[批次恢复](index.html#b-83-一次替换与恢复)。验证新算法的前六表现时，查[四档对照](index.html#c-153-四档各自研究与达标算法对照)、[逐项增量](index.html#c-154-研究特征和各道门的增量)和[训练窗口](index.html#e-81-只读日线研究与隔离拟合)。

在[流程演示](index.html#library)中选择下载、训练或荐股环节，可按步骤查看分支、暂停和全屏放大。

## 文档分工

| 文档 | 唯一职责 |
| --- | --- |
| [总体目标](index.html#a) | 产品范围、三条业务目标和共同约束 |
| [系统设计](index.html#b) | 架构、资源、配置、API/Web、运维和交付验收 |
| [评分设计](index.html#c) | 过滤、字段与因子、评分、风险、排名、收益准入 |
| [下载设计](index.html#d) | 日常历史与公司同步、年度公告补采、已发布数据的字段与恢复、独立前复权短窗诊断 |
| [训练设计](index.html#e) | 训练输入、样本、拟合及模型工件 |
| [f_人工审核.md](f_人工审核.md) | 问题、当前判断、证据和待确认项，不维护第二份进度 |
| [g_施工进度.md](g_施工进度.md) | 唯一活动台账：当前任务、交付、实际验证和未完成项 |
| [需求文档](index.html#h) | 需求来源、时间线、替代关系及待裁决边界 |
| [预训练模型选型](预训练模型选型.md) | A 股排序、行情预测与文本分析候选的权重来源、个人 PC 运行条件和适用限制 |
| [review.md](review.md) | 审查范围、取证方法、[验收标准](review.md#验收标准)与报告要求 |

依赖、资源和公开入口以 [pyproject.toml](../pyproject.toml) 为准，协作规则见 [AGENTS.md](../AGENTS.md)。

## 目标与审查入口

| 想了解什么 | 权威位置 |
| --- | --- |
| 产品边界、需求来源 | [三条业务](index.html#a-1-三条主线分别解决什么问题)、[需求时间线](index.html#h-1-依据和冲突处理) |
| 字段、配置、公式与风险 | [评分字段与消费者](index.html#c-16-字段配置与消费者核对) |
| 收益门、D25口径、一次留出及实现差距 | [收益验收与当前消费者](index.html#c-155-独立验收与一次终端留出) |
| 下载模块、公司字段与正式证据 | [下载模块](index.html#d-1-两个模块下载什么)、[逐字段正式结论](index.html#d-514-逐字段正式结论与发布复查) |
| 下载数据库、列类型及配置消费者 | [当前物理字典](index.html#d-8-当前数据库与字段字典)、[download.json逐叶字典](index.html#d-9-downloadjson-配置字典) |
| 训练输入、样本及并行 | [输入与数据库](index.html#e-3-用什么数据库字段做什么)、[并行作业](index.html#e-4-一次作业如何并行) |
| Tomorrow 与 D25 的训练输入、行业依赖及标签 | [分策略训练与进度](index.html#e-1-输入固定双头独立)、[D25 行业来源](index.html#d-25-当前行业与历史证据的分工)、[日期与标签](index.html#e-33-日期与标签)；独立点时收益见 c 第15章 |
| 配置、身份及缓存预算 | [配置清点](index.html#b-73-完整配置清点与身份边界)、[缓存明细](index.html#b-74-cachejson数据集容量和预算) |
| 接口、工具及测试 | [HTTP 接口](index.html#b-82-接口) · [诊断命令](index.html#b-92-一个入口按三层参数选择功能) · [按风险选择门禁](index.html#b-102-按风险选择门禁) |
| 发布及实测门禁 | [交付证据](index.html#b-10-性能与交付证据) |
| 人工复核问题与判断方法 | [业务问答](f_人工审核.md#2-按业务人工问答) |

## 历史与证据

- 2026 年 12 月 12 日的重构提案用 `git show 8845fb60:docs/plan.md` 回查。第 4、5 章保留技术和因子假设，第 17.1 节的 A、B 分别指阶段 390 调整前后，C 改用 Tomorrow V1 本地分选席及 D25 单模型，D 在 C 上一次只改一项。旧窗口、候选与批次顺序只解释当时的实验。现行窗口见[四档比较](index.html#e-2-四档比较)。
- [已关闭阶段记录](g_施工进度.md#已关闭阶段记录)保留原编号。12 月 12 日的[复查结论](f_人工审核.md#25-修复复查2026-12-12)和[验证记录](g_施工进度.md#31-12月12日复查修复计划)按当时基线回查。
- [已交付索引](g_施工进度.md#51-已交付索引)按业务定位历史阶段。查看旧算法时先核对对应日期和对照组。
- 精简前的全文与回执路径可用 `git show 32ba049e:docs/g_施工进度.md`、`git show 32ba049e:docs/f_人工审核.md` 查看。其它现行文档在同一提交下按各自文件名回查。更早阶段见[合并前台账索引](g_施工进度.md#53-合并前台账索引)。
- 合并前原文用 `git show 18cfc769:docs/g_实施进度.md` 和 `git show 18cfc769:docs/f_人工审查.md` 查看。公司与评分旧专题见 `git show 23624ca0:docs/company.md` 和 `git show 23624ca0:docs/score.md`。
- 各项证据按原日期、输入和验证范围使用。代码交付、真实采用、收益、性能及发布分别认定。正式冻结记录保持原身份。
