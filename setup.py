"""Compatibility entry point for pip/setuptools without PEP 660 support."""

from setuptools import find_packages, setup


setup(
    name="openfoam-codex-team",
    version="0.4.0",
    description="LangGraph 1.x orchestration for three role-scoped Codex CLI agents",
    python_requires=">=3.10,<3.14",
    package_dir={"": "src"},
    packages=find_packages(where="src"),
    install_requires=[
        "langgraph>=1.0,<2",
        "langgraph-checkpoint-sqlite>=2.0,<4",
        "typing-extensions>=4.8",
    ],
    entry_points={
        "console_scripts": ["openfoam-team=openfoam_team.cli:main"],
    },
)
