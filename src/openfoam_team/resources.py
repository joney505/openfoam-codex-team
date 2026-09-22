"""Resolve bundled resources in wheels and canonical sources in editable installs."""

from importlib.resources import files
from pathlib import Path


def resource_path(relative: str) -> Path:
    bundled = Path(str(files("openfoam_team").joinpath("data", relative)))
    if bundled.is_file():
        return bundled
    source = Path(__file__).resolve().parents[2] / relative
    if source.is_file():
        return source
    raise FileNotFoundError(f"Missing packaged resource: {relative}")


def schema_path(name: str) -> Path:
    return resource_path(f"schemas/{name}.schema.json")
