# 阶段交付、授权与重复验证控制

角色仍负责具体操作，writer 负责统筹阶段交付。启动检查、基线计算、数值验证、科学验收分别记录；科学验收 pending 不表示启动检查失败，也不自动取消已经明确授予的基线阶段权限。求解崩溃、发散、守恒异常仍须按证据定位，不能借阶段规则绕过。

## 2026-11-16 00:39 事件核查

原始记录：`of10/temom-bubble-test/task/events.jsonl`，时间 `2026-11-16T00:39:39+08:00`，task ID `92246d1e-e4c4-4a53-8b9f-baa593f074b7`。

事件把读取本地 `finiteVolume/cfdTools/general/include/gh.H` 的命令标为“禁止远程 Git/网络传输命令”，将 coder 转给 human。旧正则 `gh\b` 在路径中也匹配 `gh.H`，之后不可自动重试规则覆盖了原交接。该命令只有 tail、cat 和管道，不包含网络命令。这次停止是命令分类误报，不是构建缺少授权，也不是科学验收失败。04:07 的只读哈希核验才重新进入 analyzer；04:09 的源码审查提出累计工具缺口，这些后续技术问题与 00:39 的审计误报应分开记录。

修复按完整命令词识别网络工具，并屏蔽 cat/head/tail 等读取命令的字面文件参数；命令替换、进程替换、解释器中的实际执行及后续网络命令仍接受审计。真实未授权编译、网络和越界目标仍禁止自动重试。原始事件、history、trace 和构建产物不作追溯改写。

## 默认改进

- 每轮结构化结果提供 `stage_delivery`：具体问题 `question`、指标 `metric`、含来源的判据 `criterion`、紧凑证据文件 `evidence`、决定 `decision=advance/repair/block`、后续动作 `next_action`。旧回报可为 null，旧任务的运行授权不变。新提示词要求交付，因此新交付自动启用重复检测。
- 相同角色交接、输入哈希、有效证据内容与运行身份再次出现时，调度器交给 writer 合并任务；同一停滞复现后保存为 `scheduling_paused`，不伪称物理失败或缺少编译授权。重命名证据、时间戳与执行耗时不算新信息。大于 8 MiB 的文件须先形成紧凑指标报告；该检测不会自动审查原始大场文件。
- `preflight` 默认复用输入、环境、产物、证据日志均有效且覆盖足够的报告。依赖改变后分别检查字典与网格组件；产物变更保守地重验。`--force --reason '新故障证据/新问题'` 才能强制重验。smoke 仍绑定完整输入，不按文本猜测物理等价性。每次重验使用独立 `log/workflow/preflight-<ID>/`，旧证据不覆盖。
- analyzer 在独立 `analysis/<task_id>/` 编写和执行后处理脚本；额外可写目录仅为 `log/postprocess/<task_id>/`。原算例输入、结果和共享库只读，网络关闭，不可运行求解、网格或生产入口。通用只读 analyzer 调用保持只读。该边界由 Codex 沙箱工作目录与 writable_roots 配置落实。

## 显式阶段授权

在原始人类请求或 adjustment.md 添加下面的一行 JSON。角色输出不能创建或扩大此授权；无该行的既有任务沿用原启动策略，不推断获得新权限。

```text
STAGE_CONTRACT: {"id":"bubble-baseline-1","phase":"baseline","owner":"writer","goal":"获得约定时间跨度内的热流和质量收支基线","case_dir":"/absolute/case","allowed_purposes":["diagnostic"],"max_end_time":0.2,"max_ranks":2,"max_wall_seconds":86400,"max_runs":4,"parameter_bounds":{"0/alpha.air:internalField":[0,0.2]},"stop_patterns":["FOAM FATAL ERROR","Segmentation fault"]}
```

这是使用示例，不是对任何现有算例的授权或建议阈值。阈值须来自用户目标及证据；角色提出的新标准只能标为建议。

`phase` 支持 `startup`、`baseline`、`numerical_validation`、`acceptance`；它描述本合同目标，不从角色措辞自动升级。下个阶段需人类新合同明确范围。`allowed_purposes` 可为空（仅准备）或列出 diagnostic/production；预算都是正数，超时 0 不允许。参数范围仅支持文件中唯一的简单标量条目（包括 uniform scalar），不支持向量、嵌套重名条目或任意模型切换。首个执行回执冻结物理输入、网格；后续只允许声明的标量变化，超出范围需新合同。运行脚本仍通过固定入口审计，核数检查依据 decomposeParDict；此功能不是操作系统级资源调度器。

队列入口与 watcher 实际启动前均检查算例身份、用途、endTime、参数范围、核数、单次墙钟预算及阶段累计运行次数。人工停止优先；stop_patterns 是原始 stdout/stderr 中的字面停止标记，watcher 分块扫描并保存游标，不是物理守恒分析器。科学量停止条件应由阶段脚本可靠地产生对应停止标记并返回失败。

现有请求中的明确生产禁止继续有效，不能用 production 阶段合同覆盖。对于“当前不自动启动四组150 s生产”，production 用途被拒绝，达到 150 s 的计算也不能改标 diagnostic 绕过。自然语言保护是保守补充，关键数值边界以显式合同为准。

阶段交付状态包括 startup_check、scientific_acceptance、last_delivery，与授权分别存储。`reported_passed` 仅表示 analyzer 提供了有证据的验收回报，不是调度器独立证明科学结论。

## 查看与恢复

```bash
openfoam-team stage-status --case /absolute/case
openfoam-team stage-resume --case /absolute/case --max-cycles 3
```

`task/.runtime/stage.json` 保存目标、下一角色、候选身份、原请求、证据和阶段状态。恢复增加的是调度预算，运行合同、累计运行次数和权限不变；已有活动计算或工作流锁会拒绝并发恢复。该命令会前台执行后续工作，需保持会话。旧任务没有阶段检查点时不能用此命令凭空恢复。长期运行的旧 worker 不会热更新 Python 模块；应在安全停止点使用新进程续接，不要并发启动第二个工作流。

## 验证边界

回归测试覆盖原始 gh.H 命令到 analyzer 的完整路由、真实网络命令拦截、已授权基线启动且科学验收 pending、150 s 禁令及用途伪装、停滞恢复、证据内容变化、阶段预算、沙箱参数和缓存失效。单元测试中的运行与 Codex 调用使用替身，不代表真实算例、MPI、模型方程或全时段物理验收已通过。

另以 Foundation OpenFOAM-10 的独立临时算例实测串行预检及缓存失效、MPI 阶段授权运行与 watcher 接管；这些工程集成检查不代表用户传热算例或物理模型验收。
