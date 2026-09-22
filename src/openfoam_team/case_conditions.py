from __future__ import annotations

from pathlib import Path
from typing import Any, Dict


CASE_CONDITIONS_RELATIVE = "task/case_conditions.md"
CASE_CONDITIONS_MARKER = "<!-- openfoam-team-case-conditions:v1 -->"
CASE_CONDITIONS_HEADINGS = (
    "## 1. 文档状态",
    "## 2. 算例目标与适用范围",
    "## 3. OpenFOAM 环境与求解器",
    "## 4. 几何模型与坐标系",
    "## 5. 物性参数",
    "## 6. 控制方程",
    "## 7. 物理模型",
    "## 8. 初始条件",
    "## 9. 边界条件",
    "## 10. 网格与网格质量要求",
    "## 11. 时间推进与数值格式",
    "## 12. 求解控制与收敛标准",
    "## 13. 输出、采样与后处理",
    "## 14. 并行计算与续算策略",
    "## 15. 验证要求",
    "## 16. 文献依据与参数来源",
    "## 17. 假设、风险与待确认事项",
)


def case_conditions_template(case_name: str) -> str:
    return f"""{CASE_CONDITIONS_MARKER}
# OpenFOAM 算例工况说明

本文件是算例当前有效工况的人类可读快照。固定章节内只保留当前值；历次变更及原因写入
`task/history.md`。机器判断以结构化规格和实际 OpenFOAM 字典为准。

{CASE_CONDITIONS_HEADINGS[0]}

| 项目 | 当前值 |
|---|---|
| 算例名称 | `{case_name}` |
| 文档状态 | 待建立 |
| 最近核对任务 ID | 待确认 |
| 最近核对时间 | 待确认 |
| 核对角色 | writer |

{CASE_CONDITIONS_HEADINGS[1]}

- 计算目标：待确认
- 适用范围：待确认
- 排除范围：待确认

{CASE_CONDITIONS_HEADINGS[2]}

| 项目 | 当前值 | 来源状态 | 依据/位置 |
|---|---|---|---|
| 发行版与版本 | 待确认 | 待确认 | 待确认 |
| 求解器/主程序 | 待确认 | 待确认 | 待确认 |
| 自定义求解器或库 | 无或待确认 | 待确认 | 待确认 |

{CASE_CONDITIONS_HEADINGS[3]}

- 维度与坐标系：待确认
- 几何范围、单位与特征尺度：待确认
- 几何文件或生成方法：待确认
- 区域、patch 与物理含义：待确认

{CASE_CONDITIONS_HEADINGS[4]}

| 区域/相 | 物性 | 数值 | 单位 | 来源状态 | 依据/位置 |
|---|---|---:|---|---|---|
| 待确认 | 待确认 | 待确认 | 待确认 | 待确认 | 待确认 |

{CASE_CONDITIONS_HEADINGS[5]}

- 守恒方程：待确认
- 方程形式与主要假设：待确认
- 附加输运方程及源项：待确认

{CASE_CONDITIONS_HEADINGS[6]}

| 类别 | 当前模型/设置 | 适用条件 | 来源状态 | 依据/位置 |
|---|---|---|---|---|
| 流动/湍流 | 待确认 | 待确认 | 待确认 | 待确认 |
| 传热/组分/多相/颗粒 | 待确认 | 待确认 | 待确认 | 待确认 |

{CASE_CONDITIONS_HEADINGS[7]}

| 字段 | 区域 | 初值 | 单位 | 来源状态 | 依据/位置 |
|---|---|---|---|---|---|
| 待确认 | 待确认 | 待确认 | 待确认 | 待确认 | 待确认 |

{CASE_CONDITIONS_HEADINGS[8]}

| patch | 几何含义 | 字段 | OpenFOAM 类型 | 数值/表达式 | 单位 | 来源状态 | 依据/位置 |
|---|---|---|---|---|---|---|---|
| 待确认 | 待确认 | 待确认 | 待确认 | 待确认 | 待确认 | 待确认 | 待确认 |

{CASE_CONDITIONS_HEADINGS[9]}

- 网格工具与流程：待确认
- 目标尺寸、分层与局部加密：待确认
- 单元数量与质量门限：待确认
- 网格验证状态：待确认

{CASE_CONDITIONS_HEADINGS[10]}

| 项目 | 当前值 | 单位 | 来源状态 | 依据/位置 |
|---|---:|---|---|---|
| 起止时间 | 待确认 | 待确认 | 待确认 | 待确认 |
| 时间步/自适应策略 | 待确认 | 待确认 | 待确认 | 待确认 |
| 最大 Courant 数 | 待确认 | 1 | 待确认 | 待确认 |
| 离散格式摘要 | 待确认 | - | 待确认 | `system/fvSchemes` |

{CASE_CONDITIONS_HEADINGS[11]}

- 压力-速度耦合与线性求解器：待确认
- 残差、守恒和停止标准：待确认
- 松弛、外迭代和校正设置：待确认

{CASE_CONDITIONS_HEADINGS[12]}

- 写出控制与保留策略：待确认
- function objects：待确认
- 必需结果与后处理：待确认

{CASE_CONDITIONS_HEADINGS[13]}

- 并行核数与分解方法：待确认
- 全新计算/续算判据：待确认
- 重构策略：待确认

{CASE_CONDITIONS_HEADINGS[14]}

- 数值验证：待确认
- 网格和时间步独立性：待确认
- 实验、解析解或文献基准：待确认
- 验收标准：待确认

{CASE_CONDITIONS_HEADINGS[15]}

| 参数或决定 | 当前采用值/结论 | 来源状态 | 文献/文件 | 精确位置 | 适用性说明 |
|---|---|---|---|---|---|
| 待确认 | 待确认 | 待确认 | 待确认 | 待确认 | 待确认 |

来源状态只使用：`用户指定`、`文献确定`、`Agent 推导`、`默认设置`、`待确认`。

{CASE_CONDITIONS_HEADINGS[16]}

- 已接受假设：待确认
- 已知风险：待确认
- 尚待人类确认：待确认
"""


def ensure_case_conditions_document(case_dir: Path) -> Path:
    path = case_dir / CASE_CONDITIONS_RELATIVE
    if path.exists():
        return path
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(case_conditions_template(case_dir.name), encoding="utf-8")
    temporary.replace(path)
    return path


def validate_case_conditions_document(case_dir: Path) -> list[str]:
    path = case_dir / CASE_CONDITIONS_RELATIVE
    if not path.is_file() or path.is_symlink():
        return [f"缺少固定工况文档或文件类型不安全：{CASE_CONDITIONS_RELATIVE}"]
    text = path.read_text(encoding="utf-8", errors="replace")
    errors: list[str] = []
    if CASE_CONDITIONS_MARKER not in text:
        errors.append("工况文档缺少版本标记")
    positions = [text.find(heading) for heading in CASE_CONDITIONS_HEADINGS]
    missing = [
        heading for heading, position in zip(CASE_CONDITIONS_HEADINGS, positions)
        if position < 0
    ]
    if missing:
        errors.append("工况文档缺少固定章节：" + "、".join(missing))
    elif positions != sorted(positions):
        errors.append("工况文档固定章节顺序已改变")
    duplicates = [heading for heading in CASE_CONDITIONS_HEADINGS if text.count(heading) != 1]
    if duplicates:
        errors.append("工况文档固定章节必须各出现一次：" + "、".join(duplicates))
    return errors


def enforce_case_conditions_contract(
    case_dir: Path, result: Dict[str, Any]
) -> Dict[str, Any]:
    if result.get("status") != "ready_for_run":
        return result
    errors = validate_case_conditions_document(case_dir)
    changed = {
        str(item).strip().removeprefix("./")
        for item in result.get("files_changed", [])
        if str(item).strip()
    }
    condition_inputs_changed = any(
        item == "simulation_spec.json"
        or item.startswith(("0/", "0.orig/", "constant/", "system/"))
        for item in changed
    )
    if condition_inputs_changed and CASE_CONDITIONS_RELATIVE not in changed:
        errors.append(
            "本轮修改了工况相关文件，但 files_changed 未包含同步更新的 "
            f"{CASE_CONDITIONS_RELATIVE}"
        )
    path = case_dir / CASE_CONDITIONS_RELATIVE
    if path.is_file() and "| 文档状态 | 待建立 |" in path.read_text(encoding="utf-8"):
        errors.append("工况文档仍为初始化模板，必须填写实际工况及确认状态。")
    if not errors:
        return result
    blocked = {
        **result,
        "status": "blocked",
        "summary": "算例工况文档契约检查失败。",
        "details": errors,
        "next_request": (
            f"writer 必须按固定章节更新 {CASE_CONDITIONS_RELATIVE}，"
            "核对实际字典并保留参数来源后重新提交。"
        ),
        "run_command": "",
        "timeout_seconds": 0,
    }
    return blocked
