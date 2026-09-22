"""Compatibility entry point for pip/setuptools without PEP 660 support."""

from setuptools import find_packages, setup
from setuptools.command.build_py import build_py
from pathlib import Path


class BuildWithResources(build_py):
    def run(self):
        super().run()
        root = Path(__file__).resolve().parent
        for source in [*sorted((root / "schemas").glob("*.json")), root / "submit_task.sh"]:
            target = Path(self.build_lib) / "openfoam_team" / "data" / source.relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            self.copy_file(str(source), str(target))


setup(
    name="openfoam-codex-team",
    version="0.4.0",
    description="LangGraph 1.x orchestration for five role-scoped Codex CLI agents",
    python_requires=">=3.10,<3.14",
    package_dir={"": "src"},
    packages=find_packages(where="src"),
    cmdclass={"build_py": BuildWithResources},
    install_requires=[
        "langgraph>=1.0,<2",
        "langgraph-checkpoint-sqlite>=2.0,<4",
        "typing-extensions>=4.8",
    ],
    entry_points={
        "console_scripts": ["openfoam-team=openfoam_team.cli:main"],
    },
)
