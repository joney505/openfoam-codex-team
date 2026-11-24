# OpenFOAM 工作流免参数脚本

这些脚本是通用模板，不绑定具体算例。同时支持已激活虚拟环境和未激活的系统
Python 3.10-3.13。首次使用只编辑：

1. 从 `workflow.conf` 复制出的 `workflow.local.conf`：算例、OpenFOAM、权限、模型和超时。
2. `request.md`：首次工况与计算需求。
3. `adjustment.md`：后续修正要求，需要调整时再编辑。

两个需求模板包含 `EDIT_REQUIRED` 标记。填写完成后删除该标记，否则提交脚本会拒绝调用模型。

文档读取方式在 `workflow.local.conf` 中选择：

```bash
READER_ENABLED=true
READER_DOCUMENT_MODE="preparsed"
READER_DIRECTORIES=("references/parsed_paper")
```

`preprocess`（默认）先通过 MinerU 解析原始资料，失败时按配置使用本地回退解析。
`preparsed` 表示用户确认目录已经完整解析，直接读取非空 Markdown、TXT 或 HTML，
保留目录内图片作为按需回查附件，完全跳过 MinerU 和本地回退解析。每个指定目录至少
需要一份非空文本；仅有 PDF 或图片时会报错。已有 MinerU 输出目录也可在此模式下显式授权。
存在文本仅说明有可读输入，完整性仍需用户确认。

修改模式后执行 `./initialize.sh` 保存到该算例的 `task/workflow.json`，供后续任务使用。
不要通过重新初始化来切换正在运行的任务。旧工作流没有此字段时保持 `preprocess`。
`MINERU_ENABLED=false` 仅关闭 MinerU 调用，仍可能执行本地回退，与 `preparsed` 不同。

`./document_status.sh` 显示指定算例已保存的模式和配置目录中的可读文本；
`./agent_status.sh` 也会显示文档模式。也可从任意目录只读查询，省略 `--reader-dir` 时
使用最新提交记录中的资料目录，不会调用恢复逻辑、修改状态或启动解析：

```bash
openfoam-team document-status --case /path/to/case
openfoam-team document-status --case /path/to/case --reader-dir references/parsed_paper
```

首次执行：

```bash
cp workflow.conf workflow.local.conf
nano workflow.local.conf
```

`workflow.local.conf` 被 Git 忽略，避免把本机路径提交到仓库。脚本始终先加载受 Git 管理的
`workflow.conf`，再用 local 的同名设置覆盖；因此项目新增配置项会自动继承，而 local 中已有的
路径、权限和功能选择不会被更新覆盖。完整复制的旧 local 文件仍可继续使用。模板中的
`PROJECT_DIR` 会从脚本位置自动推导。默认 `PYTHON_ENV_MODE="venv"`；使用系统 Python 时改为
`PYTHON_ENV_MODE="system"`、`PYTHON_COMMAND="python3"`、`EXPECTED_VIRTUAL_ENV=""`，并先
`deactivate`。必须把
`CASE_DIR`、`CASE_COLLECTION_DIR` 和 `OPENFOAM_BASHRC` 占位符改为真实绝对路径。
`CASE_DIR` 必须是集合根的直接子目录，共享求解器库固定为 `CASE_COLLECTION_DIR/localSolver`。
三个固定脚本契约分别是
`RUN_SCRIPT`（生产计算）、`MESH_SCRIPT`（按当前算例生成网格并执行 `checkMesh`）和
`CLEAN_SCRIPT`（清除可再生成结果并保留基础算例）。writer 必须使用这些确切名称，不能另起
替代脚本。三个脚本都必须具有执行权限；生产和网格脚本必须包含当前算例可执行的真实流程；只有清理脚本允许采用通用安全
逻辑。runner 对所有文件严格只读；只允许请求启动 `RUN_SCRIPT`，发现问题交回 writer。
`RUNNER_SCRIPTS` 仅保留旧配置兼容用途，不再授予修改权限。修改任一入口名称后运行 `./initialize.sh`。
项目自测 `./test_project.sh` 不依赖这些算例路径。

writer 交接前必须在算例根目录执行 `openfoam-team script-check --case .`。该命令与编排器交接
门控使用同一实现，会一次报告全部缺失项；不得用自建 `grep`/`rg` 关键字检查代替。
随后执行 `openfoam-team preflight --case .`，取得与当前输入匹配的字典、网格和独立 smoke
证据。其时限默认每条命令 120 秒；支持 `--timeout`、`--steps` 及 `--solver-artifact-id`。
失败记录和副本保留供诊断，成功后仅保留报告与日志。详细限制见 [可靠性说明](../docs/reliability.md)。

reader 默认关闭。只有本次任务确实需要资料分析时设置：

```bash
READER_ENABLED=true
READER_DIRECTORIES=("references/papers" "references/datasets")
```

启用 reader 后，工作流会先对获准目录中的 PDF、DOCX、PPTX、XLS/XLSX、图片和 HTML 文件调用
MinerU MCP，再把解析结果交给 reader 分析。MinerU 输出固定保存在算例内
`papers/mineru_output/`，不会改变 MinerU 服务端默认输出目录，也不会参与资料指纹。当前默认
使用 WSL 本地 `http://127.0.0.1:8001/mcp`；不可连接时按有限次数重试，之后回退到本地解析器。
网页 URL 默认关闭，只有在 `workflow.local.conf` 中设置 `MINERU_ALLOW_URL=true` 才会访问。

相关配置：

```bash
MINERU_ENABLED=true
MINERU_MCP_URL="http://127.0.0.1:8001/mcp"
MINERU_OUTPUT_DIR="papers/mineru_output"
MINERU_RETRY_MAX_ATTEMPTS=3
MINERU_RETRY_INITIAL_DELAY=5
MINERU_RETRY_MAX_DELAY=30
MINERU_RETRY_MAX_TOTAL_SECONDS=90
MINERU_FALLBACK_ENABLED=true
MINERU_ALLOW_URL=false
```

解析诊断写入 `log/workflow/mineru-<source_hash>.log`，原始材料不覆盖，解析结果按内容 hash
缓存。MinerU 服务端可能上传本地文件进行处理；需要严格离线时应关闭 `MINERU_ENABLED` 或
使用本地回退解析。

reader 以编排器列出的 MinerU/回退文本作为全文检索和通读主输入。对已有解析结果的材料，
不得再次整篇读取、OCR 或提取原始 PDF、Office、图片和 HTML；只有解析文本形成候选证据后，
才回查原件中对应的页、节、图、表、公式、幻灯片或单元格，核对数值、单位、上下文和来源位置。
没有解析结果的纯文本/结构化数据集或解析失败材料才直接作为主输入。这样可以减少重复模型上下文，
同时保留可追溯的原始证据链。

目录必须位于算例内、真实存在且不含符号链接，不能是 `task/`、`log/`、`.git/` 或
旧算例内 `localSolver`。同时在 `request.md`/`adjustment.md` 写明分析目标。任务结束后建议恢复
`READER_ENABLED=false`；关闭时目录配置保持休眠，不会唤醒 reader。

首次任务启用 reader 时会先主动分析一次。后续 `submit_adjustment.sh` 即使仍保持
`READER_ENABLED=true`，也只有以下情况会在 writer 前主动调用 reader：

- 获准目录的文件集合或文件内容 SHA-256 指纹与 reader 上次实际调用时不同。
- `adjustment.md` 中明确设置 `READER_REQUEST: true`。

材料未变且指令为 `false` 时，adjustment 直接从 writer 开始，不产生首次 reader 模型调用。
writer/coder/analyzer 后续返回 `need_evidence` 时仍可唤醒 reader。内容指纹保存在
`task/reader-materials.json`，每次 reader 实际调用都会刷新；检测过程本身不调用模型。

## 本地编译授权

自定义求解器或运行时库默认禁止编译。需要时在 `workflow.local.conf` 明确设置：

```bash
ALLOW_SOLVER_COMPILE=true
```

调整文本中的自然语言授权不会代替该机器开关。授权后只允许 coder 在
`CASE_COLLECTION_DIR/localSolver/solvers/<project>/`（求解器）或
`CASE_COLLECTION_DIR/localSolver/src/<project>/`（其他模型）中执行受审计的 `wmake/wclean`。本轮涉及的
`Make/files` 必须且只能声明一个指向 `localSolver/artifacts/<artifact-id>/` 的绝对 `EXE` 或
`LIB` 目标；共享库应使用
`LIB`，不得添加虚假 `EXE`。`EXE` 通过本地 `-help` 检查，`LIB` 通过宿主求解器 `-libs`
加载检查；当前算例的有界 smoke test 由 writer 完成。执行 `./initialize.sh` 后，授权会写入
`task/workflow.json` 并对后续提交持续有效。要撤销，改为 `false` 并重新执行 `./initialize.sh`；
已在运行的提交仍使用提交时记录的授权值。

coder 路由和产物选择只有三个日常接口：

```bash
CODER_MODE="auto"          # auto、always、disabled
SOLVER_ARTIFACT_ID=""      # 非空时严格核对该 artifact
ALLOW_SOLVER_COMPILE=false # 持久授权开关；修改后执行 ./initialize.sh
```

机器清单位于 `localSolver/registry/solvers/`，人类说明位于 `localSolver/docs/solvers/`，二者由
编排器在 coder 返回 `solver_ready` 后更新。新编译产物必须说明代码功能及本任务为何需要编译，
这两项会写入算例 `task/history.md` 和共享库的人类说明。每次编译尝试（含失败或审计阻塞）
还会写入 `localSolver/registry/builds.jsonl`，记录代码功能、编译原因、命令、状态及任务来源；
说明缺失时交接被阻塞，history 会提示补充。构建通过只表示产物已生成，算例 smoke
及生产验证仍须分别完成。

然后在本目录执行对应脚本：

| 操作 | 脚本 | 是否有外部副作用 |
|---|---|---|
| 检查环境和配置 | `./check_environment.sh` | 否 |
| 初始化或显式更新 workflow.json | `./initialize.sh` | 写算例 `task/log` 和父目录共享 `localSolver` |
| 提交首次任务 | `./submit_task.sh` | 持久化请求并启动后台 Agent worker，随后返回 |
| 提交调整任务 | `./submit_adjustment.sh` | 持久化调整并启动后台 Agent worker，随后返回 |
| 评估或应用运行中时间步设置 | `./review_timestep.sh` | 默认只建议；启用应用后修改 controlDict |
| 分析已有求解日志 | `./analyze_log.sh` | Python 有界预处理后只读调用 analyzer |
| 发现或授权配置 forceCoeffs 参数 | `./discover_force_coeffs.sh` | 默认只报告；双重授权后可修改 controlDict |
| 查看当前 Agent、等待对象、下一目标和计算摘要 | `./agent_status.sh` | 否 |
| 查看全部或指定 run | `./list_runs.sh` | 否 |
| 查看求解进度、耗时和最新日志 | `./run_progress.sh` | 否 |
| 每 2 秒持续刷新高可读状态 | `./monitor.sh` | 否；`Ctrl-C` 只退出显示 |
| 停止指定或最新活动计算 | `./stop_run.sh` | 向计算进程组发停止请求 |
| 暂停算例并关闭全部工作流后台进程 | `./shutdown_workflow.sh` | 停止 Agent、watcher、复查 worker 和活动计算 |
| 重新启用已暂停的算例工作流 | `./resume_workflow.sh` | 恢复 timer/终态处理；不续接半途中止的 Agent 回合 |
| 恢复 watcher/终态处理器 | `./recover.sh` | 可能唤醒 analyzer |
| 生成并安装用户恢复 timer | `./install_recovery_service.sh` | 修改 systemd user 状态 |
| 查看恢复 timer | `./service_status.sh` | 否 |
| 检查项目代码与脚本 | `./test_project.sh` | 只写常规测试缓存 |

`stop_run.sh` 默认自动选择最新的 `queued/running/stop_requested` run。需要操作指定 run
时，在 `workflow.local.conf` 设置 `TARGET_RUN_ID`，完成后再清空。

`./run_progress.sh` 优先查看活动计算，空闲时查看最近一次已登记的计算。默认显示最近 20 行日志，
汇总最新 `Time`、求解器累计墙钟及 CPU 耗时，以及工作流自身的运行耗时。每次最多读取日志末尾 256 KiB。
用 `--watch` 每 2 秒刷新，按 `Ctrl-C` 退出显示。用 `--lines 0` 只看摘要。也可通过 `--case`、`--run-id`
指定目标，命令行参数优先于配置文件。

```bash
./run_progress.sh --watch --lines 30
./run_progress.sh --case /path/to/case --run-id <run_id>
```

提交脚本返回的 `task_id` 可在 `./agent_status.sh` 查看。实时节点状态保存在
`task/.runtime/agent-status.json`，由编排器原子更新，不写入 Agent 通信上下文，因此不会增加
模型调用或输入 token。worker 的详细输出位于 `log/workflow/submission-<task_id>.log`；
`monitor.sh` 只持续刷新状态摘要，按 `Ctrl-C` 不会停止 submission worker 或计算。
`stop_run.sh` 只负责已经登记的 OpenFOAM run，
不会终止正在准备算例的 agent worker。同一算例已有 submission worker 时，新提交会被拒绝。

需要关闭该算例由工作流启动的全部后台进程时执行：

```bash
./shutdown_workflow.sh
```

它先写入 `task/.runtime/workflow-shutdown.json` 暂停门禁，再停用该算例的 systemd user 恢复
timer，并关闭 submission/Codex 进程组、时间步复查 worker、活动 OpenFOAM 计算进程组、watcher
和终态 handler。PID 操作同时核对记录、启动时间、算例工作目录和 Python 模块名称，不使用宽泛
`pkill`。计算结果、日志、数据库和历史均保留。暂停期间新提交和 `recover.sh` 不会唤醒 Agent。

重新启用：

```bash
./resume_workflow.sh
```

恢复脚本删除暂停门禁；若恢复 timer 在关闭前处于活动状态，则重新启用，并处理尚未完成的终态通知。
已经中止的 Codex Agent 回合无法从生成中途续接，必须重新提交任务或 adjustment。已经停止的
OpenFOAM run 保留时间目录，可由新任务依据生产脚本的 `latestTime` 契约续算。

## Codex CLI 安全重试

Codex CLI 在调用开始阶段偶尔会因模型列表刷新、响应断流或模型列表 JSON 解析失败而退出。工作流
默认会对这类故障最多尝试 3 次：

```bash
CODEX_RETRY_MAX_ATTEMPTS=3
CODEX_RETRY_INITIAL_DELAY=15
CODEX_RETRY_MAX_DELAY=60
CODEX_RETRY_MAX_TOTAL_SECONDS=180
```

自动重试必须同时满足：错误命中内置瞬时故障白名单、失败 trace 中没有任何
`command_execution`、失败尝试没有产生非空结构化结果。每次尝试使用独立 trace/result 文件，
完整诊断写入 `log/workflow/codex-retry-<role>-<id>.log`；中间失败不写 `history.md`，成功后只增加
一条中文说明。认证失败、Schema 错误、已经执行工具命令或其他 Agent/OpenFOAM 错误不会重试。

这四项控制单次 Codex CLI 调用，不占用 `MAX_CYCLES`，也不会重启 OpenFOAM。`MAX_CYCLES`
控制 Agent 之间的修复路由，计算中断后的处理则由 watcher 和 run 自身的重启策略负责。修改配置后
执行 `./initialize.sh`，使数值写入算例的 `task/workflow.json`。

## 人类记录语言

优先查看 `task/current_status.md`：只显示最新结论、执行责任和待办，每次交接替换，
不叠加历史诊断。`history.md` 保留追加历史，技术详情默认折叠；完整机器证据仍在 events.jsonl。

详见[构建审计任务分工与误判说明](../docs/handoff-repair.md)。

构建审计中可由 coder 修复的问题，在已有编译授权且调用预算未耗尽时自动退回 coder；
不要求人类修改源码或再次授权。预算耗尽才请求人类决定继续或暂停，并给出重新提交方法。
权限、网络和越界行为不会因自动修复而获得放行。coder 构建通过后仍由 writer 接入算例并验证。
`agent_status.sh` 和 `monitor.sh` 显示当前任务的具体后续要求；`history.md` 明确区分人类待办与 Agent 执行任务。

`task/history.md`、`task/reader_report.md` 和 `task/case_conditions.md` 的人类可读内容尽可能使用中文。Agent 的摘要、详情、下一步、
证据说明、计算过程和风险说明均要求使用中文；命令、文件路径、配置键、变量名、单位、模型/求解器名
以及必须逐字保留的 OpenFOAM 原始报错不翻译，外文原始报错应附简短中文说明。该规则只作用于更新
后的新记录，不会重写既有 `history.md` 或 `events.jsonl`，也不会改变机器事件的 JSON Schema。
新 `history.md` 记录先显示状态和后续动作，再显示简要说明；文件、命令和日志仅展示前几项及
总数。完整证据保留在 `task/events.jsonl`，历史记录中的“就绪”不等于算例 smoke 或生产验证完成。

初始化会在缺失时创建 `task/case_conditions.md` 固定模板，且不会覆盖已有内容。writer 首次建例或
修改 `0/`、`0.orig/`、`constant/`、`system/`、`simulation_spec.json` 后必须同步更新对应章节；
缺少同步记录时编排器阻止交接。该文件保存当前有效值，历史过程仍只追加到 `history.md`。

## 可选性能报告接口

默认 `USE_PERFORMANCE_REPORT=false`。独立运行 `cpu_openfoam_benchmark` 后，在
`workflow.local.conf` 指定其 `results` 目录：

```bash
USE_PERFORMANCE_REPORT=true
PERFORMANCE_REPORT_DIR="/absolute/path/to/cpu_openfoam_benchmark/results"
./initialize.sh
```

工作流固定读取 `agent_report/report.json`。缺失或 schema 不匹配时跳过；报告仅提供建议，
`validated_by_openfoam_scaling` 与 `binding_verified` 表示建议和绑核是否得到实测验证。

`submit_adjustment.sh` 的首个 Agent 由 `workflow.local.conf` 控制：

```bash
# 全部可选值：auto、writer、coder、analyzer、reader
ADJUSTMENT_TARGET_AGENT="auto"
```

`auto` 保持 reader 指纹/显式请求检测，再进入 writer。显式 `writer`、`coder` 或 `analyzer` 跳过入口
reader 检查；后续仍可通过 `need_evidence` 唤醒已授权 reader。显式 `reader` 要求
`READER_ENABLED=true` 且资料目录非空。`runner`、`watcher` 均为非法值并在模型
调用前被拒绝；该配置只决定首个 Agent，不能绕过 coder 直接启动计算。提交后建议恢复 `auto`。

## 已有日志分析

无需活动 run，也不需要重新启动计算。自动选择 `log/` 中最新可解析求解日志：

```bash
ANALYZER_LOG_FILE=""
ANALYZER_LOG_REQUEST="分析数值稳定性、收敛、连续性与守恒、计算成本、终止状态，以及可用的湍流和拉格朗日颗粒指标。"
./analyze_log.sh
```

显式指定时填写当前算例内路径：

```bash
ANALYZER_LOG_FILE="log/reactingFoam-resume.log"
./analyze_log.sh
```

绝对路径也可使用，但解析后必须仍位于 `CASE_DIR/log/`；符号链接和算例外路径会被拒绝。Python
先生成 `task/evidence/existing-log-<analysis_id>.json`，再以只读 sandbox 调用 analyzer。
目标步数、单批容量、累计容量和最长秒数共同控制预处理。结论写入 `events.jsonl` 和
`history.md`，不会唤醒 runner、watcher 或执行 OpenFOAM。
该脚本以前台方式等待模型返回。

预处理器还会聚合 `warnings`：包括 `FOAM Warning`、JANAF 越界计数、有效范围、实际温度范围和
窗口频率，不把成十万行的重复正文交给模型。`postprocessing` 自动选择每个 function object 的
最新紧凑 `.dat/.csv/.xy` 数据段，每个文件有 4 MiB 上限，汇总最近最多 200 行的列趋势并保留
最后 5 行。默认最多 32 个数据集；`.gz` 颗粒轨迹、原始场和非表格输出被排除。

三路或多路质量流量具有共同时间时会生成 `derived_metrics.boundary_mass_flux`。它只表示边界
有符号通量；瞬态可压缩域还需要域内质量累积率，不能直接将该值称为质量守恒误差。

## 运行中时间步调优

`review_timestep.sh` 只针对已有的单个 `running` run；也可在 `TARGET_RUN_ID` 指定该 run。
默认 `TIMESTEP_APPLY=false`，只调用只读 analyzer 给出建议，不修改算例。允许实际应用时：

```bash
TIMESTEP_APPLY=true
TIMESTEP_AUTO_VERIFY=true
TIMESTEP_AUTO_ROLLBACK=true
```

保存配置后执行 `./review_timestep.sh`。writer 仅审核 analyzer 返回的精确动作，实际修改由
编排器限制在 `system/controlDict` 顶层的 `deltaT`、`adjustTimeStep`、`maxCo`、
`maxDeltaT`；修改前快照保存于 `task/timestep-snapshots/`。后台 verifier 等待新增时间步，
只分析修改后的日志。出现 fatal/NaN、残差明显恶化、连续性误差过高或 Courant 数明显超调时，
analyzer 会提议回滚，writer 审核后恢复快照。

快照名称为 `<review-id>.before.controlDict`，记录字段为 `rollback_snapshot`；它只保存修改前状态，
从不作为求解器输入，OpenFOAM 始终读取 `system/controlDict`。旧记录中的 `snapshot` 仍可用于回滚。
reader 的机器证据若给出明确且适用的 `deltaT`/`maxCo`，自动调优不得偏离；证据冲突、单位或适用性
不明确时也会停止自动调整。确需强制绕过时，只在 `workflow.local.conf` 设置：

```bash
TIMESTEP_FORCE_REFERENCE_OVERRIDE=true
TIMESTEP_FIXED_DELTA_T="0.0001" # 或只填写 TIMESTEP_FIXED_MAX_CO
```

强制绕过不跳过求解器能力、数值硬边界和语法校验。自定义求解器默认支持 `maxCo`；源码没有
检测到 `setDeltaT.H`、`runTime.setDeltaT()` 或等效调用时不会提前拒绝，但会标记必须进行运行后
验证。有效步长由连续 `Time =` 差值复核，未生效时 verifier 提出回滚。

终态计算结束后，编排器会先生成 `task/evidence/run-<run_id>-analysis.json`，目标读取求解日志
最近 200 个完整时间步，而不是最后 200 个结果文件。Python 按低容量批次自动反向续扫；不足
目标时证据包显式标记覆盖受限和停止原因。analyzer 默认只读该证据包，禁止对超过
64 MiB 的原始日志做全文件 `cat/rg/grep/awk/sed/wc`。日志与保留上限在配置中调整：

```bash
WORKFLOW_LOG_MAX_FILES=120
WORKFLOW_LOG_MAX_MB=1024
ANALYZER_EVIDENCE_TARGET_STEPS=200
ANALYZER_EVIDENCE_BATCH_SCAN_MB=256
ANALYZER_EVIDENCE_TOTAL_SCAN_MB=16384
ANALYZER_EVIDENCE_MAX_SECONDS=900
```

所有 `*_MB` 配置均使用整数 MB，`1 MB = 1024 * 1024 bytes`。单批限制峰值工作集，累计容量
和秒数限制总成本；达到任一上限后即使不足 200 步也会停止并报告 `coverage_limited=true`。
每批游标位于 `task/.runtime/evidence-cursors/`，异常退出后可续扫；日志变化会使旧游标失效。
模型仅在本次 Python 预处理结束后调用一次，不会按批次产生模型调用。

`log/` 根目录只放原生 OpenFOAM 求解、网格和后处理日志；编译、smoke、字典、submission 与
Agent 辅助日志固定进入 `log/workflow/`。辅助日志按上述双上限删除最旧文件，原生日志只告警、
不自动删除。workflow 启动时 watcher 设置 `OPENFOAM_TEAM_MANAGED=1`，完整生产输出只写入
`log/run-<run_id>.log`。人工在算例根目录执行 `./run_case.sh` 时，整个生产流程同时显示并写入
`log/run-direct.log`；续算追加，全新计算将旧文件固定轮换为 `log/run-direct.previous.log`。
脚本不得对单个主求解器另做重定向，否则会破坏完整生产记录。

主日志使用固定阶段标记，托管索引为 `log/workflow/run-<run_id>-stages.json`；人工日志被
`analyze_log.sh` 处理时生成 `log/workflow/run-direct-stages.json`。索引只含行号、字节偏移和状态。
`RECONSTRUCT_POLICY="latest"` 为默认值，可改为 `all` 或 `none`。重构只发生在完整生产计算确认
到达 `endTime`、所有 processor 最新时间一致、求解成功并准备转交人类之后。测试、smoke、失败、
中断或仅交 analyzer 判断的运行不重构；默认命令为 `reconstructPar -latestTime -newTimes`。

人工运行前必须加载 OpenFOAM 环境。脚本把除 `0/` 外的根数值目录视为串行/已重构时间记录：
没有时间和 processor 目录时全新运行；只有根时间时从最新完整时间继续；存在 processor 时检查
数量、连续编号和各 rank 最新时间一致后续算。两类目录同时存在时以完整 processor 结果为准，
但根时间不得更新。分区不完整、并行数变化或时间不一致时脚本必须停止，不自动清理或覆盖。

人工执行不会创建 watcher run，也不会自动唤醒 analyzer。完成后可设置
`ANALYZER_LOG_FILE="log/run-direct.log"` 再执行 `./analyze_log.sh`。留空时自动选择器也会在该文件
是最新可解析求解日志时选中它。

人类固定最大 Courant 数：

```bash
TIMESTEP_FIXED_MAX_CO="0.5"
TIMESTEP_FIXED_DELTA_T=""
```

人类固定时间步：

```bash
TIMESTEP_FIXED_MAX_CO=""
TIMESTEP_FIXED_DELTA_T="0.0001"
```

两项不能同时填写。固定 `maxCo` 会设置 `adjustTimeStep yes`；固定 `deltaT` 会设置
`adjustTimeStep no`。人类固定值优先，但不能绕过硬边界和语法检查。若仅需意见，保持
`TIMESTEP_APPLY=false`。

## forceCoeffs 参数发现与配置

`FORCE_COEFFS_REVIEW=true` 时先识别 Foundation/ESI 发行版并检查本机 `libforces.so` 中的
`forceCoeffs` 注册符号；能力不足就跳过。首次建议只授权发现：

```bash
FORCE_COEFFS_AUTO_DISCOVER=true
FORCE_COEFFS_CONFIGURE=false
./discover_force_coeffs.sh
```

analyzer 只读检查算例，自动提取可唯一确定的 patch、参考密度/速度/面积/长度、中心和方向；不唯一
参数会连同候选、证据位置、计算过程和风险写入 `task/history.md` 与 `task/events.jsonl`，且不会调用
writer 或修改文件。确认候选后，将需要锁定的非空值填入 `workflow.local.conf`；这些值会成为 Agent
不得改变的人工覆盖。随后显式授权配置并重跑：

```bash
FORCE_COEFFS_AUTO_DISCOVER=true
FORCE_COEFFS_CONFIGURE=true
./discover_force_coeffs.sh
```

只有 analyzer 返回无歧义、高置信且有证据/计算的参数集，writer 以只读权限原样审核通过，并通过
编排器确定性校验，才会修改 `system/controlDict`。强可压缩、变密度、反应流或多相算例若不适合
当前固定 `rho rhoInf` 定义，会阻止自动配置。发现模式产生一次模型调用；配置模式在参数合格时
通常产生两次调用。自动发现默认关闭，因此不执行脚本时没有额外模型消耗。

活动计算可保持运行，但热配置要求 `runTimeModifiable=true`；否则返回 `restart_required`。
`review_timestep.sh` 不会自行重复参数发现，应先执行本脚本，再做时间步审查。laminar、RAS、LES
均可审查；若日志包含拉格朗日数据，还分析颗粒 Courant 数、parcel 数量/质量和跟踪失败。单次
窗口不构成时间步独立性证明。

不要使用 `. script.sh` 或 `source script.sh`，应直接执行 `./script.sh`。

项目维护自动接力、未完成任务保留及配置入口优先级见 [交接修复规则](../docs/handoff-repair.md#项目维护自动接力与原任务续接)。维护需求不再仅停止等待人工重提。
