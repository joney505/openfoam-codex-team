# 算例目录、日志与临时文件长期规则

所有运行、验证和辅助检查日志必须在当前算例的 `log/` 内分类保存，不使用根目录 `log.*`、`logs/` 或 task/.runtime/*.log。临时文件统一放当前算例 `temp/`，例如 temp/mpi、temp/python-cache。0/、constant/、system/、结果时间目录、processor*/ 和 postProcessing/ 按OpenFOAM原生结构保存，不能为“整理”破坏求解器可读结构。task/中的数据库、状态、交接和证据是持久项目记录，不是临时文件，不得随temp清理。

|位置|用途|
|---|---|
|log/run-<run_id>.log|watcher托管的完整一次运行，保持数据库路径兼容|
|log/run-direct.log、log/run-direct.previous.log|人工完整运行与固定上一份，按现有续算/轮换规则|
|log/mesh/|网格生成、转换、检查的原始程序输出|
|log/solver/|独立验证或非托管脚本的求解器输出|
|log/parallel/|分解、重构、映射|
|log/postprocess/|后处理程序stdout/stderr；数值数据仍在postProcessing/|
|log/validation/|字典检查及辅助验证|
|log/workflow/|环境、脚本启动、agent、watcher和测试套件日志|
|analysis/<task_id>/|独立派生分析脚本和数据；原始算例数据只读，临时文件置于该目录的 temp/|
|temp/|算例临时文件、MPI会话缓存等可再生成中间数据|

完整运行日志必须保留该次所有OpenFOAM软件的命令、stdout/stderr和退出失败信息，不能只有主求解器的末尾输出。托管生产仍由watcher统一捕获，脚本继承stdout/stderr，不另开生产日志；原有运行库索引保持有效。独立脚本可同时保留分类单程序日志和完整运行日志。重跑用新算例目录或既有托管run ID，不覆盖独有失败或验收证据。

人类入口为log/README.md。历史迁移必须停止相关写入程序，先列清单，再按原字节移动并校验SHA256，记录log/layout-migration.json；不改写历史manifest来冒充原始路径。对原路径按迁移索引找新路径；重复辅助日志还须跳转到retained副本。不得因目录整理重新计算、清空结果或覆盖同名文件。共享localSolver的构建登记审计按共享库规则保存，本条不会迁走不可变制品和登记依据。

确认不需要保存的log应及时清除：先确认完整运行、失败定位、物理验收和复现引用是否依赖它。允许清理有同字节保留副本的重复辅助日志、已明确废弃且无证据用途的辅助日志；保留理由/路径或清理记录。禁止仅凭年龄、大小、末尾End或“看起来重复”删除唯一日志。当前提供的自动清理只删同类别、逐字节一致、无失败标记的辅助日志，完整运行、网格、求解器和并行软件日志不自动删。

维护命令（默认仅预览，确认无活动写入后apply）：

```bash
python3 -m openfoam_team.case_layout --case /absolute/case
python3 -m openfoam_team.case_layout --case /absolute/case --apply --prune-duplicates
```

该规则对后续agent、算例脚本和人工作业长期有效。新算例初始化创建log/、log/workflow/和temp/；writer负责脚本与入口，runner遵守托管捕获，analyzer通过log/读取。
