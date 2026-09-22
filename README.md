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
| `analyzer` | 只读分析日志、结果、稳定性和运行期指标 | 不执行计算，不修改文件 |

正常完成、失败、超时、人工停止或进程丢失后，watcher 都会触发后续状态处理。算例文件、
OpenFOAM 原生日志、Agent 通信记录和人类记录均按固定边界管理。

每个初始化算例都会创建 `task/case_conditions.md`。该文件按固定章节保存当前有效的控制方程、
几何、物性、物理模型、初始/边界条件、网格、时间推进、求解控制和验证依据。writer 是唯一写入者；
相关字典发生变化时必须同步更新并通过交接审计。历次修改过程仍只追加到 `task/history.md`。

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

## 可选多核基准

项目根目录的 `benchmark_parallel.sh` 会创建临时三维标准算例，扫描串行和多个 MPI ranks，并把
机器 JSON、中文总结和固定测试日志写入根目录 `performance_profile/`。普通工作流默认完全
不读取结果；在 `workflow.local.conf` 设置 `USE_PARALLEL_PROFILE=true` 后重新执行 `initialize.sh`，
才会向 Agent 提供压缩建议。报告没有自动过期时间，只在人工重新运行完整基准成功后替换。
基准脚本和报告不属于 `workflow_scripts/`，因此复制脚本到新算例时不会重复复制。
基准脚本不读取算例配置；测试参数通过根脚本支持的 `PARALLEL_BENCHMARK_*` 环境变量设置。
候选根据可用 CPU、物理核心数和最大 ranks 自动生成；可选逐核亲和性测试会输出平均值为 1.0 的相对计算权重，
用于异构核心识别和绑核参考，不自动转换为 OpenFOAM 网格分区权重。

## 共享 LocalSolver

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
