# OpenFOAM Codex Team

面向 WSL2/Linux 的 LangGraph 1.x OpenFOAM 多 Agent 工作流。项目通过 Codex CLI 协调
reader、writer、coder、runner 和 analyzer，并由独立 watcher 执行和监控长时间计算。

```text
human -> [reader] -> writer -> runner -> watcher
                    |  ^                   |
                    |  +---- analyzer <----+
                    +-- need_solver -> coder -> writer
```

## Agent 分工

| Agent | 职责 | 边界 |
|---|---|---|
| `reader` | 从授权材料中提取可定位的数据和证据 | 默认不唤醒，不修改算例 |
| `writer` | 编写算例文件和固定运行脚本，执行有界验证 | 不开发或编译本地求解器 |
| `coder` | 检索、开发和授权编译共享本地求解器或模型 | 不修改算例文件 |
| `runner` | 审核生产运行请求并交给 watcher | 不分析日志，不修改算例输入 |
| `analyzer` | 分析日志、结果、稳定性和运行期指标；在独立目录生成派生分析 | 原始输入/结果只读，不运行求解或修改物理模型 |

正常完成、失败、超时、人工停止或进程丢失后，watcher 都会触发后续状态处理。算例文件、
OpenFOAM 原生日志、Agent 通信记录和人类记录均按固定边界管理。

每个初始化算例都会创建 `task/case_conditions.md`。该文件按固定章节保存当前有效的控制方程、
几何、物性、物理模型、初始/边界条件、网格、时间推进、求解控制和验证依据。writer 是唯一写入者；
相关字典发生变化时必须同步更新并通过交接审计。历次修改过程仍只追加到 `task/history.md`。

## 文档与交接状态

使用 `openfoam-team document-status --case /path/to/case` 可查看文档预处理方式及是否需要 MinerU。
完整已解析目录可配置 `READER_DOCUMENT_MODE=preparsed`，跳过再次解析。

所有 Agent 的人类需求统一追加到算例 `task/history.md`，包含问题对象、原因、修正责任和回复方式。
reader 的请求确认使用 `acknowledged`，文献证据使用 `evidence_ready`；其他角色请求 reader 必须
使用 `need_evidence`。编排器校正明确交接指令与完成状态的冲突，并让历史、事件与实际执行使用同一路由；
reader 收到“校验后直接返回人类”要求时，完成后结束本轮交接。

完整配置与边界见 [中文使用说明](README_CN.md)，本次变更见 [更新记录](CHANGELOG.md)。

按阶段交付、显式预算授权、验证复用及调度暂停恢复见 [阶段工作流说明](docs/STAGE_WORKFLOW.md)。

## 快速开始

要求 Python 3.10-3.13、Codex CLI，以及已经安装并可加载的目标 OpenFOAM 版本。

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

创建本机配置：

```bash
cd workflow_scripts
cp workflow.conf workflow.local.conf
nano workflow.local.conf
./check_environment.sh
./initialize.sh
```

编辑 `request.md` 并删除 `EDIT_REQUIRED` 后，提交首次任务：

```bash
./submit_task.sh
./agent_status.sh
```

后续调整通过 `adjustment.md` 和 `./submit_adjustment.sh` 提交。详细安装、配置、任务发布、
运行恢复和故障处理请阅读 [中文项目说明](README_CN.md) 与
[完整操作手册](完整操作手册.md)。脚本参数见
[workflow_scripts/README.md](workflow_scripts/README.md)。

writer 准备好三个固定脚本后，使用编排器自身的契约检查器验证：

```bash
openfoam-team script-check --case /absolute/path/to/CASE
openfoam-team preflight --case /absolute/path/to/CASE
```

脚本检查一次列出全部问题；随后 preflight 在独立副本执行字典、网格和有界串行 smoke
检查。两者通过后才允许交给只读 runner。任何输入、网格或脚本变化都会使验证失效。
preflight 仅证明数值启动检查通过；工程结论仍需要按算例进行收敛、守恒、独立性和基准验证。
本轮可靠性修复、迁移说明和验证范围见 [可靠性说明](docs/reliability.md)。

## 可选性能报告

CPU/MPI/OpenFOAM 测试由独立项目 `cpu_openfoam_benchmark` 执行。此工作流只在显式启用后读取
该项目 `results/agent_report/report.json` 的精简报告，不运行基准，也不会强制采用推荐 ranks。
在 `workflow_scripts/workflow.local.conf` 设置：

```bash
USE_PERFORMANCE_REPORT=true
PERFORMANCE_REPORT_DIR="/absolute/path/to/cpu_openfoam_benchmark/results"
```

然后运行 `./initialize.sh` 更新算例配置。目录留空、文件缺失或报告无效时，普通工作流继续运行。
报告中的 OpenFOAM scaling 和 MPI 绑核验证状态必须与 rank 建议一起阅读。

## 共享 LocalSolver

### 交接和终态边界

角色状态与下一执行者必须一致，中文职责名称与英文角色ID使用相同检查。
`pending_actions`可记录后续建议，不以数组是否为空强制改写状态。
本轮实际要继续执行的工作由`next_request`明确交接。状态页的提交结束不代表算例整体完成。
writer/analyzer完成本轮限定的核对、预处理或分析后可用 `completed` 结束；这不代表
整体物理验收通过，也不改变生产准入。不得为了再次确认同一结论循环交接。
需要修改工作流接口、权限策略或编排器时，用 `maintenance_required` 停在项目内部维护，
记录具体故障、影响、修复动作和通过标准；状态页明确尚未自动继续，不要求人类提交重试。
只有确实需要人类提供信息、决定或授权时才使用 `blocked`，并写出具体回复内容。
“人类无需回复”与 `blocked` 冲突时自动交回原角色修正，不能直接当作任务已完成。

求解器开发负责人完成文档补充或已有数据处理准备后，以 `need_writer` 交给算例配置负责人，
由后者核对配置、准备处理脚本并组织分析。该交接不要求新建产物，也不更换已接入求解器；
不能直接交只读的 runner 修改脚本。角色状态或交接对象错误会在任务预算内自动返回原角色
修正最多两次，保留已完成工作及审计信息；修正不会授予计算或编译权限，持续失败才停止。
`need_writer`携带完整`solver_manifest`时登记候选身份，交writer执行指定候选预检；
预检通过并返回`ready_for_run`后才接入。纯文档交接不要求候选，不新增返回状态。

同一算例集合使用一个共享目录：

```text
CASE_COLLECTION_DIR/localSolver/
├── solvers/             # 自定义求解器 EXE 工程
├── src/                 # 运行时库和其他模型 LIB 工程
├── artifacts/           # 编译产物
├── registry/solvers/    # Agent 使用的机器 manifest
├── docs/solvers/        # 人类可读说明
├── logs/                # 编译日志
└── validation/          # 构建验证资料
```

编译默认关闭，必须按任务明确授权。工作流禁止修改 OpenFOAM 安装源码，并禁止把本地求解器
源码或产物上传到远程仓库。

既有产物的文档引用可由coder通过受支持接口追加，无需重新编译：

```bash
openfoam-team solver-add-references --case /path/to/case \
  --artifact-id example-v1 --expected-sha256 <登记的SHA256> \
  --reference docs/models/example-v1.md
```

该命令验证产物哈希及环境，只追加共享`docs/`内存在的文件，保留原引用、
身份、适用范围及验收状态，刷新登记摘要并记录引用更新事件。

### 求解器验收后的整理与隔离

同一算例的同一求解器系列完成物理验收后，只保留一个最新可用的正式源码项目、
运行产物及必要依赖库。保留更新记录、最终版本哈希、验收结论和复现说明；清理被替代的
源码、编辑备份、编译中间文件、临时测试项目和无引用旧产物。诊断或构建通过不触发清理。
清理前须核对所有算例引用、活动运行和依赖，不得影响其他算例；旧登记须通过受支持的
登记管理流程退役，缺少该接口时报告维护需求，不得先删产物或私改机器登记。
不重写 Git 历史，不清空工作流事件、执行回执或验收所需原始证据。

自定义程序和库使用独立名称、独立路径，禁止覆盖原生文件或修改全局环境。
自定义路径仅在调用它的子进程生效，库仅由需要它的算例显式加载。
验收需同时检查自定义运行和关闭自定义调用后的原生运行。

[求解器技术档案维护规范与14节模板](docs/SOLVER_DOSSIER.md)涵盖开发、交接和最终复核。共享库从 `docs/README.md` 进入技术档案索引。

最终保留的每个自定义求解器和依赖库必须在共享目录
`docs/models/<artifact-id>.md` 保存完整中文技术说明，由 `docs/models/README.md`
统一索引，并在对应 manifest 的 `references` 中引用。该说明独立于自动生成的登记摘要。
必须写清实际采用的控制方程、闭合关系、源项、变量及单位、耦合与离散方法、
适用条件和源码实现位置，区分原生方程、自定义模型与诊断公式。
每项公式、参数及数据须关联论文页码/公式号、DOI、OpenFOAM版本及源码位置，
或输入数据路径与版本/哈希；说明处理、拟合、推导及相对来源的实现差异。
最终验收和旧版清理前核对文档与实际源码、启用配置、产物及验证证据一致；
关键内容或来源缺失时不得宣布文档验收完成，后续修改须同步更新说明、索引及更新记录。

## 更新记录

项目的每次功能、修复、配置和文档更新记录见 [CHANGELOG.md](CHANGELOG.md)。GitHub 的
[Commits](https://github.com/joney505/openfoam-codex-team/commits/main/) 页面保留逐提交差异。

项目级更新写入 `CHANGELOG.md`；算例目录中的 `task/history.md` 只记录对应算例的 Agent 活动，
不会提交到本仓库。

## 验证

```bash
cd workflow_scripts
./test_project.sh
```

该命令检查 Bash 语法、Python 单元测试与编译，以及 JSON Schema。

## 算例日志与临时文件长期规则

所有运行/验证日志归算例log/分类，完整运行须保留所有OpenFOAM软件输出；临时文件归temp/。确认无须保存的辅助日志及时清理，唯一失败/验收依据不得删除。分类、保留及历史迁移命令见[目录规则](docs/CASE_DIRECTORY_RULES.md)。
