"""Read-only checks for shared solver documentation, independent of CFD acceptance."""
from __future__ import annotations

import re
from pathlib import Path

from .solver_registry import ARTIFACT_ID, verify_artifact

SECTIONS = ("版本身份 基本假设 控制方程 闭合模型 新增方程 离散方程 求解顺序 数值保护 "
            "初始及边界条件 守恒关系 源码映射 来源依据 验证结果 未解决问题").split()
TRACE = "编号与性质 连续式和来源 离散项及时间层 文件与函数 字典键及实际值 证据与结论".split()
LINK = re.compile(r"\[[^]]+\]\(([^)]+)\)")
PENDING = re.compile(r"待验证|待补|待验|待核|待构建|未验证|不通过|未通过|失败|TODO|TBD", re.I)


def _document(root: Path, relative: str) -> str:
    path = root / relative
    if not path.is_file() or not path.resolve().is_relative_to(root):
        raise ValueError(f"文件缺失或越界 {relative}")
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.S)
    return re.sub(r"(?ms)^ *(~{3,}|\x60{3,})[^\n]*\n.*?(?:^ *\1 *$|\Z)", "", text)


def _cells(line: str) -> list[str]:
    return [s.strip().strip(chr(96)).strip() for s in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _empty(value: str) -> bool:
    return value.lower() in {"", "-", "—", "todo", "tbd", "待填", "待补充", "占位", "不适用"}


def _check_body(root: Path, body: str, record: dict, final: bool) -> list[str]:
    errors = []
    headings = list(re.finditer(r"(?m)^#{1,6}[ \t]+(.+)$", body))
    for section in SECTIONS:
        matches = [i for i, h in enumerate(headings) if section in h[1]]
        if not matches:
            errors.append(f"缺少章节 {section}")
            continue
        i = matches[0]
        end = headings[i+1].start() if i+1 < len(headings) else len(body)
        content = body[headings[i].end():end].strip()
        if _empty(content):
            errors.append(f"章节为空或未说明不适用原因 {section}")
        if section == "版本身份" and (record["artifact_id"] not in content
                                  or record["artifact_sha256"] not in content):
            errors.append("版本身份缺少制品 ID 或完整 SHA256")
    ids = set()
    in_table = False
    for number, line in enumerate(body.splitlines(), 1):
        if "|" not in line:
            in_table = False
            continue
        cells = _cells(line)
        if cells == TRACE:
            in_table = True
            continue
        if not in_table or all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
            continue
        if len(cells) != 6 or any(_empty(c) for c in cells):
            errors.append(f"第{number}行追溯表须填写六列")
            continue
        key = re.match(r"[A-Za-z0-9][A-Za-z0-9_.-]*", cells[0])
        if not key or key[0] in ids:
            errors.append(f"第{number}行追溯编号缺失或重复")
            continue
        code = key[0]
        ids.add(code)
        if not re.search("原生|修改|新增|诊断", cells[0]):
            errors.append(f"{code} 缺少性质")
        for idx, label in ((3, "源码"), (5, "证据")):
            if idx == 5 and not final and PENDING.search(cells[idx]):
                continue
            links = LINK.findall(cells[idx])
            if not links:
                errors.append(f"{code} 缺少{label}相对链接")
            for link in links:
                target = root / "docs/models" / link.split("#")[0]
                if (Path(link).is_absolute() or not target.is_file()
                        or not target.resolve().is_relative_to(root)
                        or not target.stat().st_size):
                    errors.append(f"{code} {label}文件缺失、空或越界 {link}")
        if final and PENDING.search(cells[5]):
            errors.append(f"{code} 证据待验")
    if not ids:
        errors.append("缺少有效的逐项方程追溯表")
    return errors


def dossier_errors(root: Path, artifact_id: str, *, final: bool = False) -> list[str]:
    """Check the selected record and transitive dependencies declared in its index."""
    root = root.resolve()
    errors = []
    try:
        if "models/README.md" not in LINK.findall(_document(root, "docs/README.md")):
            errors.append("docs/README.md 缺少 models/README.md 导航")
        index = _document(root, "docs/models/README.md")
    except (ValueError, OSError) as exc:
        return [str(exc)]
    rows = [_cells(line) for line in index.splitlines() if "|" in line]
    seen = set()
    pending = [artifact_id]
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        try:
            record = verify_artifact(root, key)
            relative = f"docs/models/{key}.md"
            if record["artifact_id"] != key or relative not in record["references"]:
                errors.append(f"{key} 登记身份或 references 缺少 {relative}")
            matches = [r for r in rows if len(r) >= 2 and r[1] == key]
            if len(matches) != 1 or len(matches[0]) != 6:
                errors.append(f"{key} 索引须有唯一六列记录")
            else:
                title, _, digest, deps, link, status = matches[0]
                if (_empty(title) or digest != record["artifact_sha256"]
                        or f"{key}.md" not in LINK.findall(link) or _empty(status)):
                    errors.append(f"{key} 索引用途、SHA256、链接或状态不符")
                if final and PENDING.search(status):
                    errors.append(f"{key} 索引状态待验")
                if deps not in {"无", "-", "—", "none"}:
                    for dep in re.split(r"[,，、\s]+", deps):
                        if not ARTIFACT_ID.fullmatch(dep) or dep == key:
                            errors.append(f"{key} 索引依赖无效 {dep}")
                        else:
                            pending.append(dep)
            body = _document(root, relative)
            errors.extend(f"{key} {e}" for e in _check_body(root, body, record, final))
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            errors.append(f"{key} 档案检查失败 {exc}")
    return errors
