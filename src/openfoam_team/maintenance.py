"""Project repair execution and fresh-process continuation of suspended case work."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from .prompts import CHINESE_OUTPUT_REQUIREMENT


def project_workspace() -> Path:
    root = Path(__file__).resolve().parents[2]
    if not (root / 'workflow_scripts/test_project.sh').is_file():
        raise OSError('自动维护要求可写的项目源码检出，当前安装未提供源码与项目验证入口。')
    return root


def maintenance_prompt(state, events, workspace: Path) -> str:
    return f"""你是项目维护负责人（maintenance），执行工作流项目修复，不是求解器开发角色。
唯一写入工作区：{workspace}。算例与共享求解器库只读；不得修改机器记录、已登记产物、原生OpenFOAM或全局环境。
原任务：{state['request']}
原任务ID：{state['task_id']}
保留的未完成任务（按原交接顺序）：{json.dumps(state.get('suspended_tasks', []), ensure_ascii=False)}
当前机器事件：{json.dumps(events[-12:], ensure_ascii=False)}
必须实际执行诊断、修复命令和有针对性的回归测试，并运行 PYTHON_COMMAND={sys.executable} bash workflow_scripts/test_project.sh。
不得只写建议、要求人类重试、代替其他角色宣布物理验收或启动计算；不执行远端推送。
保留所有其他角色尚未完成的目标、请求、候选身份和授权边界，不重新采用配置文件中的特殊入口。
修复及验证结束使用completed，next_request首行明确交回原请求角色，或交writer/coder/analyzer完成必要专项工作；
如需专项工作也可使用need_writer、need_solver、need_analysis。专项工作结束后仍需继续未完成的原任务。
只在真正缺少人类信息、权限或调用预算时blocked，写清实际所需操作。run_command必须为空，solver_manifest必须为null。
仅报告实际执行的命令、修改和结果，最终严格按给定JSON Schema输出。
{CHINESE_OUTPUT_REQUIREMENT}
"""


def validate_maintenance(result):
    result = dict(result)
    if result.get('run_command') or result.get('solver_manifest'):
        result['status'] = 'blocked'
        result['next_request'] = '人类：维护回报越过运行或求解器登记边界，请检查维护记录；原任务已保留。'
        return result
    root = project_workspace()
    checked = subprocess.run(
        ['bash', 'workflow_scripts/test_project.sh'], cwd=root,
        env={**os.environ, 'PYTHON_COMMAND': sys.executable},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600,
    )
    result.setdefault('commands', []).append(f'PYTHON_COMMAND={sys.executable} bash workflow_scripts/test_project.sh')
    if checked.returncode:
        result['status'] = 'issue'
        result['summary'] = '项目维护验证未通过，原任务与未完成目标已保留。'
        result['next_request'] = '交 maintenance：根据验证失败修复项目，保留原任务目标；无需人类重复授权编译。'
        result.setdefault('details', []).append(checked.stdout[-12000:])
    else:
        result.setdefault('details', []).append('编排器独立执行项目验证通过，恢复原任务不代表物理验收通过。')
    return result


def continue_in_fresh_process(case_dir, thread_id, state, backend, recursion_limit, allow_active_run):
    """Load repaired Python code without hot-reloading an executing graph."""
    from .storage import case_paths
    import uuid
    output = case_paths(case_dir)['runtime'] / f'continuation-{uuid.uuid4().hex}.json'
    payload = dict(case_dir=str(case_dir), thread_id=thread_id, state=state,
                   schema_path=str(backend.schema_path), model=backend.model,
                   recursion_limit=recursion_limit, allow_active_run=allow_active_run,
                   output=str(output))
    process = subprocess.run([sys.executable, '-m', 'openfoam_team.maintenance'],
                             input=json.dumps(payload), text=True, check=False)
    if process.returncode:
        raise RuntimeError(f'维护后续接进程失败，原目标保留在检查点；退出码{process.returncode}')
    try:
        return json.loads(output.read_text())
    finally:
        output.unlink(missing_ok=True)


def main():
    from .codex_backend import CodexCliBackend
    from .workflow import _invoke_persistent
    payload = json.load(sys.stdin)
    state = payload['state']
    state['refresh_runtime'] = False
    result = _invoke_persistent(
        Path(payload['case_dir']), payload['thread_id'], state,
        CodexCliBackend(Path(payload['schema_path']), payload['model']),
        state['next_agent'], payload['recursion_limit'], payload['allow_active_run'],
    )
    Path(payload['output']).write_text(json.dumps(result, ensure_ascii=False))


def load_continuation_context(case_dir):
    """Carry unfinished work into a detached adjustment before status is replaced."""
    import sqlite3
    from langgraph.checkpoint.sqlite import SqliteSaver
    from .agent_status import read_agent_status
    from .storage import read_events, case_paths
    previous = read_agent_status(case_dir)
    task_id = previous.get('task_id', '')
    if not task_id:
        return {}
    events = read_events(case_dir, task_id)
    context = {'inherited_events': events[-12:]}
    database = case_paths(case_dir)['database']
    if database.is_file():
        with sqlite3.connect(f'{database.as_uri()}?mode=ro', uri=True) as connection:
            saver = SqliteSaver(connection)
            run_id = previous.get('run_id', '')
            checkpoint = saver.get_tuple({'configurable': {'thread_id': f'{task_id}:run:{run_id}'}}) if run_id else None
            if checkpoint is None:
                checkpoint = saver.get_tuple({'configurable': {'thread_id': task_id}})
            if checkpoint:
                values = checkpoint.checkpoint['channel_values']
                for key in ('request', 'solver_artifact_id', 'candidate_artifact_id', 'suspended_tasks',
                            'reader_request', 'reader_return_to', 'reader_requester', 'reader_parsed_files',
                            'stage_contract', 'stage_progress'):
                    if key in values:
                        context[key] = values[key]
    if events:
        from .workflow import unfinished_completion
        latest = events[-1]
        if latest.get('from') in {'writer', 'coder', 'analyzer'} and unfinished_completion(latest) and not context.get('suspended_tasks'):
            context['suspended_tasks'] = [dict(agent=latest['from'], request=latest.get('next_request', ''),
                                             pending_actions=latest.get('pending_actions', []), summary=latest.get('summary', ''))]
    if not context.get('suspended_tasks') and events and events[-1].get('to') == 'maintenance':
        latest = events[-1]
        context['suspended_tasks'] = [dict(agent=latest['from'], request=latest.get('next_request', ''),
                                            pending_actions=latest.get('pending_actions', []),
                                            summary=latest.get('summary', ''))]
    return context


if __name__ == '__main__':
    main()
