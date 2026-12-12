"""A launch handshake: EOF before START must never execute a calculation."""

from __future__ import annotations

import os
import sys
import subprocess
from pathlib import Path

from .run_store import RunStore


def main() -> None:
    if sys.stdin.buffer.readline() != b"START\n":
        raise SystemExit(125)
    argv = sys.argv[1:]
    if len(argv) != 2 or argv[0] != "/bin/bash":
        raise SystemExit(126)
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    store = RunStore(Path.cwd())
    code = subprocess.call(argv)
    store.record_exit(os.environ["OPENFOAM_TEAM_RUN_ID"], code)
    raise SystemExit(code if code >= 0 else 128 - code)


if __name__ == "__main__":
    main()
