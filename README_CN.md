# OpenFOAM Codex 五 Agent 工作流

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
| `analyzer` | 只读分析结果、错误和运行期指标 | 不修改文件，不执行算例 |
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

## 可选的单机 MPI 多核性能基准

基准不属于日常任务必需步骤，也不调用 Agent。确认当前 OpenFOAM 环境和配置后执行：

```bash
cd /path/to/openfoam-codex-team
./benchmark_parallel.sh
```

该脚本不读取算例的 `workflow.conf` 或 `workflow.local.conf`；测试规模、重复次数、逐核测试和最大
ranks 可通过同名 `PARALLEL_BENCHMARK_*` 环境变量在执行时覆盖。

脚本生成临时三维 `blockMesh + simpleFoam` 标准算例，测试串行以及多个 MPI ranks，每个配置先预热再
重复计时。完成后在项目根目录 `performance_profile/` 写入 `parallel_profile.json`、中文
`parallel_profile.md` 和 `logs/`。失败不会替换已有机器报告；成功的新测试会替换旧报告。
候选核数根据可用 CPU、物理核心数和最大 ranks 自动生成。默认还会用 `taskset` 对每个可用逻辑 CPU 执行短负载，
生成平均值为 1.0 的相对计算权重和优先 CPU 顺序；该结果用于亲和性参考，不会自动写入网格分区。
报告同时给出各候选 ranks 的整数 `processorWeights` 候选及 rank-to-CPU 顺序，但必须核对当前
OpenFOAM 版本和 MPI 绑核方式后才能人工采用。

基准脚本和报告不放入 `workflow_scripts/`，复制该目录到新算例时不会产生重复文件。默认
`USE_PARALLEL_PROFILE=false`，workflow 完全不读取报告。需要用于后续算例时，在
`workflow.local.conf` 改为 `true` 并执行 `./initialize.sh`。结果长期有效，不按日期自动失效；硬件、
WSL 资源、OpenFOAM 或 MPI 变化后是否重测由人类决定。报告只代表标准 `simpleFoam` 负载，复杂物理
或不同规模算例仍应做短程扩展测试。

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
`disabled` 禁止自动或显式进入 coder。编译仍必须单次设置 `ALLOW_SOLVER_COMPILE=true`。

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

编译采用逐任务授权：自然语言中的“允许编译”不能替代 `ALLOW_SOLVER_COMPILE=true`。任务结束后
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

reader 获准运行时，编排器会优先调用 WSL 本地 MinerU MCP 解析 PDF、Word、PPT、Excel、图片、HTML
和显式允许的网页 URL，再把解析结果交给 reader。输出固定放在算例内的
`papers/mineru_output/`，MinerU 不可用时有限重试后回退到本地解析器。详细配置和数据外传说明见
`workflow_scripts/README.md`。

解析文本是 reader 的主要工作输入；原始文件只在解析结果已经定位出候选证据后，按页、节、图、表、
公式、幻灯片或单元格做最小范围复核，不再整篇重复读取。无解析结果的数据集或解析失败材料除外。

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
