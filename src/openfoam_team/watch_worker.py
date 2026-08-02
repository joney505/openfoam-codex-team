from __future__ import annotations

import argparse
from pathlib import Path

from .watcher import monitor_run


def main() -> None:
    parser = argparse.ArgumentParser(prog="openfoam-team-watch-worker")
    parser.add_argument("--case", required=True, type=Path)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    monitor_run(args.case.expanduser().resolve(), args.run_id)


if __name__ == "__main__":
    main()
