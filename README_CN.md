# OpenFOAM Codex 四 Agent 工作流

面向 WSL2/Linux 的 LangGraph 1.x 工作流，通过已登录的 Codex CLI 调用四个权限隔离角色：

- `coder`：编写和修改算例、运行脚本，执行有界字典/网格验证，不承担完整计算。
- `runnner`：只确定运行命令并交给 watcher，不分析日志，不修改算例输入。
- `analyzer`：只读分析日志和结果，提出修复、时间步调整或回滚意见。
- `reader`：仅在每个任务由人类显式启用时读取获准的论文、数据集和辅助材料，提供可定位证据。

非 AI watcher 在独立进程组中运行 OpenFOAM，记录 PID、心跳、超时和退出码。正常完成、失败、
超时、人工停止和进程中断都会自动唤醒 analyzer。角色名 `runnner` 按既有接口保留三个 `n`。

> 日常使用从“快速开始”和“常用命令”开始。安装迁移、权限细节和故障处理见
> [完整操作手册.md](完整操作手册.md)。

## 快速开始

### 1. 选择 Python 环境并安装

要求 Python 3.10-3.13、LangGraph 1.x、Codex CLI 和可用的 OpenFOAM 环境。
虚拟环境方式（默认）：

```bash
cd /path/to/openfoam-codex-team
source /path/to/python310-venv/bin/activate
python -m pip install -e .
codex --version
openfoam-team --help
```

不要在在线安装中加 `--no-build-isolation`。如出现 `UNKNOWN-0.0.0`，说明旧版
setuptools 未能读取项目元数据；清理方法见完整操作手册 13.2。
项目保留 `setup.py` 作为旧版 pip/setuptools 的 editable 安装兼容入口。

目标电脑的系统 Python 及依赖已就绪时，可不激活虚拟环境：

```bash
deactivate 2>/dev/null || true
cd /path/to/openfoam-codex-team
python3 -m pip install --user -e . --no-deps
export PATH="$HOME/.local/bin:$PATH"
openfoam-team --help
```

### 2. 配置一个算例

复制通用模板为本机配置，再编辑本机文件：

```bash
cd /path/to/openfoam-codex-team/workflow_scripts
cp workflow.conf workflow.local.conf
nano workflow.local.conf
```

`workflow.local.conf` 已被 Git 忽略，脚本会优先读取它；因此切换算例不会污染项目提交。

至少填写：

```bash
CASE_DIR="/absolute/path/to/CASE"
OPENFOAM_BASHRC="/absolute/path/to/OpenFOAM/etc/bashrc"
RUN_SCRIPT="run_case.sh"    # coder 必须创建、runnner 必须启动的唯一主入口
MESH_SCRIPT="validate_mesh.sh" # coder 必须创建的唯一网格生成与验证入口
CLEAN_SCRIPT="clean_case.sh"   # coder 必须创建的唯一清理入口
RUNNER_SCRIPTS=()           # runnner 额外可修改的辅助脚本
READER_ENABLED=false        # 本任务明确需要资料分析时才改为 true
READER_DIRECTORIES=("references/papers" "references/datasets")
```

`RUN_SCRIPT` 会自动加入 runnner 白名单，不需要在 `RUNNER_SCRIPTS` 重复填写。
三个名称都是固定工作流契约，必须互不相同，coder 不得自行更换或猜测名称。
生产脚本和网格脚本必须按当前算例的求解器、网格工具、并行方案及字典编写，不能使用
`true`、纯输出或只运行 `checkMesh` 的占位内容；清理脚本可以使用通用安全逻辑。
编排器会检查三个脚本存在、不是符号链接、具有执行权限且 `bash -n` 通过，并检查前两个脚本包含实际
求解和网格生成命令。runnner 只能修改和启动 `RUN_SCRIPT`，后两个脚本始终只读且禁止启动。
修改任一名称后必须执行 `./initialize.sh`，否则提交会因配置不一致而停止。

reader 使用双重门控：只有 `READER_ENABLED=true` 且 `READER_DIRECTORIES` 至少包含一个算例内
真实目录时才会唤醒。目录树不能包含符号链接，也不能与 `task/`、`log/`、`.git/` 或
`SOLVER_WORKSPACE` 重叠。任务后建议把开关恢复为 `false`；开关关闭时即使保留目录也不会调用
reader。资料分析目标写在 `request.md` 或 `adjustment.md` 对应栏目。

二选一配置 Python 模式：

```bash
# 已激活虚拟环境
PYTHON_ENV_MODE="venv"
PYTHON_COMMAND="python3"

# 或直接使用系统 Python（执行前不能有活动虚拟环境）
PYTHON_ENV_MODE="system"
PYTHON_COMMAND="python3"
EXPECTED_VIRTUAL_ENV=""
```

`PROJECT_DIR` 默认从脚本位置推导。

### 3. 检查并初始化

```bash
./check_environment.sh
./initialize.sh
```

初始化只创建/更新算例内的 `task/`、`log/` 和受限 `localSolver/` 工作区，不运行求解器。

### 4. 填写并提交任务

编辑 [request.md](workflow_scripts/request.md)，删除 `EDIT_REQUIRED` 标记后执行：

```bash
./submit_task.sh
```

任务必须明确工况、单位、边界条件、网格、求解器能力、成功标准、计算授权、资源和停止条件。
脚本完成环境与配置检查后，会先持久化请求，再启动独立的 agent 提交 worker 并立即返回
`task_id`、worker PID 和 `log/submission-<task_id>.log`。coder/runnner 的准备过程不再占用
当前终端；同一算例同一时间只允许一个提交 worker，防止并发修改算例。

### 5. 查看状态

```bash
./show_status.sh
./list_runs.sh
./monitor.sh
```

`monitor.sh` 中按 `Ctrl-C` 只退出显示，不停止计算。需要停止已登记的 run 时使用
`./stop_run.sh`。

## 常用命令

所有脚本均直接执行，不使用 `. script.sh` 或 `source script.sh`。

| 目的 | 命令 | 说明 |
|---|---|---|
| 环境检查 | `./check_environment.sh` | 检查虚拟环境、Codex、OpenFOAM 和算例配置 |
| 初始化 | `./initialize.sh` | 创建或更新 `task/workflow.json` |
| 首次任务 | `./submit_task.sh` | 提交 `request.md` |
| 调整任务 | `./submit_adjustment.sh` | 提交 `adjustment.md` |
| 时间步审查 | `./review_timestep.sh` | 默认只建议，可显式授权应用和回滚 |
| 状态摘要 | `./show_status.sh` | 显示配置、agent submissions、runs 和最近历史 |
| run 列表 | `./list_runs.sh` | 可通过 `TARGET_RUN_ID` 指定 run |
| 持续监控 | `./monitor.sh` | 只读跟踪历史、事件和日志 |
| 停止计算 | `./stop_run.sh` | 停止指定或最新活动 run |
| 恢复扫描 | `./recover.sh` | 恢复 watcher 或补做终态处理 |
| 安装恢复服务 | `./install_recovery_service.sh` | 安装 systemd user timer |
| 服务状态 | `./service_status.sh` | 查看恢复 timer |
| 项目自测 | `./test_project.sh` | 不依赖具体算例配置 |

脚本参数、副作用和 `forceCoeffs` 配置见
[workflow_scripts/README.md](workflow_scripts/README.md)。

## 工作流路线

```text
human --显式授权--> reader --> coder -> runnner -> watcher -> analyzer -> human
                         ^       |                         |
                         +-------+----------按需证据-------+
                   ^                       |
                   +-------- coder <-------+ 需要修复/重跑

running log -> analyzer -> coder 审核 -> 受限 controlDict 修改
                                   -> 后台复查 -> 必要时回滚
```

`submit_*` 脚本把 reader/coder/analyzer/runnner 准备阶段交给独立 submission worker；runnner
请求计算后再由 watcher 接管 OpenFOAM 进程。两层后台进程均使用独立会话和算例内日志。
退出码为 0 只代表命令正常结束，最终是否满足收敛、守恒和用户成功标准由 analyzer 判断。

## 算例内数据

```text
CASE/
├── log/                              # 所有运行、验证和编译日志
├── localSolver/                      # 可配置名称；只允许本地求解器源码/二进制
│   ├── src/
│   └── bin/
└── task/
    ├── events.jsonl                  # Agent 机器通信
    ├── history.md                    # 仅供人类阅读，Agent 禁止读取
    ├── reader_report.md              # reader 固定人类报告，所有 Agent 禁止读取
    ├── evidence/                     # reader 结构化机器证据包
    ├── runs.jsonl                    # watcher 生命周期事件
    ├── timestep-tuning.jsonl         # 时间步建议、应用和复查记录
    ├── timestep-snapshots/           # controlDict 调整前快照
    ├── workflow.json                 # 算例工作流配置
    ├── workflow.sqlite3              # LangGraph checkpoint
    ├── runs.sqlite3                  # run 状态数据库
    └── .runtime/                     # Codex trace、结果和 watcher 日志
```

`history.md` 使用 `Asia/Shanghai` 时间，格式为：

```markdown
## 2026-07-29 14:01:45 coder
### 检测变更并准备重跑
### 状态：(ready_for_run)
详情：
- ...
```

每条记录的二级标题固定为上海时区的时间戳加署名；摘要和状态使用三级标题。后续
`详情/文件/命令/日志/下一步` 正文格式保持不变。

`reader_report.md` 每次追加同一时间段落，固定顺序为 `需求/发现`、`数据/证据`、
`文档位置/分析`。每项证据必须引用获准材料的相对路径及页、节、图、表、公式、行、列或键；
综合结论必须列出所有参与材料的位置和推导过程。其他 agent 读取 `task/evidence/*.json`，不读取
人类报告。

直接 CLI 可重复传入 `--reader-dir references/papers` 来显式启用；脚本方式必须使用上述
`READER_ENABLED` 双重门控。reader 单任务调用次数受 `MAX_CYCLES` 限制。

## 发布调整

上一轮终止后编辑 [adjustment.md](workflow_scripts/adjustment.md)，写清：

- 关联的 task/run ID 和具体日志。
- 保持不变的几何、物性和边界条件。
- 修改目标、原因和新值。
- 是否允许停止、重启、完整计算或本地编译。
- 调整后的验证标准。

删除 `EDIT_REQUIRED` 后执行：

```bash
./submit_adjustment.sh
```

默认禁止在已有活动 run 时提交普通调整，避免修改正在使用的算例输入。

## 运行中时间步审查

默认仅获取建议：

```bash
TIMESTEP_APPLY=false
TIMESTEP_FIXED_MAX_CO=""
TIMESTEP_FIXED_DELTA_T=""
./review_timestep.sh
```

允许 coder 审核后应用，并自动复查和回滚：

```bash
TIMESTEP_APPLY=true
TIMESTEP_AUTO_VERIFY=true
TIMESTEP_AUTO_ROLLBACK=true
./review_timestep.sh
```

人类固定值在 `workflow.local.conf` 中填写，二者互斥：

```bash
TIMESTEP_FIXED_MAX_CO="0.5"      # 固定 maxCo，deltaT 项保持空
TIMESTEP_FIXED_DELTA_T="0.0001" # 固定 deltaT，maxCo 项保持空
```

时间步审查适用于 laminar、RAS 和 LES，并预留拉格朗日颗粒判据：

- 公共指标：Courant 数、逐场残差、连续性误差、迭代成本、fatal/NaN。
- RAS：额外检查 `k/epsilon/omega/nut` 和 bounding。
- LES：比较统计窗口和频谱，不要求瞬时相位逐点重合。
- Lagrangian：检查颗粒 Courant 数、parcel 数量/质量、丢失颗粒和跟踪失败；物理出口逸出、
  壁面捕集和注入不能仅凭数量变化判错。

## forceCoeffs 审查

工作流先识别 Foundation 或 ESI/OpenCFD，再检查本机 `FOAM_LIBBIN/libforces.so` 是否包含
`forceCoeffs` 注册符号。能力不足时自动跳过，不配置、不读取也不调用该 function object。

项目模板默认：

```bash
FORCE_COEFFS_REVIEW=true
FORCE_COEFFS_CONFIGURE=false
```

只有确认 patches、密度、速度、参考面积/长度、中心和方向均正确后，才可将
`FORCE_COEFFS_CONFIGURE=true`。活动算例还必须满足 `runTimeModifiable=true`；否则保持文件
不变并报告需要重启。

analyzer 可比较 `Cd` 均值、`Cl RMS`、峰值、频率和 Strouhal 估计。频率窗口至少覆盖五个
参考对流时间 `lRef/UInf`。单个窗口不能证明时间步独立性或物理有效性。

## 自动恢复

手动扫描：

```bash
./recover.sh
```

需要 WSL/systemd 重启后定时扫描：

```bash
./install_recovery_service.sh
./service_status.sh
```

若计算进程仍在而 watcher 丢失，恢复监控；若计算进程已经丢失，标记 `interrupted` 并唤醒
analyzer。恢复机制不会伪造计算继续，是否从最新时间重启仍由算例策略决定。

## 自定义求解器边界

默认禁止编译。只有明确设置 `ALLOW_SOLVER_COMPILE=true` 或 CLI 使用
`--allow-solver-compile` 才允许 coder 执行受审计的 `wmake`。

- 源码、`Make/`、中间文件和二进制只能位于 `CASE/<solver_workspace>/`。
- `Make/files` 的 `EXE` 必须指向 `<solver_workspace>/bin/`。
- 禁止修改 OpenFOAM 安装树、写 `$FOAM_USER_APPBIN` 或使用 `sudo wmake`。
- 禁止 Git remote、commit、push/pull/fetch、SSH/SCP、远程 rsync、curl/wget 上传。
- runnner 对整个求解器工作区只读。

完整审计规则见手册“自定义求解器”章节。

## 复制到其他电脑

复制项目源码，不复制 `.venv`、Codex 凭据或 OpenFOAM 安装目录。目标电脑需要：

1. 选择 Python 3.10-3.13 虚拟环境或系统 Python 模式。
2. 使用选定解释器安装本项目；已有运行依赖时可加 `--no-deps`。
3. 安装并登录 Codex CLI。
4. 安装对应发行版的 OpenFOAM。
5. 复制 `workflow_scripts/workflow.conf` 为 `workflow.local.conf`，再编辑本机配置。
6. 算例若同时复制，重新执行 `./initialize.sh` 更新绝对路径和三个固定脚本契约。

默认 Python 3.10、虚拟环境、系统 Python 和离线安装的完整命令见完整操作手册。

## 角色、模型和 API

- 角色职责：[prompts.py](src/openfoam_team/prompts.py)
- LangGraph 路由：[workflow.py](src/openfoam_team/workflow.py)
- Codex CLI 和 API 备用语法：[codex_backend.py](src/openfoam_team/codex_backend.py)
- 角色结果 Schema：[agent_result.schema.json](schemas/agent_result.schema.json)
- 时间步结果 Schema：[timestep_result.schema.json](schemas/timestep_result.schema.json)
- 编译/上传审计：[compile_policy.py](src/openfoam_team/compile_policy.py)
- forceCoeffs 能力与解析：[force_coeffs.py](src/openfoam_team/force_coeffs.py)

临时模型通过 `workflow.local.conf` 的 `MODEL` 或 CLI `--model MODEL_ID` 指定。切换到 SDK/API 时必须
保留相同的 `invoke(role, case_dir, prompt) -> dict` 契约、Schema、沙箱和 watcher 边界。

## 验证

使用已选定的 Python 环境执行（虚拟环境或系统 Python 均可）：

```bash
cd /path/to/openfoam-codex-team/workflow_scripts
./test_project.sh
```

该脚本不依赖真实算例配置，会检查所有 Bash 脚本、JSON Schema、Python 编译和单元测试。
