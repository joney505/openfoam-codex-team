from __future__ import annotations

import shlex
import sys
from hashlib import sha256
from pathlib import Path
from typing import Dict

from .storage import case_paths, load_config


def make_service_files(case_dir: Path) -> Dict[str, Path]:
    config = load_config(case_dir)
    paths = case_paths(case_dir)
    case_id = sha256(str(case_dir.resolve()).encode("utf-8")).hexdigest()[:10]
    unit_prefix = f"openfoam-team-recover-{case_id}"
    service = paths["task"] / f"{unit_prefix}.service"
    timer = paths["task"] / f"{unit_prefix}.timer"
    python = shlex.quote(sys.executable)
    case = shlex.quote(str(case_dir.resolve()))
    recover = f"{python} -m openfoam_team.cli recover --case {case}"
    bashrc = config.get("openfoam_bashrc", "")
    if not bashrc or not Path(bashrc).is_file():
        raise ValueError(
            "make-service requires a valid openfoam_bashrc; rerun init with "
            "--openfoam-bashrc /absolute/path/etc/bashrc"
        )
    recover = f"source {shlex.quote(bashrc)} && exec {recover}"
    executable = f"/bin/bash -lc {shlex.quote(recover)}"
    service.write_text(
        "\n".join(
            [
                "[Unit]",
                "Description=Recover OpenFOAM Codex watchers for this case",
                "After=network-online.target",
                "Wants=network-online.target",
                "",
                "[Service]",
                "Type=oneshot",
                f"WorkingDirectory={case_dir.resolve()}",
                f"ExecStart={executable}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    timer.write_text(
        "\n".join(
            [
                "[Unit]",
                "Description=Periodically recover OpenFOAM Codex watchers",
                "",
                "[Timer]",
                "OnBootSec=30s",
                "OnUnitActiveSec=60s",
                "Persistent=true",
                f"Unit={service.name}",
                "",
                "[Install]",
                "WantedBy=timers.target",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return {"service": service, "timer": timer}
