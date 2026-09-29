"""OpenFOAM Codex multi-agent workflow."""

# Keep the runtime version aligned with pyproject.toml and setup.py.  The
# existing CLI can point at a source checkout while an older distribution
# metadata directory remains installed, so importing package metadata here
# would report the stale version.
__version__ = "0.4.0"
