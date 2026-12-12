# 2026-12-12 求解器技术档案

- 将14节档案结构和方程追溯表纳入共同角色提示。新库初始化提供模型索引入口，保留已有人工文档。

# 2026-11-19：暂停恢复保留运行审核用途

- 修复writer通过准入后，重复交接或循环预算暂停改写状态导致approved_run_purpose漏存的问题；在调度处理前保存已审核用途，准入失败仍保留旧值。
- 增加两类暂停经stage-resume恢复至runner、watcher持久策略及子进程环境的模拟回归，覆盖diagnostic/production、86400秒超时、诊断跳过重构和四类准入失败；不启动实际求解。

# 修复局部完成误结案

- 原目标完成状态单独记录，未完成目标不再因本轮尝试结束而删除；有界自动续接失败必须明确真实阻碍。
- writer允许获取公开资料，恢复任务优先读取最近计算后的检查点并重建旧版误清目标。

# 自动维护与原任务续接

- 增加可执行的项目维护角色，保留未完成目标和候选身份，验证后以新进程继续原工作流。
- 原工作流的未完成交接优先于配置入口，后台调整保存并执行同一解析结果。
- 修复只读搜索中的编译词误判，防止具体维护需求被覆盖成求解器开发重试。

# 更新记录

## 2026-11-24

- 新增 `workflow_scripts/run_progress.sh` 与 `openfoam-team run-progress`，只读查看托管计算的阶段、当前求解步、耗时和日志尾部，支持持续刷新。

## 2026-11-23

- 修复 `surfaceCheck -checkSelfIntersection` 生成的 `selfInterPoints.obj` 被误判为编译产物的问题。例外限定在算例根目录的非可执行普通文件，内容须为空或仅包含三坐标 OBJ 顶点行。
- 状态简报显示拦截原因和实际人类待办。历史记录列出阶段判据、指标、证据和后续动作。编排器在接收阶段交付前拦截的任务保留其原始拦截原因。

## 2026-11-16

- 核查 00:39:39 temom-bubble-test coder 错误阻断：本地头文件 gh.H 被旧 gh 正则误识别为网络命令。按完整命令词及字面读取参数分类修复，保留真实网络/越权拦截；增加原始命令及 coder→analyzer 路由回归。
- 增加原请求提供的阶段契约及交付出口，分开启动检查、阶段运行与科学验收；队列和 watcher 核对用途、参数、时间跨度、核数、运行次数与超时，保留生产禁止及人工停止，不能改标诊断绕过。
- 启用独立目录受限后处理、基于输入/证据的重复交接恢复、可恢复调度暂停；preflight 默认复用有效证据，字典/网格按依赖复用，强制重验需新问题说明，重验日志独立保留。

## 2026-11-05

- 收窄返回状态校验：移除按pending_actions非空一律拒绝completed的规则，保留明确交接、权限与运行准入校验。接通need_writer完整候选清单的身份登记及writer候选预检，通过后才接入运行；纯文档交接不要求产物，不再为登记重复编译或新增状态。
- 防止局部核对完成掩盖主任务剩余工作：completed携带待办时自动退回修正交接，状态页明确提交结束不代表算例完成。新增solver-add-references接口，在环境及产物哈希核验后追加既有产物本地技术说明引用，不改身份、验收状态或旧引用，消除长期遗留的引用更新接口阻塞。
- 检查并修正交接终态边界：writer/analyzer可明确结束本轮限定核对，项目接口问题以maintenance_required记录内部维护停止；不再把“无需人类回复”的blocked直接显示为等待人类。中文职责名称与角色ID统一识别，冲突返回原角色有界修正，不推定运行许可。补齐状态页、历史和简报的责任说明及回归测试。

## 2026-11-04

- 新增 coder→writer 的 need_writer 交接，用于文档补充和已有数据处理准备，不要求新增产物、不改变已选求解器；预处理脚本修改交writer，不交只读runner。角色状态或交接对象错误在预算内自动返回原角色修正最多两次，保留原工作和审计命令，不推定运行授权；连续失败才停止。
- 修复 reader 来源或结构校验失败直接要求人类提交重试的问题：在原任务预算内自动返回 reader 修正，最多两次，保留原证据需求及交接对象；通过后继续原交接，连续失败或预算耗尽才说明停止原因。新增自动恢复与重试上限测试。

## 2026-11-03

- 补充最终求解器及依赖库的统一技术文档规则：逐项说明控制方程、源码映射及公式和数据来源，在共享 docs/models 中维护说明和索引；最终验收与旧版清理前复核文档一致性，后续变更同步更新。
- 将求解器验收后单项目保留、旧版本收尾及按需隔离规则加入全部角色提示词：物理验收通过且引用和依赖核对完成后整理本系列旧版本，保留更新与验收依据；缺少安全退役接口时不得先删产物。要求自定义调用关闭后原生求解器及库不受影响，禁止覆盖原生文件或修改全局环境。
- 修复写核验报告时的 SHA-256 lambda 辅助函数和列表 append 被当成实际编译命令的误报。仅识别精确的单参数 SHA-256 表达式，拒绝默认参数执行、未知 lambda、辅助函数重绑定及动态执行；实际后续 shell 编译、网络和权限检查保持生效。最新 v4 失败 trace 的完整审计重放通过。

## 2026-11-02

- 修复诊断运行被 watcher 硬编码为 production 的启动失败：新增结构化 run_purpose，经 writer 审核、runner 核对、运行记录持久化后传入子进程；诊断禁止重构，未知用途拒绝启动，旧运行保持原生产默认语义。
- 历史状态正文统一按“当前进度、具体需求、交接对象、待办内容、详情”记录，新增 specific_request 和 pending_actions；角色同时给出中文职责，关键说明与全部文件、命令、日志不折叠、不截断、不以“其余见事件”省略。提示词要求完整中文、明确操作及验收条件，禁止堆砌术语、无解释缩写和历史引用代替关键内容。

- 修复配套库 solver_ready 登记覆盖当前求解器应用 ID 的问题。已选择应用时，库只登记为配套产物，preflight/runner 保留应用选择；原生求解器加运行时库仍支持以库为选定产物。固定应用 ID 不阻止配套库独立登记，应用及库仍按原规则核验环境、哈希和不可变版本。

- 补齐 coder→analyzer 的 need_analysis 路由与图边，候选产物可先完成身份登记再交只读审查，不自动切换当前接入产物；仍执行编译审计、固定 ID 校验、不可变版本约束及调用预算。修复已构建候选请求审查时被误判交接不一致、反复退回人类的问题。

- 加速 agent_status.sh：只调用一次轻量 CLI，不导入工作流/模型依赖，不要求 Codex/OpenFOAM 和运行脚本契约；状态查询改为只读，不自动恢复提交或迁移数据库，数据库忙等待限制为100毫秒。提交锁仍占用时不把受沙箱隔离的 worker 误报为退出。

- 修复 sigFpe 启动捕获提示被误判为实际浮点异常的问题，更新解析游标版本以排除旧误报缓存。
- 支持执行回执绑定的多验证组证据：按日志区间、摘要、组路径和物理时间筛选后处理，不混用根算例旧结果；来源不符时拒绝生成，重提取保留原证据。
- analyzer 逐组审查覆盖和数值风险，区分执行成功与物理验收；新增回归测试。

## 2026-11-01

- 修复同一目录中 wclean 后接 wmake 的合法命令链误判，逐条解析构建所在目录；补充纯哈希辅助函数与元数据集合操作识别。对最新完整 trace 重放通过。
- 新增 task/current_status.md 当前任务简报，历史中的技术详情折叠；人类待办不再附带整段源码和重复命令，状态显示不再重复完整等待文本。

- 修复不可变产物登记冲突被直接交给人类的问题：未固定版本且编译已授权时自动退回 coder 创建新版本，受原调用预算限制；固定版本或未授权时提供具体决策项。分离人类固定 ID 与工作流当前接入 ID，并随后台运行策略持久化。
- 新 manifest 的产物路径必须位于其 ID 对应目录，禁止仅改 ID 复用旧目标；补充新旧版本、备份哈希和回退边界的交接要求。

- 修复 coder 保存 Python 复核记录时，其中的命令字符串和 WM_PROJECT 环境信息被误判为实际编译/提权操作；命令审计与构建记录共用同一文本视图。仅跳过已核验的带引号数据块；实际后续命令、shell 输入、未加引号的数据块及未知解释器逻辑保留审计。新增 7 项回归测试。

- 修复混合 shell 引号的 Codex trace 导致合法本地 wmake 被误判的问题；显式越界目录、未授权编译及网络命令仍被阻止。
- 对已授权且可修复的构建审计问题自动退回 coder，沿用调用预算；耗尽时明确说明继续方式、负责角色及无需人工修源码。
- 历史记录区分人类待办与 Agent 执行任务；状态查询展示本任务完整后续要求，兼容旧状态中的笼统等待提示。
- 为已有本地回退/缓存单元测试固定离线响应，避免连接真实 MinerU 服务及长时间重试影响项目自测。

## 2026-10-29

- 将本地已有编译授权时自动重试 coder 的功能与主分支统一审计路由合并，补充未授权停止、重试后恢复交接、调用预算耗尽及事件路由一致性的回归验证。

## 2026-10-19

- 修复 reader 停在人类时仍只指挥编排器补解析的问题：preparsed 下 PPTX 输入缺口明确展示人类选择、回复模板和手工参数单位，区分材料未读与参数缺失；否定的“返回人类”要求不再覆盖 reader 返回对象。

- 修复 writer 确认状态与明确 reader 交接指令冲突时提前结束的问题；统一角色状态/路由约定，兼容明确的既有转交指令，事件与实际图执行共用最终审计路由。reader 完成后按明确要求返回人类；调用预算耗尽保留原接力对象和请求，编译待授权显示等待人类。

- 区分 reader 请求确认回执 acknowledged 与文献证据 evidence_ready，确认直接交还人类；来源审计失败展示具体字段、对应原文、失败原因、修正责任和通过标准。
- 增加文档模式查询，支持使用完整已解析文档目录并跳过 MinerU；保留原有预处理默认值。
- 修复 reader 中文来源前缀引发的路径误判，按证据逐项呈现可读报告及可执行的下一步要求。
- 统一所有 Agent 及专项审查的人类需求表达，由编排器完整追加到算例 history.md，标明交接对象，保留多行说明与全部候选风险；补齐专项审查需求和时间步阻塞路由。

## 2026-10-11

- 弱化 MinerU 在项目说明中的中心地位：将其描述为可选文档解析适配器；保持现有默认启用、回退链和功能依赖不变。
- 强化 MinerU 结果校验：拒绝嵌套错误响应，缓存绑定原始材料哈希，主输出只接受非空 Markdown，并跨受限批次处理全部材料。
- 收紧 reader 引用审计，解析文件只能作为辅助检索来源，不能替代原始获准材料；合并 lifecycle 和 watcher 的进程组终止实现。
- 新增 [文献对照说明](docs/research-alignment.md)，记录 Foam-Agent、MetaOpenFOAM 和 OpenFOAMGPT 文献及已核验开源仓库引用。

本文件记录项目级功能、修复、配置和文档变更，按日期倒序排列。每次项目更新应在同一次
Git 提交中更新本文件，并推送到 `main`，使记录可在 GitHub 仓库页面直接查看。

算例运行过程不写入本文件。各算例的 Agent 活动仍只追加到算例目录下的
`task/history.md`。

## 2026-09-30

- 修复 coder 在任务已持久化编译授权时仍返回 `compile_authorization_required` 并直接转交 human 的路由漏洞；编排器现在自动重试 coder，记录授权已存在且不重复请求人类，达到 coder 调用上限后才阻断。
- 修复 runner 发现明确的算例配置或脚本问题时错误地停在人类的问题；新增 `need_writer` 接力状态，限制自动往返次数，预算耗尽时保留原修复请求并明确提示人工检查。runner 启动前必须复核本轮数值目标与算例设置，存在冲突或无法消除的歧义时不得启动。
- 修复托管运行在求解前失败时误选旧求解日志的问题；为本次运行生成有界故障证据，包含阶段状态与错误上下文，并指导 analyzer 将明确可修复故障交给 writer。
- 将 `ALLOW_SOLVER_COMPILE` 初始化为持久算例授权；修复 Codex 命令 trace 不含工作目录时对共享 `localSolver` 内 `wmake` 的误判，并区分编译授权与构建目标审计失败。
- 调整 `task/history.md`：优先展示后续动作和关键说明，限制文件、命令及日志清单长度，完整证据保留在机器事件记录中；状态查询会提示提交锁与状态记录不一致。
- 要求新编译产物说明代码功能及编译原因；所有捕获到的编译尝试统一登记到共享 `localSolver/registry/builds.jsonl`，成功产物另生成人类可读说明，缺少说明时阻止交接。
- 补充工作流文档与回归测试；旧算例 history 不自动改写，构建产物仍须完成算例 smoke 和生产验证。

## 2026-09-22

- 将可选多核基准脚本和长期性能报告移到项目根目录；算例只保留读取开关，删除可覆盖的报告路径，复制 `workflow_scripts/` 时不再重复复制基准资产。
- 修复审查发现的输入保护、脚本复审、shell 命令边界、任务策略丢失、重复 watcher 启动、产物环境重标记、时间步整文件回滚、异常恢复、重试副作用及普通安装缺少资源等问题。
- runner 改为只读；增加固定 argv 启动、watcher 独占锁和持久化前启动握手，人工停止后只分析不重启。
- 增加输入/网格/环境绑定的 preflight：实际执行字典、网格和隔离串行 smoke 检查，过期证据阻止生产启动。
- 增加共享算例操作锁、Agent 调用时限及进程组清理，输入扫描跳过计算结果树，源码备份改为磁盘副本和流式摘要。
- 新增独立安全回归、wheel 安装与 Foundation 10 串行/MPI 集成测试；加入 Python 3.10–3.13 CI。迁移与验证限制见 docs/reliability.md。

- 新增可选单机 MPI 多核性能基准；生成标准算例并输出长期有效的机器报告和中文总结，workflow 默认不读取且只能将显式启用的结果作为建议。
- 多核基准增加逐逻辑 CPU 亲和性测试、归一化相对计算权重与异构核心提示；MPI ranks 候选按通用规则自动生成。

## 2026-09-21

- 新增固定的 `task/case_conditions.md` 工况快照；初始化自动创建，writer 单一维护，并在工况相关文件修改后强制同步更新。

## 2026-09-10

- 修复包装式求解命令和动态阶段标记的脚本审计误报；新增统一 `script-check` 命令并一次报告全部契约问题。
- [`714cfe4`](https://github.com/joney505/openfoam-codex-team/commit/714cfe4) 修复 Agent 输出 Schema；完整约束 `solver_manifest`，并让确定性 trace 错误优先于伴随的模型刷新告警。
- [`3f63eb2`](https://github.com/joney505/openfoam-codex-team/commit/3f63eb2) 新增 GitHub 默认首页 `README.md` 和项目更新记录 `CHANGELOG.md`。

## 2026-09-09

- [`03765ce`](https://github.com/joney505/openfoam-codex-team/commit/03765ce) 将共享源码按 OpenFOAM 架构分为 `localSolver/solvers/` 求解器和 `localSolver/src/` 运行时库/其他模型，并加入强制审计。

## 2026-08-27

- [`c3697b0`](https://github.com/joney505/openfoam-codex-team/commit/c3697b0) 将算例编写职责移交 writer，并将共享求解器开发与编译职责独立给 coder。

## 2026-08-26

- [`a78667d`](https://github.com/joney505/openfoam-codex-team/commit/a78667d) 默认要求自定义求解器支持 `maxCo`，并保留运行验证门控。
- [`c84fbd2`](https://github.com/joney505/openfoam-codex-team/commit/c84fbd2) 加入文献时间步证据约束和生产完成后的可控并行重构策略。
- [`3bba988`](https://github.com/joney505/openfoam-codex-team/commit/3bba988) 实现 `workflow.conf` 默认值与 `workflow.local.conf` 本机覆盖的分层配置。
- [`b4766c7`](https://github.com/joney505/openfoam-codex-team/commit/b4766c7) 将解析文本设为 reader 主要输入，原始材料仅用于按需证据复核。
- [`cb55d20`](https://github.com/joney505/openfoam-codex-team/commit/cb55d20) 为 reader 增加 MinerU 文档预处理、有限重试和本地回退。

## 2026-08-19

- [`d5dce7e`](https://github.com/joney505/openfoam-codex-team/commit/d5dce7e) 增加算例工作流后台进程关闭与恢复控制。
- [`4fb2d39`](https://github.com/joney505/openfoam-codex-team/commit/4fb2d39) 对 Codex 模型列表刷新类瞬时故障增加受限自动重试。
- [`39eed36`](https://github.com/joney505/openfoam-codex-team/commit/39eed36) 要求人类可读 Agent 记录优先使用中文。

## 2026-08-17

- [`915b467`](https://github.com/joney505/openfoam-codex-team/commit/915b467) 清理人类日志中的 Markdown 干扰内容，并收紧编译审计输出。

## 2026-08-07

- [`7b237bb`](https://github.com/joney505/openfoam-codex-team/commit/7b237bb) 支持运行脚本中带缩进的工作流契约命令。
- [`4b8c139`](https://github.com/joney505/openfoam-codex-team/commit/4b8c139) 向托管运行传递绝对日志路径。
- [`2a6ad70`](https://github.com/joney505/openfoam-codex-team/commit/2a6ad70) 避免把消息文本中的求解器重定向描述误判为实际命令。
- [`cfc7621`](https://github.com/joney505/openfoam-codex-team/commit/cfc7621) 增加人工直接运行日志和可靠续算脚本契约。

## 2026-08-06

- [`c7b5b81`](https://github.com/joney505/openfoam-codex-team/commit/c7b5b81) 修复求解器日志重定向检测误报。
- [`547f217`](https://github.com/joney505/openfoam-codex-team/commit/547f217) 增加可恢复的分批求解日志分析。
- [`3171535`](https://github.com/joney505/openfoam-codex-team/commit/3171535) 将面向用户的日志容量配置统一为 MB。
- [`82616a4`](https://github.com/joney505/openfoam-codex-team/commit/82616a4) 聚合重复求解器警告，并压缩后处理证据。
- [`0d50048`](https://github.com/joney505/openfoam-codex-team/commit/0d50048) 增加现有求解日志的按需 analyzer 分析入口。
- [`80f9c15`](https://github.com/joney505/openfoam-codex-team/commit/80f9c15) 限制 OpenFOAM 辅助日志和 analyzer 证据读取规模。
- [`c187acd`](https://github.com/joney505/openfoam-codex-team/commit/c187acd) 删除冗余状态别名脚本。
- [`96a2b6f`](https://github.com/joney505/openfoam-codex-team/commit/96a2b6f) 将误拼写的运行角色统一改名为 `runner`，不保留旧兼容字段。
- [`28bcba7`](https://github.com/joney505/openfoam-codex-team/commit/28bcba7) 增加受版本和参数授权约束的 forceCoeffs 发现功能。

## 2026-08-05

- [`8ce2f61`](https://github.com/joney505/openfoam-codex-team/commit/8ce2f61) 允许 adjustment 在受限选项中显式指定首个 Agent。
- [`8be1fe9`](https://github.com/joney505/openfoam-codex-team/commit/8be1fe9) 增加高可读性的实时 Agent 状态命令。
- [`5cbcf0f`](https://github.com/joney505/openfoam-codex-team/commit/5cbcf0f) 支持算例目录内受约束的 OpenFOAM 运行时库。
- [`01ca6aa`](https://github.com/joney505/openfoam-codex-team/commit/01ca6aa) 仅在材料变化或人类明确要求时于 adjustment 主动调用 reader。
- [`5c790b9`](https://github.com/joney505/openfoam-codex-team/commit/5c790b9) 重组 README 和完整操作手册的信息架构。
- [`f395902`](https://github.com/joney505/openfoam-codex-team/commit/f395902) 增加默认关闭、按需启用的参考材料 reader Agent。
- [`097147e`](https://github.com/joney505/openfoam-codex-team/commit/097147e) 将任务提交改为后台执行，使当前终端尽快释放。

## 2026-08-03

- [`5d35881`](https://github.com/joney505/openfoam-codex-team/commit/5d35881) 增加固定的生产运行、网格验证和算例清理脚本契约。
- [`8a1a705`](https://github.com/joney505/openfoam-codex-team/commit/8a1a705) 统一 `history.md` 的时间、角色、标题和状态格式。

## 2026-08-02

- [`09e2fd4`](https://github.com/joney505/openfoam-codex-team/commit/09e2fd4) 增加显式的主运行脚本契约。
- [`ac99796`](https://github.com/joney505/openfoam-codex-team/commit/ac99796) 增加旧版 pip/setuptools 的 editable 安装兼容入口。
- [`7d87acc`](https://github.com/joney505/openfoam-codex-team/commit/7d87acc) 修正系统 Python 安装说明。
- [`c5d8789`](https://github.com/joney505/openfoam-codex-team/commit/c5d8789) 同时支持虚拟环境和系统 Python 运行模式。
- [`023941b`](https://github.com/joney505/openfoam-codex-team/commit/023941b) 创建 OpenFOAM Codex Agent 工作流初始版本。

- 新增长期算例log/分类和temp/规则、可预览且校验SHA的历史整理工具、保留副本的辅助日志去重；watcher日志归log/workflow，初始化创建temp。
