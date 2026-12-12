# OpenFOAM Codex 五 Agent 工作流

[求解器技术档案维护规范与14节模板](docs/SOLVER_DOSSIER.md)

2026-09-22 可靠性更新：runner 改为严格只读，新增生产前 `preflight`，并修复并发启动、
恢复策略、产物版本核验和时间步回滚。升级与验证边界见 [可靠性说明](docs/reliability.md)。

面向 WSL2/Linux 的 LangGraph 1.x OpenFOAM 工作流。五个 Codex Agent 按权限分工，计算由独立
watcher 运行和监控；正常完成、失败、超时、人工停止或进程丢失后，工作流都会唤醒 analyzer。

```text
human -> [reader] -> writer -> runner -> watcher
                    |  ^                   |
                    |  +---- analyzer <----+
                    +-- need_solver -> coder -> writer
```

`reader` 只有在人类为当前任务显式启用时才进入路线。运行角色统一命名为 `runner`。

| 组件 | 职责 | 关键限制 |
|---|---|---|
| `reader` | 从获准资料目录提取可定位的数据和证据 | 默认关闭；不读运行日志，不修改文件 |
| `writer` | 编写算例和三个固定脚本，执行有界验证 | 不编写或编译本地求解器 |
| `coder` | 检索、编写并授权编译父目录共享求解器 | 不修改算例；未授权时只给方案 |
| `runner` | 确认生产命令并交给 watcher | 不分析日志，不修改算例输入 |
| `analyzer` | 分析结果、错误和运行期指标 | 原始数据只读；在编排器指定的 analysis 目录编写与执行后处理，不执行算例 |
| submission worker | 后台执行 Agent 准备流程 | 同一算例同时只允许一个 |
| watcher | 独立运行、监控和终止 OpenFOAM | 不判断 CFD 物理有效性 |

完整的权限矩阵、状态转换、安装兼容和故障处理见
[完整操作手册.md](完整操作手册.md)。脚本参数说明见
[workflow_scripts/README.md](workflow_scripts/README.md)。

## 快速开始

### 1. 安装

要求 Python 3.10-3.13、Codex CLI 和目标 OpenFOAM 发行版。二选一安装。

使用虚拟环境：

```bash
cd /path/to/openfoam-codex-team
source /path/to/python310-venv/bin/activate
python -m pip install -e .
```

使用已具备依赖的系统 Python：

```bash
deactivate 2>/dev/null || true
cd /path/to/openfoam-codex-team
python3 -m pip install --user -e . --no-deps
export PATH="$HOME/.local/bin:$PATH"
```

确认入口可用：

```bash
codex --version
openfoam-team --help
```

旧 pip、`UNKNOWN-0.0.0`、离线安装和跨电脑迁移见手册“安装、更新与迁移”。

### 2. 配置算例

```bash
cd /path/to/openfoam-codex-team/workflow_scripts
cp workflow.conf workflow.local.conf
nano workflow.local.conf
```

脚本按 `workflow.conf -> workflow.local.conf` 顺序分层加载。仓库更新新增的配置会从模板自动继承，
local 中已经设置的本机路径、权限和功能开关保持优先，不需要在每次更新后重新复制整个配置文件。

至少填写：

```bash
CASE_DIR="/absolute/path/to/CASE"
CASE_COLLECTION_DIR="/absolute/path/to/CASE_COLLECTION"
OPENFOAM_BASHRC="/absolute/path/to/OpenFOAM/etc/bashrc"

# venv：要求当前 shell 已激活虚拟环境
PYTHON_ENV_MODE="venv"
PYTHON_COMMAND="python3"

# 系统 Python：将上面的模式改为 system，并保持无活动虚拟环境
# PYTHON_ENV_MODE="system"
```

三个固定脚本契约通常保持默认：

```bash
RUN_SCRIPT="run_case.sh"
MESH_SCRIPT="validate_mesh.sh"
CLEAN_SCRIPT="clean_case.sh"
```

writer 必须按具体算例编写生产和网格流程，不能写占位脚本。runner 只允许启动
`RUN_SCRIPT`；网格和清理脚本禁止由 runner 启动。修改名称后必须重新初始化。

三个脚本准备完成后可直接调用编排器自身的检查器；它会一次列出全部问题，返回 0 才表示可以交接：

```bash
openfoam-team script-check --case "$CASE_DIR"
```

### 3. 检查并初始化

```bash
./check_environment.sh
./initialize.sh
```

初始化在算例内创建或更新 `task/`、`log/`，并在算例父目录创建共享 `localSolver/` 管理树，
不会运行求解器。`CASE_DIR` 必须是 `CASE_COLLECTION_DIR` 的直接子目录。

初始化还会创建固定的 `task/case_conditions.md`。它按 17 个固定章节保存当前有效的几何、物性、
控制方程、物理模型、初始/边界条件、网格、时间推进、求解设置和验证依据。writer 是唯一写入者；
首次建例或修改工况相关字典时必须同步更新。该文件可更新当前值，完整变更过程仍追加到
`task/history.md`，机器判断仍以结构化规格和实际字典为准。

### 4. 发布首个任务

编辑 [request.md](workflow_scripts/request.md)，填写工况、单位、边界条件、网格、物理模型、
求解器能力、计算资源、成功标准和运行授权，并删除 `EDIT_REQUIRED`：

```bash
./submit_task.sh
```

脚本持久化请求后启动独立 submission worker，并尽快返回 `task_id`、worker PID 和日志路径。
Agent 准备和后续计算不会持续占用当前终端。

模型服务在 Agent 启动前发生模型列表刷新/解析类瞬时故障时，工作流默认最多尝试 3 次。只有失败
trace 完全没有执行命令且没有非空结果时才会重试，因此不会在 writer/coder 已修改文件后盲目重跑。
重试参数和诊断方法见脚本说明中的“Codex CLI 安全重试”。

### 5. 查看进度

```bash
./agent_status.sh
./list_runs.sh
./monitor.sh
```

`agent_status.sh` 用中文摘要显示当前 Agent、正在等待的对象、下一目标、后台 worker 和
OpenFOAM run；`monitor.sh` 每 2 秒刷新该摘要。
其中按 `Ctrl-C` 只退出显示，不停止 worker 或计算。停止已登记的计算使用：

```bash
./stop_run.sh
```

关闭当前算例的全部工作流后台进程使用 `./shutdown_workflow.sh`；恢复编排能力使用
`./resume_workflow.sh`。关闭会保留日志和计算结果，但被中止的 Agent 回合需要重新提交。

### 6. 脱离 workflow 人工计算

writer 交付的生产脚本同时支持 watcher 和人工运行。目标电脑已加载正确的 OpenFOAM 环境后，
可在算例根目录直接执行：

```bash
./run_case.sh
```

人工运行会把网格准备、分解、主求解、重构和后处理等生产流程的 stdout/stderr 同时显示在终端，
并统一保存到 `log/run-direct.log`。合法续算追加到该文件；全新计算会先把上一份固定轮换为
`log/run-direct.previous.log`，因此不会按时间戳无限生成生产日志。脚本会检查根时间目录、
processor 数量/编号和各 rank 最新时间，证据不完整时拒绝运行。由 workflow 启动时仍只生成
`log/run-<run_id>.log`，不会重复写 `run-direct.log`。

生产脚本以固定 `OPENFOAM_TEAM_STAGE` 标记 mesh、decompose、solve、reconstruct；托管运行结束后
生成 `log/workflow/run-<run_id>-stages.json`，分析 `run-direct.log` 时生成
`log/workflow/run-direct-stages.json`。索引只保存主日志位置和阶段状态，不复制命令输出。
`RECONSTRUCT_POLICY=latest|all|none` 控制重构，默认 `latest`。只有完整生产计算确认到达
`endTime`、并行时间一致并准备转交人类时才重构；测试、smoke、失败/中断或交 analyzer 的验证不重构。

人工运行不会登记 watcher 状态或自动唤醒 analyzer。计算结束后可将日志拉回，再显式设置：

## 可选的 CPU/MPI/OpenFOAM 性能报告

基准测试已独立到 `cpu_openfoam_benchmark` 项目。该项目运行后会在固定的
`results/agent_report/report.json` 生成 Agent 可读报告，同时保留上级目录中的原始证据。
本工作流默认不读取；如需参考，在 `workflow.local.conf` 中设置：

```bash
USE_PERFORMANCE_REPORT=true
PERFORMANCE_REPORT_DIR="/absolute/path/to/cpu_openfoam_benchmark/results"
./initialize.sh
```

报告目录必须是绝对路径。缺失或无效的报告不会阻止工作流；推荐 ranks 仅供规划，必须核对
`validated_by_openfoam_scaling` 与 `binding_verified`。机器或 MPI 环境变化后应在独立项目重新测试。

```bash
ANALYZER_LOG_FILE="log/run-direct.log"
./analyze_log.sh
```

## 日常操作

| 目的 | 命令 |
|---|---|
| 首次任务 | 编辑 `request.md`，执行 `./submit_task.sh` |
| 后续调整 | 编辑 `adjustment.md`，执行 `./submit_adjustment.sh` |
| 运行中时间步审查 | `./review_timestep.sh` |
| 已有求解日志分析 | `./analyze_log.sh` |
| 发现/配置 forceCoeffs 参数 | `./discover_force_coeffs.sh` |
| 状态摘要 | `./agent_status.sh` |
| run 列表 | `./list_runs.sh` |
| 持续监控 | `./monitor.sh` |
| 停止计算 | `./stop_run.sh` |
| 恢复 watcher/终态处理 | `./recover.sh` |
| 安装恢复 timer | `./install_recovery_service.sh` |
| 项目自测 | `./test_project.sh` |

所有入口脚本都应直接执行，不使用 `. script.sh` 或 `source script.sh`。

调整任务默认保持原有自动入口。在 `workflow.local.conf` 中可为下一次 adjustment 显式指定
首个 Agent：

```bash
# 可选：auto、writer、coder、analyzer、reader
ADJUSTMENT_TARGET_AGENT="auto"

# coder 自动路由与精确产物选择
CODER_MODE="auto"             # auto、always、disabled
SOLVER_ARTIFACT_ID=""         # 留空自动检索；非空严格核对指定 artifact
```

`auto` 根据 reader 材料变化和 `READER_REQUEST` 决定先进入 reader 还是直接进入 writer；
`writer`、`coder`、`analyzer`、`reader` 只改变首个节点。显式 `reader` 还要求启用并配置
`READER_DIRECTORIES`。`runner` 和 `watcher` 均会在调用模型前被拒绝，生产运行仍
必须经过 writer 的算例脚本审计。提交后建议恢复 `auto`。

`CODER_MODE=auto` 只在 writer 返回 `need_solver` 时唤醒 coder；`always` 会在入口先审查共享库；
`disabled` 禁止自动或显式进入 coder。编译需设置 `ALLOW_SOLVER_COMPILE=true` 并执行
`./initialize.sh`；授权写入算例配置，对后续提交持续有效。

## 父目录共享 LocalSolver

同一 `CASE_COLLECTION_DIR` 只对应一个 OpenFOAM 发行版和版本，目录固定为：

```text
CASE_COLLECTION_DIR/
├── case-a/
├── case-b/
└── localSolver/
    ├── solvers/             # coder 自定义求解器工程
    ├── src/                 # coder 运行时库和其他模型工程
    ├── artifacts/           # 不可变编译产物
    ├── registry/solvers/    # 每个 artifact 的机器 manifest
    ├── docs/solvers/        # 从 manifest 生成的人类说明
    ├── logs/                # 编译日志
    ├── validation/          # 构建级验证资料
    └── .locks/              # 编译和登记锁
```

manifest 会记录 `WM_PROJECT`、版本、`WM_OPTIONS`、编译器和产物 SHA-256。即使父目录约定单版本，
环境指纹不匹配的 artifact 也不会被复用。coder 以共享目录为唯一可写工作区；writer 只能读取目录
摘要并在当前算例执行 smoke test。旧 `CASE/localSolver` 不会自动移动或登记，重新初始化后
`task/workflow.json` 的 `legacy_case_solver_detected` 会提示其存在。

编译采用算例配置授权：自然语言中的“允许编译”不能替代 `ALLOW_SOLVER_COMPILE=true`。
改为 `false` 并重新执行 `./initialize.sh` 可撤销后续提交的授权。任务结束后
应恢复为 `false`。指定 `SOLVER_ARTIFACT_ID` 后不允许静默改用其他产物。

## 按需启用 Reader

只有任务确实需要论文、数据集或辅助材料时，才在 `workflow.local.conf` 中设置：

```bash
READER_ENABLED=true
READER_DIRECTORIES=("references/papers" "references/datasets")
```

目录必须是算例内真实目录，不能包含符号链接，也不能与 `task/`、`log/`、`.git/` 或
旧算例内 `localSolver` 重叠。同时在 `request.md` 或 `adjustment.md` 写明分析目标；任务结束后建议
恢复 `READER_ENABLED=false`。

默认 `READER_DOCUMENT_MODE="preprocess"`：reader 以获准的原始材料目录为权威来源，并以编排器生成的 MinerU/回退解析输出作为全文检索和通读主输入。
解析输出固定放在算例内的 `papers/mineru_output/`；对已有解析结果，reader 不再整篇重复读取原始 PDF、
Office、图片或 HTML。原始材料只在解析文本形成候选证据后，用于核验页、节、图、表、公式、上下文和原始位置。
若目录已完整解析，设置 `READER_DOCUMENT_MODE="preparsed"`，并将 `READER_DIRECTORIES`
指向含非空 Markdown/TXT/HTML 及图表附件的目录。此模式直接使用这些文本并引用其路径与精确位置，
跳过 MinerU 和本地回退解析；完整性由用户确认。修改配置后先初始化，再提交新任务。
`openfoam-team document-status --case /path/to/case` 可只读查看该工作流的模式、是否使用 MinerU
和最新提交的资料目录。其他配置与免参数查询脚本见 `workflow_scripts/README.md`。

`preprocess` 模式下，解析文件不能替代原始来源：每项证据仍必须引用原始材料及精确定位，并可同时注明对应 parsed_file。

reader 通过 `task/evidence/*.json` 向其他 Agent 提供证据，并将高可读记录追加到
`task/reader_report.md`。每项结论必须指出材料相对路径及页、节、图、表、公式、行、列或键。

首次任务启用 reader 时会主动分析。后续 adjustment 默认不重复读取未变化的材料；只有资料目录
内容指纹发生变化，或在 `adjustment.md` 设置 `READER_REQUEST: true`，才在 writer 前主动调用。
这不会影响 writer/coder/analyzer 通过 `need_evidence` 按需唤醒 reader。指纹检测不调用模型。

## 运行期能力

已有日志不需要重新运行算例。在 `workflow.local.conf` 中留空可自动选择最新可解析日志：

```bash
ANALYZER_LOG_FILE=""
ANALYZER_LOG_REQUEST="重点判断数值稳定性、收敛、守恒和颗粒耦合风险。"
./analyze_log.sh
```

也可显式指定当前算例内的日志：

```bash
ANALYZER_LOG_FILE="log/run-<run_id>.log"
./analyze_log.sh

# 脱离 workflow 人工运行产生的固定日志
ANALYZER_LOG_FILE="log/run-direct.log"
./analyze_log.sh
```

脚本先用 Python 有界提取最近完整时间步，写入
`task/evidence/existing-log-<analysis_id>.json`，再只读唤醒 analyzer。结果同步追加到
`task/events.jsonl` 和 `task/history.md`。该入口不要求活动 run，不调用 runner/watcher，
也不执行 OpenFOAM。脚本以前台方式等待 analyzer 返回，便于直接查看最终 JSON。

证据包会流式聚合普通警告，不保存重复警告正文；当前支持统计 `FOAM Warning` 总数、JANAF
温度越界次数、有效温度范围、实际温度最小/最大值和窗口频率。同时从 `postProcessing/` 中为
每个 function object 选择最新数据段，最多读取 32 个紧凑表格，每个文件尾部最多 4 MiB、最近
200 行，生成残差、质量流量、温度/压力/速度极值、yPlus 等列统计和最多 5 行末尾样本。压缩颗粒
轨迹和原始场不会批量读取。瞬态可压缩算例的边界净质量流量不等于质量守恒误差，缺少域内质量
累积率时 analyzer 必须明确这一限制。

时间步审查默认只提出建议：

```bash
TIMESTEP_APPLY=false
./review_timestep.sh
```

明确允许应用后，writer 审核修改，verifier 读取新增日志并在风险升高时提出回滚。人类可在
`workflow.local.conf` 中固定 `TIMESTEP_FIXED_MAX_CO` 或 `TIMESTEP_FIXED_DELTA_T`，两者不能
同时填写。reader 证据若明确给出适用的时间步，该值默认锁定；强制偏离时必须设置
`TIMESTEP_FORCE_REFERENCE_OVERRIDE=true` 并且只填写一个固定值。自定义求解器默认支持 `maxCo`；
静态源码未发现 `setDeltaT` 只会记录为“需要运行验证”，不会提前拒绝。实际步长按连续 `Time =`
差值复核，无效修改自动提出回滚。审查原则覆盖 laminar、RAS、LES，并在日志存在时检查拉格朗日颗粒稳定性。

`FORCE_COEFFS_REVIEW=true` 时先探测 Foundation/ESI 能力，不支持则自动跳过。需要 Agent 从算例
提取参数时，先设置 `FORCE_COEFFS_AUTO_DISCOVER=true`、保持
`FORCE_COEFFS_CONFIGURE=false`，再运行 `./discover_force_coeffs.sh`。analyzer 会记录可确定值；
不唯一的量必须给出候选、计算过程、证据位置和风险，不会修改 `controlDict`。人类确认后可将非空
参数写入 `workflow.local.conf` 作为强制覆盖，并设置 `FORCE_COEFFS_CONFIGURE=true` 再运行一次；
只有无歧义、高置信且通过 writer 只读复核和编排器数值校验时才会配置。发现模式调用一次模型，
获准配置且参数通过时通常再调用 analyzer 和 writer 各一次。完整规则见手册“运行期分析与调整”。

## 数据与安全边界

```text
CASE/
├── log/                    # 原生 OpenFOAM 求解、网格和后处理日志
│   └── workflow/           # submission、编译、smoke、字典和 Agent 辅助日志
├── localSolver/            # 旧版遗留目录；新产物使用父目录共享 localSolver
└── task/
    ├── events.jsonl        # Agent 机器通信
    ├── evidence/           # reader 与终态求解日志的有界机器证据包
    ├── history.md          # 仅供人类阅读
    ├── case_conditions.md  # 当前有效工况，固定章节，由 writer 维护
    ├── reader_report.md    # 仅供人类阅读
    ├── reader-materials.json # reader 资料目录内容指纹
    ├── .runtime/agent-status.json # 编排器实时状态，不进入 Agent 上下文
    ├── runs.jsonl          # watcher 生命周期事件
    ├── workflow.json       # 算例工作流配置
    └── *.sqlite3           # checkpoint 和 run 状态
```

所有 Agent 禁止读取 `history.md` 和 `reader_report.md`。`case_conditions.md` 只允许 writer 更新，
且不能代替实际字典核对。Agent 之间只使用 JSON/JSONL 通信。
所有角色（writer、coder、runner、analyzer、reader）及专项审查返回人类需求时，必须说明待决定或
待提供的内容、原因、单位/范围和回复方式，有依据的选项须说明建议与影响。编排器统一将这些
需求追加到算例 `task/history.md`，标明交接对象，保留分段及全部需求说明；reader 报告作为证据阅读补充。
正常 Agent 接力与人类处理分开标注，Agent 不得自行编辑历史。文件、命令和日志清单仍限制展示长度，
完整技术证据保留在机器事件中。
reader 仅确认请求时使用 `acknowledged`，证据与来源数组留空，直接返回人类；
提取文献时使用 `evidence_ready`，继续执行逐项原始来源核对。审计失败须列明具体字段、原文、失败原因和修正责任。
交接状态与对象必须一致：writer/coder/analyzer 请求 reader 使用 `need_evidence`，`acknowledged`
仅供 reader 确认回执。为兼容已有返回，编排器会将完成/确认状态下开头明确的转交指令纠正为
该角色允许的接力状态，再执行全部权限和调用预算检查；模糊、矛盾或不支持的请求明确报错，
不会据正文推定生产运行授权。事件记录、历史与实际图执行使用同一最终审计路由。
reader 默认回到请求方；要求“校验后直接返回人类”时保留该完成目标，避免重复回到 writer。
预算或权限阻止交接时，历史会标明未调用的对象、原因和原始请求；不会把未完成的交接显示为成功完成。
中文职责名称（如“交算例配置负责人（writer）”）与英文角色ID接受同一状态校验。
writer/analyzer对本轮限定的核对、预处理或分析已完成且无新增交接时，可以使用`completed`；
此状态不代表整体物理验收完成，不改变生产准入，不得为重复确认同一结论来回交接。
仅需项目接口、权限策略或编排器维护时，writer/coder/analyzer使用`maintenance_required`，
记录具体故障及修复标准。状态显示为内部维护停止，明确当前不会自动继续，不要求人类提交重试。
`blocked`仅用于需要人类补信息、决策或授权的情况；同时声明“人类无需回复”会触发有界自动修正，
不会直接改成完成。已有权限审计、手动停机门控、调用预算和最多两次自动交接修正仍然生效。
所有算例运行、分析和调试内容留在算例目录；自定义求解器源码、编译日志、manifest 和产物只留在
算例父目录共享 `localSolver/`。

终态 analyzer 默认读取 `task/evidence/run-<run_id>-analysis.json`，由 Python 从求解日志尾部
反向分块提取最近 200 个完整时间步，包括 deltaT/Courant、分场残差、连续性、迭代成本、计时、
bounding、fatal/NaN 及可用的拉格朗日颗粒指标。默认每批最多读取 256 MB，自动续扫至目标，
同时受累计 16384 MB 和 900 秒硬上限约束；不足 200 步时会记录停止原因和实际覆盖范围。
analyzer 只能对实际覆盖范围下结论。辅助日志默认保留最新 120 个且总量不超过 1024 MB；自动
轮转只作用于 `log/workflow/`，不会删除原生或失败求解日志。

每批结束会原子保存续扫游标到 `task/.runtime/evidence-cursors/`；日志 inode、大小或修改时间变化
时游标自动失效，达到目标或日志起点后自动删除。所有容量配置填写整数 MB，
`1 MB = 1024 * 1024 bytes`；analyzer 只在本次预处理停止后调用一次。

自定义求解器和运行时库默认禁止编译；授权后 coder 只能在
`CASE_COLLECTION/localSolver/solvers/<project>/`（求解器）或
`CASE_COLLECTION/localSolver/src/<project>/`（运行时库和其他模型）内使用受审计的 `wmake/wclean`。`Make/files` 必须且
只能声明一个指向 `localSolver/artifacts/<artifact-id>/` 的绝对 `EXE` 或 `LIB` 目标，不得写 OpenFOAM 安装树
或通过 Git/网络上传。高成本完整计算、停止活动计算、编译和破坏性清理都需要人类明确授权。

## 更新与验证

项目级功能、修复、配置和文档变更统一记录在 [CHANGELOG.md](CHANGELOG.md)，并随代码提交推送到
GitHub。今后每次项目更新都应在同一提交中补充该文件；算例目录中的 `task/history.md` 只记录对应
算例的 Agent 活动，不属于项目更新日志，也不得提交到本仓库。

editable 安装通常在 `git pull` 后不需要重装；若依赖、构建元数据或命令入口发生变化，则用
原先选择的 Python 环境重新安装。普通非 editable 安装每次更新后都需要重装。

```bash
cd /path/to/openfoam-codex-team/workflow_scripts
./test_project.sh
```

项目自测不依赖真实算例配置，会检查 Bash、Python、JSON Schema 和单元测试。

当 `preparsed` 模式缺少 PPTX 对应解析输入而交还人类时，返回要求会明确列出已有解析目录、允许解析原件或手工提供工况三种回复方式。材料尚未核验时，不将其描述为已确认的参数缺失；只有重提任务后才继续处理。

## 算例日志与临时文件长期规则

所有运行/验证日志归算例log/分类，完整运行须保留所有OpenFOAM软件输出；临时文件归temp/。确认无须保存的辅助日志及时清理，唯一失败/验收依据不得删除。分类、保留及历史迁移命令见[目录规则](docs/CASE_DIRECTORY_RULES.md)。

## 阶段交付与验证循环修复

阶段契约、启动检查与科学验收分离、受限后处理权限、停滞恢复及 2026-11-16 审计误报核查见 [阶段工作流说明](docs/STAGE_WORKFLOW.md)。旧任务不自动扩大授权；新增 `stage-status`、`stage-resume`，preflight 自动复用有效证据，强制重验需 `--force --reason`。
