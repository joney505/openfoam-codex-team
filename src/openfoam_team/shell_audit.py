"""Conservative shell audit view for quoted, non-executable heredoc data.

This is not an interpreter sandbox. Unknown interpreter code remains visible to
the existing command checks rather than being assumed to be harmless data.
"""
from __future__ import annotations

import ast
import re
import shlex


_RECORD_MODULES = {"pathlib", "datetime", "hashlib", "json", "os", "re", "math"}
_RECORD_CALLS = {
    "Path", "cwd", "findall", "is_absolute", "len", "stat", "read_bytes",
    "read_text", "write_text", "sha256", "hexdigest", "dumps", "loads",
    "now", "isoformat", "print", "str", "int", "float", "bool", "list",
    "dict", "tuple", "sorted", "enumerate", "range", "zip",
    "any", "all", "count", "items", "keys", "values", "get", "update",
    "glob", "rglob", "iterdir", "is_file", "is_symlink", "exists", "relative_to",
    "replace", "endswith", "startswith", "sub", "subn", "mkdir", "append",
}


def _hash_lambda(node: ast.Lambda) -> bool:
    """Recognize only a one-argument SHA-256 metadata helper, not arbitrary code."""
    args = node.args
    if (len(args.args) != 1 or args.posonlyargs or args.kwonlyargs
            or args.vararg or args.kwarg or args.defaults or args.kw_defaults):
        return False
    name = args.args[0].arg
    if name in _RECORD_MODULES | _RECORD_CALLS:
        return False
    expected = (
        f"hashlib.sha256(Path({name}).read_bytes()).hexdigest()",
        f"hashlib.sha256({name}.read_bytes()).hexdigest()",
    )
    return any(ast.dump(node.body) == ast.dump(ast.parse(expr, mode='eval').body)
               for expr in expected)


def _record_only_python(body: str) -> bool:
    """Only suppress the small metadata-writing subset used by coder reports.

    Process APIs, dynamic execution, unknown imports/calls and user functions
    deliberately fall back to the original audit text.
    """
    try:
        tree = ast.parse(body)
    except SyntaxError:
        return False
    lambda_bindings = {
        id(node.targets[0]): node.targets[0].id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Lambda) and _hash_lambda(node.value)
    }
    approved_lambdas = {
        id(node.value) for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and len(node.targets) == 1
        and id(node.targets[0]) in lambda_bindings
    }
    helpers = ({node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
               | set(lambda_bindings.values()))
    if helpers & (_RECORD_MODULES | _RECORD_CALLS):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name not in _RECORD_MODULES or alias.asname for alias in node.names):
                return False
        elif isinstance(node, ast.ImportFrom):
            if (node.module != "pathlib" or node.level
                    or any(alias.name != "Path" or alias.asname for alias in node.names)):
                return False
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            if node.id in _RECORD_MODULES | _RECORD_CALLS | helpers and id(node) not in lambda_bindings:
                return False
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            return False
        elif isinstance(node, ast.FunctionDef):
            if node.decorator_list or node.returns or any(arg.annotation for arg in node.args.args):
                return False
        elif isinstance(node, ast.Lambda):
            if id(node) not in approved_lambdas:
                return False
        elif isinstance(node, (ast.AsyncFunctionDef, ast.ClassDef)):
            return False
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return False
        elif isinstance(node, ast.Call):
            name = (node.func.id if isinstance(node.func, ast.Name)
                    else node.func.attr if isinstance(node.func, ast.Attribute) else "")
            if name not in _RECORD_CALLS | helpers:
                return False
    return True


def shell_audit_text(command: str) -> str:
    """Decode a shell wrapper and hide verified quoted heredoc data only.

    Unquoted heredocs can execute substitutions, and shell-interpreter stdin is
    executable even when quoted. Neither is suppressed. Preserve line breaks so
    commands following a data block still receive the usual command checks.
    """
    try:
        words = shlex.split(command)
    except ValueError:
        return command
    if (len(words) == 3 and words[0] in {"bash", "/bin/bash", "sh", "/bin/sh"}
            and words[1] in {"-c", "-lc"}):
        command = words[2]
    lines = command.splitlines(keepends=True)
    index = 0
    while index < len(lines):
        line = lines[index]
        # Restrict suppression to a single quoted delimiter, not a pipeline,
        # compound shell command, expansion or nested shell invocation.
        match = re.fullmatch(
            r"\s*(?P<program>python3?|cat)\s+[^\n]*?<<(?P<tabs>-?)\s*"
            r"(?P<quote>['\"])(?P<delimiter>[A-Za-z_][A-Za-z0-9_]*)"
            r"(?P=quote)\s*\n?", line,
        )
        if not match or any(token in line[:match.start("quote")]
                            for token in (";", "|", "&", "`", "$", "(", ")", "<<(")):
            index += 1
            continue
        end = index + 1
        while end < len(lines):
            candidate = lines[end].rstrip("\r\n")
            if match["tabs"]:
                candidate = candidate.lstrip("\t")
            if candidate == match["delimiter"]:
                break
            end += 1
        if end == len(lines):
            index += 1
            continue
        body = "".join(lines[index + 1:end])
        is_data = match["program"] == "cat" or _record_only_python(body)
        if is_data:
            for pos in range(index + 1, end):
                lines[pos] = "\n" if lines[pos].endswith("\n") else ""
        index = end + 1
    return _mask_literal_read_arguments(_mask_search_arguments("".join(lines)))


def _mask_literal_read_arguments(command: str) -> str:
    """A literal filename passed to cat/head/etc. is not an executable.

    Keep expansions and process substitutions visible and do not cross shell
    operators. Unknown interpreters remain subject to conservative auditing.
    """
    pattern = re.compile(
        r"(?P<head>(?:^|[;|&\n])\s*(?:/[^\s;|&()]+/)?"
        r"(?:cat|head|tail|nl|sha256sum|ls)\b)(?P<args>[^;|&\n()]*)", re.M
    )
    def mask(match):
        args = match['args']
        if '$' in args or '`' in args or '<<' in args:
            return match[0]
        try:
            shlex.split(args)
        except ValueError:
            return match[0]
        return match['head'] + ' ' * len(args)
    return pattern.sub(mask, command)


def _mask_search_arguments(command: str) -> str:
    """Hide literal quoted search data, preserving positions and real commands.

    Only rg/grep arguments qualify. Expanding double quotes and search preprocessors
    remain visible; nested interpreter programs are never treated as search data.
    """
    output = list(command)
    start = 0
    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\":
            index += 2
            continue
        if char in "'\"":
            end = index + 1
            while end < len(command):
                if command[end] == "\\" and char == '"':
                    end += 2
                    continue
                if command[end] == char:
                    break
                end += 1
            if end == len(command):
                return command
            prefix = command[start:index].strip()
            try:
                words = shlex.split(prefix)
            except ValueError:
                words = []
            if (words and words[0].rsplit('/', 1)[-1] in {"rg", "grep", "egrep", "fgrep"}
                    and not any(w.startswith("--pre") for w in words)
                    and (char == "'" or not any(c in command[index + 1:end] for c in "$`"))):
                for pos in range(index + 1, end):
                    if output[pos] != "\n":
                        output[pos] = " "
            index = end + 1
            continue
        if char in ";&|()\n":
            start = index + 1
        index += 1
    return "".join(output)
