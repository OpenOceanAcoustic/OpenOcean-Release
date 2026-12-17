"""Reproducible OpenOcean Field release orchestration."""

from importlib.metadata import version
from pathlib import Path
import sys


def _product_info() -> tuple[str, str]:
    # The desktop build embeds both values in a PyInstaller runtime hook.
    if hasattr(sys, "_openocean_release_build"):
        return sys._openocean_release_build
    root = Path(__file__).resolve().parents[1]
    if (root / "main.py").is_file() and (root / "VERSION").is_file():
        return (root / "VERSION").read_text(encoding="ascii").strip(), "Python source"
    return version("openocean-release"), "Python package"


__version__, _origin = _product_info()
VERSION_TEXT = f"OpenOcean Release {__version__} ({_origin})"
