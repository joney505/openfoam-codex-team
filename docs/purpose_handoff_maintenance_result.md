# 调度暂停后的审核用途持久化修复

## 问题与修复

维护对象为`src/openfoam_team/workflow.py`。已复现：writer通过准入且返回ready_for_run后，重复交接暂停和循环预算暂停都会先改写result.status，导致原保存条件失效，approved_run_purpose沿用旧值。修复前定向回归的四个子场景均失败，见`log/validation/purpose-handoff-before.log`。

现于全部准入检查完成后、调度状态改写前捕获审核用途，再写入返回状态和阶段检查点。仍仅接受通过准入的writer结果，不从算例规格推断用途，不改变恢复入口、候选身份、授权范围或运行策略。

## 验证结果

- `tests/test_run_purpose.py`新增两类暂停、两种用途的组合回归：使用临时算例，真实执行工作流节点、阶段检查点保存、resume_stage读取、队列及运行数据库保存；替代外部角色调用和进程创建，未启动OpenFOAM。
- 检查恢复的runner提示、watcher任务策略和子进程环境用途一致；runner填写timeout_seconds=86400，运行记录仍为86400；diagnostic重构策略为none，production保持latest。
- 检查脚本缺失、preflight失效、阶段交付不完整、用途无效四类准入失败：均不启动队列，不更新原审核用途。
- 修复后的早期定向测试曾因测试夹具复用被改写对象、命令规范化和无新增证据再次触发暂停而失败；相关输出保留于`log/validation/purpose-handoff-after.log`和`log/validation/purpose-handoff-regression.log`。已修正测试夹具，保留防重复交接规则；最终完整套件中两个新增测试及全部原用途测试通过。
- 已执行`PYTHON_COMMAND=/home/joe/agent/.venv/bin/python3 bash workflow_scripts/test_project.sh`，退出码0；246项测试，跳过2项需显式启用的真实OpenFOAM集成测试。Bash语法、Python编译及JSON Schema检查全部通过。完整输出见`log/validation/purpose-handoff-project.log`。
- `git diff --check`通过。本轮未修改原算例、共享求解器库、原生OpenFOAM、机器登记或全局环境，未远端推送。

## 原任务继续顺序

先交回算例配置负责人（writer），复用直径0.1 m算例当前有效输入和启动证据，核对身份后明确交付diagnostic用途，不重复相同网格或smoke，不手改旧检查点。

随后计算执行负责人（runner）仅交付`bash ./run_case.sh`，范围0—6e-7 s、2进程、timeout_seconds=86400，诊断跳过重构，保存完整托管日志和真实退出码。writer整理逐步真实e/rhoE/rhoU/phi/rho/U/p/T、首次警告上下文、前后状态及匹配网格身份，再交结果分析负责人（analyzer）。不自动推进0.02 s，不清理旧证据，不新增编译。

本轮仅完成工作流维护。实际有限诊断尚未执行，温度适用性、能量相容性、守恒、壁面分辨率、网格与时间步独立性及稳态或统计稳定性仍待后续证据；本报告不构成科学验收。
