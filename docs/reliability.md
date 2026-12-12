# 可靠性更新与验证范围

本轮更新针对 2026-09-22 审查确认的十项缺陷，保持五角色流程与现有 CLI，收紧生产准入。

## 三阶段更新与升级注意事项

五个 Agent 与交接路径保持不变。升级后请在下一次生产运行前重新执行 preflight。
旧报告缺少完整步数、求解器摘要和递归检查记录，不能直接作为新准入证据。

1. SQLite 事务保护终态，已受理的停止请求保存 stop_requested_at。启动进程保存
   worker_exit 与 worker_end。恢复监控优先核对退出记录，缺失记录且进程消失时仍标记
   interrupted。升级前已启动的任务没有新版退出记录。
2. smoke 按递增的 Time 和对应的 ExecutionTime、ClockTime 计数，必须完成全部请求步数。
   自定义求解器缺少这些日志时会拒绝放行。报告绑定求解器实际路径、SHA-256 及产物 ID。
   递归字典检查跳过 polyMesh、triSurface、geometry 目录和 stl、obj、gz 文件。
3. --total-timeout 默认 600 秒，单命令使用剩余预算和 --timeout 的较小值。
   复制和摘要等文件操作在检查点核对预算，不能中途抢占单次文件操作。
   阶段监控读取 OpenFOAM 的 nProcs，超限判失败，结束时检查剩余日志。
   这依赖程序输出，无法作为操作系统级 CPU 配额。预检保存数值摘要、告警与覆盖范围，
   阻断 NaN 和 Inf。残差、守恒、Courant 数和物理验收阈值需根据具体工况确定。

## 行为变化

- runner 使用只读沙箱，发现脚本问题交回 writer；原 RUNNER_SCRIPTS/runner_editable_scripts
  配置为迁移兼容保留，不再赋予修改权限。0/ 初始场纳入保护，输入扫描跳过结果时间目录和 processor 树。
- 运行命令解析后使用固定 `/bin/bash` argv 执行，不再将模型字符串交给 login shell。
  环境由启动工作流前加载的 OpenFOAM 环境继承，生产脚本不应依赖登录 shell 的额外副作用。
- 每个 run 由文件锁保证 watcher 独占；子进程先等待启动握手，PID 和状态成功保存后才执行脚本。
  并发恢复不重复启动；启动前收到停止请求时取消启动。
- run 保存 coder 模式、指定产物、coder 调用预算、reader 实际调用计数和资料授权；终态恢复沿用同一策略。
  旧记录缺少策略时禁止 coder，并耗尽默认资料调用预算，要求重新提交明确任务。
- 人工 stop 后 analyzer 仍执行一次分析，但不自动转入修改或重启。
- 工作流、时间步审核、forceCoeffs 配置使用同一算例操作锁。直接 CLI 与后台任务默认均拒绝在活动
  计算中启动修改流程；原 ALLOW_ADJUSTMENT_DURING_ACTIVE_RUN 映射至显式 --allow-active-run。
- 已登记 artifact 的环境、路径、类型和二进制摘要不可改写；启动前复核选定产物。
  需要重新编译时使用新 artifact ID。当前环境指纹仍由 WM_PROJECT、版本、WM_OPTIONS、WM_COMPILER 组成。
- 时间步回滚只还原该次修改的控制字段，保留后来修改的 endTime、输出设置与 function objects。
  若同一时间步字段被其他操作改变则报告冲突；旧快照缺少 controls_after 时不自动回滚。
- 专项 writer 审核使用只读沙箱；异常路径也会完成 guard 恢复。maxDeltaT 已限制步长时，不因
  调整 maxCo 后有效步长不变而自动判定失效。
- file_change、未知工具事件、损坏 trace 均阻止自动重试。AGENT_TIMEOUT_SECONDS 默认 1800 秒，
  超时终止该调用及其工具进程，不自动重试。与 CODEX_RETRY_MAX_TOTAL_SECONDS 的重试等待预算分开。
- wheel/sdist 携带 Schema 与初始化模板，普通安装与 editable 安装使用同一套源资源。

## 新的生产准入

writer 在输入和脚本准备完毕后执行：

```bash
openfoam-team script-check --case /path/to/case
openfoam-team preflight --case /path/to/case --steps 10 --timeout 120
# 若选用了共享求解器产物，在 preflight 命令追加：
# --solver-artifact-id <artifact-id>
```

preflight 将 0/、constant/、system/ 复制到 temp/ 的专用目录，检查字典与 checkMesh，
再以 controlDict 的 application（或指定本地产物）执行串行、有界 smoke。
只在副本中调整起止时间、写出周期及自适应设置；不写生产场，也不覆盖原 controlDict。
每条命令默认最多 120 秒，可设置 1–3600 秒；步数可设置 1–100。日志固定保存到
log/workflow/preflight-*/preflight-*.log，报告保存到 task/validation/preflight.json。
成功后清除该次临时副本，失败保留副本和错误记录。固定日志不参与普通辅助日志轮转。

报告绑定输入、基础网格、脚本、证据日志 SHA-256 和 OpenFOAM 环境。writer 交接、排队和
watcher 启动时检查证据；变更后必须重新验证。工况文档不得保留“待建立”状态，实际工况输入
发生变化时文档内容也必须更新，不能仅在 files_changed 中声称更新。

当前 preflight 是初始条件下的数值启动验证，已用 Foundation 10 小型单区域算例验证；不等同于
生产网格/时间步独立性、空间场可信度或物理基准验证。它要求已生成网格与可独立读取的初始输入，
不接受输入树中的符号链接。多区域、非零起始时刻、外部 include、必须从专有 checkpoint 启动等
算例可能需要扩展相应验证适配，失败时保持阻断，不跳过检查。完整网格复制需要相应额外磁盘空间。

生产退出码 completed、preflight 的 numerical_startup_only 和 analyzer 的 validated 是不同证据：
前两者由进程与本地检查确定；validated 仍是模型基于证据的评估，不能直接作为工程认证。
仍须按工况定义收敛、守恒、目标量稳定性及独立性阈值，保存基准来源。

## 升级与测试

更新代码后建议重新执行 initialize.sh，继承新增 Agent 时限配置。首次生产前由 writer 生成
preflight 记录；正在运行的旧计算不会被本次仓库更新主动停止。

```bash
./workflow_scripts/test_project.sh
# 已加载 Foundation 10 环境时，显式运行小型串行与双核 MPI 集成测试：
OPENFOAM_TEAM_INTEGRATION=1 PYTHONPATH=tests:src python3 -m unittest test_openfoam_integration -v
```

集成测试只在临时目录创建 1000 单元、10 步的均匀流计算，不触碰业务算例。
MPI 需要本机 socket 权限。常规 CI 不运行依赖本机 OpenFOAM 的测试；会验证 Python 版本矩阵、
单元/并发回归以及离开源码目录后的 wheel 安装、Schema 读取和算例初始化。

2026-09-22 本地验证：项目检查通过，110 项测试中 108 项通过、2 项按默认配置跳过；
随后显式启用 Foundation 10 集成测试，串行预检与双核 MPI watcher 两项均通过。
Python 3.10–3.13 的远程 CI 矩阵已配置，本地结果不代表该矩阵已经全部执行。

进一步的自动物理验收、通用 MPI/续算模板及更细粒度的文件读取隔离需要专门设计，当前实现不宣称
已覆盖所有 OpenFOAM 分支、求解器和多物理模型。共享环境的 ABI 扩展指纹与历史 trace 自动归档仍可后续完善。

## 验证组证据（2026-11-02）

`write_run_evidence` 自动匹配 `task/.runtime/*/execution.json` 的 `cases.*.log`；多个匹配时要求显式选择回执。回执须提供 `manifest_sha256`，同目录保留 `manifest.json`；每组须提供 `case_path`、`physical_time_range_s`、`log`、`log_byte_start`、`log_byte_end`、`log_segment_sha256`，以及 `postprocessing` 中的 `path` 和 `sha256`。路径限于算例内部，后处理还须位于对应组的 postProcessing 下；摘要或区间不符时停止，不退回根算例数据。

输出 `openfoam-grouped-solver-evidence/v1`，保留每组配置、日志来源和覆盖；独立组不能拼成一条收敛曲线。表格按声明的时间范围筛选，有界读取不足时保留覆盖限制。回执最多 4 MiB、128 组，每组最多 128 个表，日志受总容量和时间预算限制。新派生包使用独立文件名，原证据不覆盖。

启动时的 `Enabling floating point exception trapping` 不是崩溃；真实 `Floating point exception` 仍报告。执行回执及其哈希只能确认来源与执行证据，不证明配置从未变化，也不替代质量、能量、数值独立性及模型验收。

## 快速状态查询（2026-11-02）

`agent_status.sh` 只查询已初始化算例，不加载 OpenFOAM、检查运行脚本契约或调用 Codex。CLI 的 `agent-status`、`status` 分支在工作流及模型依赖导入前返回。状态查询只读提交记录和运行数据库，不再自动修复失效 worker，也不初始化、迁移数据库；失效状态仍明确提示，可用 `recover.sh` 显式恢复。运行数据库忙等待最多100毫秒，读取失败时保留 Agent 状态并提示重试。已有提交锁占用时，不因隔离环境无法查看 PID 就宣称 worker 已退出。

## coder 请求实现审查（2026-11-02）

coder 可用 `need_analysis` 直接交 analyzer 审查方程映射或候选实现，随后 analyzer 以 `proposal_ready` 交 writer 组织修正或接入验证。该状态沿用原编译审计及调用预算；如携带候选 `solver_manifest`，执行完整的环境、路径、哈希及不可变版本登记检查，仍不把候选设置为工作流的当前接入产物。单纯审查问题允许不携带 manifest；`solver_ready` 仍必须有完整 manifest。审查交接不授予生产运行权限，也不替代算例验收。

## 应用与配套库选择（2026-11-02）

coder 单独返回库的 `solver_ready` 时，如当前产物是已登记且环境、哈希核验通过的 application，则只登记该库，保留当前应用 ID。人类固定应用 ID 时同样允许登记配套库，不允许静默替换应用；库自身仍需完整登记核验。原生求解器加运行时库，以及原来以库为当前产物的流程，继续允许库作为选定产物。`need_analysis` 候选仍不自动切换接入产物。这样指定应用完成的 preflight 不会因随后登记依赖库而被错误拒绝。

## 运行用途审核与传递（2026-11-02）

`run_purpose` 是结构化回报字段，仅接受 `diagnostic`（有界诊断验证）或 `production`（生产计算）。writer 在 `ready_for_run` 时确认范围，runner 在 `launch_requested` 时必须填写相同用途；不一致时返回 writer 复核，计算不排队。审核结果保存为状态的 `approved_run_purpose`，排队时写入运行记录 `task_policy.run_purpose`，监控子进程从持久化记录读取，不能用父进程环境或交接文字替代。诊断环境固定重构策略为 `none`；生产沿用配置策略。旧记录无此字段时保留原 production 语义，不自动重解释或重启。

## 人类记录格式（2026-11-02）

后续所有角色的 history.md 条目，在状态后固定排列“当前进度、具体需求、交接对象、待办内容、详情”。`summary` 写进度及影响，`specific_request` 写问题目标、范围和验收条件，`pending_actions` 逐项写下一执行方的操作与完成标准，`next_request` 保留完整交接要求。编排器统一排版；角色不直接修改历史。旧回报缺少新字段时保留完整原交接文字，不虚构已完成事项或外部决策。

详情保留全部说明、证据、文件、命令、日志及产物清单，不隐藏关键依据或只列前五项。角色名同时显示中文职责；叙述使用完整中文，必要标识符、配置键、原始报错、数值及单位原样保留。不得用“按第N项”“同上”“见旧记录”代替关键内容。过去的历史不重写，避免改变既有证据。

## 核验报告审计兼容（2026-11-03）

元数据 Python 子集支持列表 append，以及精确形式 `lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest()`（或参数自身 read_bytes）的纯哈希助手；不接受默认参数、可变参数、未知表达式或重绑定。仅在带引号的数据块整体通过语法树检查时排除其中的命令文字；后续实际 shell 操作仍检查。未知导入及复制等未核验逻辑继续保守审计，不将任意 Python 视为安全。
