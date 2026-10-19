from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from html import unescape
from pathlib import Path
from typing import Any, Iterable

from .storage import case_paths, load_config, now_iso, validate_reader_directories


PARSED_SUFFIXES = {".md", ".markdown", ".txt", ".html", ".htm"}


def _parsed_documents(case_dir: Path, directories: Iterable[str]) -> list[str]:
    files = set()
    for directory in validate_reader_directories(case_dir, directories):
        for path in (case_dir / directory).rglob("*"):
            if path.is_file() and path.suffix.lower() in PARSED_SUFFIXES and path.stat().st_size:
                files.add(path.relative_to(case_dir).as_posix())
    return sorted(files)


def document_status(case_dir: Path, directories: list[str] | None = None) -> dict[str, Any]:
    """Read configuration and input inventory; never recover or launch a job."""
    config = load_config(case_dir)
    task_id = ""
    if directories is None:
        jobs = []
        for path in case_paths(case_dir)["runtime"].glob("submission-*.json"):
            value = _load_json(path, {})
            if isinstance(value, dict) and value.get("task_id"):
                jobs.append(value)
        latest = max(jobs, key=lambda item: item.get("created_at", ""), default={})
        directories = latest.get("reader_directories", [])
        task_id = latest.get("task_id", "")
    directories = validate_reader_directories(case_dir, directories)
    parsed = _parsed_documents(case_dir, directories)
    direct = config["reader_document_mode"] == "preparsed"
    uses_mineru = bool(directories) and not direct and config["mineru_enabled"]
    return {
        "case_dir": str(case_dir.resolve()),
        "task_id": task_id,
        "reader_document_mode": config["reader_document_mode"],
        "description": ("直接读取已完整解析的文档目录，跳过 MinerU 和本地回退解析。" if direct
                        else "先调用 MinerU 预处理文档。" if config["mineru_enabled"]
                        else "使用本地回退解析器预处理文档。"),
        "uses_mineru": uses_mineru,
        "reader_directories": directories,
        "parsed_files": parsed,
        "note": "可读文本的存在不代表内容完整；preparsed 模式由用户确认目录已完整解析。",
    }

SUPPORTED_SUFFIXES = {
    ".pdf",
    ".doc",
    ".docx",
    ".ppt",
    ".pptx",
    ".xls",
    ".xlsx",
    ".png",
    ".jpg",
    ".jpeg",
    ".jp2",
    ".webp",
    ".gif",
    ".bmp",
    ".html",
    ".htm",
}
URL_RE = re.compile(r"https?://[^\s<>\"'，。；;）)]+", re.IGNORECASE)


def prepare_reader_materials(
    case_dir: Path,
    reader_directories: Iterable[str],
    request: str,
) -> dict[str, Any]:
    """Parse authorized document inputs before reader is invoked.

    The parser is deliberately orchestrator-owned so retries and fallback are
    deterministic rather than dependent on the model choosing to call MCP.
    """
    case_dir = case_dir.resolve()
    config = load_config(case_dir)
    if config["reader_document_mode"] == "preparsed":
        directories = list(reader_directories)
        parsed = _parsed_documents(case_dir, directories)
        for directory in directories:
            if not any(Path(directory) in Path(path).parents for path in parsed):
                raise ValueError(f"已解析目录没有非空 Markdown/TXT/HTML 文档：{directory}")
        return {
            "status": "preparsed",
            "sources": [],
            "parsed_files": parsed,
            "source_map": [],
            "details": ["直接读取用户指定的已解析目录；未调用 MinerU 或本地回退解析器。"],
        }
    output_root = case_dir / config["mineru_output_dir"]
    output_root.mkdir(parents=True, exist_ok=True)
    sources = _collect_sources(case_dir, reader_directories, request, config)
    if not sources:
        return {
            "status": "no_supported_sources",
            "sources": [],
            "parsed_files": [],
            "source_map": [],
            "details": [],
        }
    manifest_path = case_paths(case_dir)["mineru_manifest"]
    manifest = _load_json(manifest_path, {"sources": {}})
    results: list[dict[str, Any]] = []
    details: list[str] = []
    batch_size = int(config["mineru_max_batch_files"])
    for batch_start in range(0, len(sources), batch_size):
        batch = sources[batch_start : batch_start + batch_size]
        for source in batch:
            key = _source_key(case_dir, source)
            cached = manifest.get("sources", {}).get(key)
            if cached and _cached_outputs_exist(case_dir, source, cached):
                results.append(cached)
                continue
            result = _parse_one(case_dir, source, output_root, config)
            manifest.setdefault("sources", {})[key] = result
            results.append(result)
            details.extend(result.get("details", []))
    _atomic_json(manifest_path, manifest)
    parsed_files = [
        item["output_file"]
        for item in results
        if item.get("output_file")
    ]
    source_map = [
        {
            "source": item["source"],
            "parsed_file": item["output_file"],
            "parser": item.get("parser", ""),
            "status": item.get("status", ""),
        }
        for item in results
        if item.get("output_file")
    ]
    status = (
        "success"
        if all(item.get("status") == "success" for item in results)
        else "fallback"
    )
    if any(item.get("status") == "blocked" for item in results):
        status = "blocked" if not parsed_files else "fallback"
    return {
        "status": status,
        "sources": results,
        "parsed_files": parsed_files,
        "source_map": source_map,
        "details": details,
    }


def _collect_sources(
    case_dir: Path,
    directories: Iterable[str],
    request: str,
    config: dict[str, Any],
) -> list[str]:
    values: list[str] = []
    output_root = (case_dir / config["mineru_output_dir"]).resolve()
    for directory in directories:
        root = (case_dir / directory).resolve()
        if not root.is_dir() or output_root == root or output_root in root.parents:
            continue
        for path in sorted(root.rglob("*")):
            if (
                path.is_file()
                and not path.is_symlink()
                and path.suffix.lower() in SUPPORTED_SUFFIXES
                and _inside_case(path, case_dir)
                and output_root not in path.parents
                and path.stat().st_size <= int(config["mineru_max_file_mb"]) * 1024 * 1024
            ):
                values.append(str(path.relative_to(case_dir)))
    if config.get("mineru_allow_url"):
        values.extend(URL_RE.findall(request))
    return list(dict.fromkeys(values))


def _parse_one(
    case_dir: Path,
    source: str,
    output_root: Path,
    config: dict[str, Any],
) -> dict[str, Any]:
    source_hash = _source_hash(case_dir, source)
    output_dir = output_root / source_hash
    output_dir.mkdir(parents=True, exist_ok=True)
    log_path = case_paths(case_dir)["workflow_log"] / f"mineru-{source_hash}.log"
    attempts = 0
    if config.get("mineru_enabled"):
        for attempts in range(1, int(config["mineru_retry_max_attempts"]) + 1):
            try:
                response = _call_mineru(
                    config["mineru_mcp_url"],
                    _source_argument(case_dir, source),
                    output_dir,
                )
                output_file = _materialize_response(output_dir, source, response)
                return {
                    "source": source,
                    "source_sha256": source_hash,
                    "parser": "mineru",
                    "status": "success",
                    "attempts": attempts,
                    "output_file": str(output_file.relative_to(case_dir)),
                    "details": [f"MinerU 已解析 {source}，输出：{output_file.relative_to(case_dir)}。"],
                }
            except Exception as exc:
                _append_log(log_path, source, attempts, str(exc))
                if attempts >= int(config["mineru_retry_max_attempts"]):
                    break
                delay = min(
                    int(config["mineru_retry_max_delay"]),
                    int(config["mineru_retry_initial_delay"]) * (2 ** (attempts - 1)),
                )
                if delay > int(config["mineru_retry_max_total_seconds"]):
                    break
                _append_log(log_path, source, attempts, f"retry_wait_seconds={delay}")
                time.sleep(delay)
    if config.get("mineru_fallback_enabled"):
        fallback = _fallback_parse(case_dir, source, output_dir)
        if fallback:
            return {
                "source": source,
                "source_sha256": source_hash,
                "parser": "fallback",
                "status": "fallback",
                "attempts": attempts,
                "output_file": str(fallback.relative_to(case_dir)),
                "details": [
                    f"MinerU 不可用，{source} 已回退到本地解析器；详见 {log_path.relative_to(case_dir)}。"
                ],
            }
    return {
        "source": source,
        "source_sha256": source_hash,
        "parser": "mineru",
        "status": "blocked",
        "attempts": attempts,
        "output_file": "",
        "details": [f"{source} 无法解析；详见 {log_path.relative_to(case_dir)}。"],
    }


def _call_mineru(url: str, source: str, output_dir: Path) -> Any:
    session_id = ""
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "openfoam-codex-team", "version": "0.5.0"},
        },
    }
    response, session_id = _mcp_post(url, initialize, session_id)
    if isinstance(response, dict) and response.get("error"):
        raise RuntimeError(str(response["error"]))
    notification = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
    _mcp_post(url, notification, session_id, allow_empty=True)
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "parse_documents",
            "arguments": {
                "file_sources": [source],
                "output_dir": str(output_dir),
            },
        },
    }
    response, _ = _mcp_post(url, call, session_id)
    if isinstance(response, dict) and response.get("error"):
        raise RuntimeError(str(response["error"]))
    return response


def _mcp_post(
    url: str,
    payload: dict[str, Any],
    session_id: str,
    allow_empty: bool = False,
) -> tuple[Any, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=60) as response:
        new_session = response.headers.get("Mcp-Session-Id", session_id)
        body = response.read(20 * 1024 * 1024).decode("utf-8", errors="replace")
    if not body and allow_empty:
        return {}, new_session
    return _decode_mcp_body(body), new_session


def _decode_mcp_body(body: str) -> Any:
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        events = [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
        if not events:
            raise ValueError("MinerU returned an unrecognized MCP response")
        return json.loads(events[-1])


def _materialize_response(output_dir: Path, source: str, response: Any) -> Path:
    _validate_response(response)
    candidates = _find_output_files(output_dir)
    if candidates:
        return candidates[0]
    content = response.get("result", response) if isinstance(response, dict) else response
    text = _extract_text(content)
    if not text:
        raise ValueError("MinerU response did not contain saved output or text")
    target = output_dir / (Path(source).stem or "url")
    target = target.with_suffix(".md")
    target.write_text(text.strip() + "\n", encoding="utf-8")
    return target


def _validate_response(response: Any) -> None:
    """Reject MCP/tool error envelopes before accepting any extracted text."""
    errors: list[str] = []

    def visit(value: Any, path: str = "response") -> None:
        if isinstance(value, dict):
            if value.get("isError") is True:
                errors.append(f"{path}: isError=true")
            status = value.get("status")
            if isinstance(status, str) and status.lower() in {
                "error", "failed", "failure", "timeout", "timed_out",
            }:
                errors.append(f"{path}.status={status}")
            for key, child in value.items():
                visit(child, f"{path}.{key}")
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f"{path}[{index}]")
        elif isinstance(value, str):
            candidate = value.strip()
            if candidate.startswith("{") or candidate.startswith("["):
                try:
                    visit(json.loads(candidate), f"{path}.json")
                except json.JSONDecodeError:
                    pass

    visit(response)
    if errors:
        raise RuntimeError("MinerU returned an error response: " + "; ".join(errors[:5]))


def _extract_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(part for item in value for part in [_extract_text(item)] if part)
    if isinstance(value, dict):
        for key in ("text", "markdown", "message", "content"):
            if key in value:
                text = _extract_text(value[key])
                if text:
                    return text
    return ""


def _fallback_parse(case_dir: Path, source: str, output_dir: Path) -> Path | None:
    if re.match(r"https?://", source, re.IGNORECASE):
        return None
    path = case_dir / source
    suffix = path.suffix.lower()
    target = output_dir / f"{path.stem}.fallback.md"
    if suffix == ".pdf" and shutil.which("pdftotext"):
        completed = subprocess.run(
            ["pdftotext", "-layout", str(path), "-"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            target.write_text(completed.stdout, encoding="utf-8")
            return target
    if suffix in {".docx", ".pptx", ".xlsx"}:
        text = _zip_text(path)
        if text:
            target.write_text(text, encoding="utf-8")
            return target
    if suffix in {".html", ".htm"}:
        text = re.sub(r"<[^>]+>", " ", path.read_text(encoding="utf-8", errors="replace"))
        text = unescape(re.sub(r"\s+", " ", text)).strip()
        if text:
            target.write_text(text, encoding="utf-8")
            return target
    return None


def _zip_text(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as archive:
            parts = []
            for name in archive.namelist():
                if name.endswith(".xml") and any(token in name for token in ("document", "slide", "sheet")):
                    raw = archive.read(name).decode("utf-8", errors="ignore")
                    parts.append(unescape(re.sub(r"<[^>]+>", " ", raw)))
            return re.sub(r"\s+", " ", "\n".join(parts)).strip()
    except (OSError, zipfile.BadZipFile):
        return ""


def _source_argument(case_dir: Path, source: str) -> str:
    return source if re.match(r"https?://", source, re.IGNORECASE) else str((case_dir / source).resolve())


def _source_key(case_dir: Path, source: str) -> str:
    return source if re.match(r"https?://", source, re.IGNORECASE) else str((case_dir / source).resolve())


def _source_hash(case_dir: Path, source: str) -> str:
    if re.match(r"https?://", source, re.IGNORECASE):
        value = source.encode()
    else:
        value = (case_dir / source).read_bytes()
    return hashlib.sha256(value).hexdigest()[:20]


def _cached_outputs_exist(
    case_dir: Path, source: str, value: dict[str, Any]
) -> bool:
    output = value.get("output_file")
    if value.get("status") not in {"success", "fallback"}:
        return False
    if value.get("source_sha256") != _source_hash(case_dir, source):
        return False
    if value.get("parser") not in {"mineru", "fallback"}:
        return False
    path = case_dir / output if isinstance(output, str) else Path()
    return bool(
        output
        and path.is_file()
        and path.suffix.lower() == ".md"
        and path.stat().st_size > 0
    )


def _find_output_files(output_dir: Path) -> list[Path]:
    markdown = [
        path for path in output_dir.rglob("*.md")
        if path.is_file() and path.stat().st_size > 0
    ]
    return sorted(
        markdown,
        key=lambda path: (path.name.lower() != "full.md", path.as_posix()),
    )


def _inside_case(path: Path, case_dir: Path) -> bool:
    try:
        path.relative_to(case_dir.resolve())
        return True
    except ValueError:
        return False


def _load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else default
    except (OSError, json.JSONDecodeError):
        return default


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _append_log(path: Path, source: str, attempt: int, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"[{now_iso()}] source={source} attempt={attempt} {message}\n")
