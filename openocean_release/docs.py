"""Assemble offline documentation locally through the Toolbox generator."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parent.parent
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".svg", ".svgz", ".webp", ".gif", ".bmp",
                  ".tif", ".tiff", ".ico", ".avif", ".heic", ".heif", ".eps", ".pdf",
                  ".jfif", ".jxl", ".psd")
ZIP_SUFFIXES = (".zip", ".whl", ".mltbx")
TAR_SUFFIXES = (".tar.gz", ".tgz")


def require_doxygen(executable=None):
    selected = executable or shutil.which("doxygen")
    if not selected:
        raise ValueError("生成完整文档需要 Doxygen。请选择 doxygen.exe 或将它加入 PATH。")
    path = Path(selected).resolve()
    if not path.is_file() or path.name.lower() not in {"doxygen", "doxygen.exe"}:
        raise ValueError(f"找不到可用的 Doxygen：{path}")
    return path


def documentation_command(workspace, figures, output, stage, python):
    """Resolve the shared invocation used by the CLI and desktop."""
    toolbox = workspace.resolve() / "OpenOcean-Field-Toolbox"
    generator = toolbox / "tools/generate_toolbox_docs.py"
    if not generator.is_file():
        raise ValueError(f"Toolbox documentation generator not found: {generator}")
    if figures is not None and not (figures / "manifest.json").is_file():
        raise ValueError(f"Choose the MATLAB figures directory containing manifest.json: {figures}")
    if not Path(python).is_file():
        raise ValueError(f"Python interpreter not found: {python}")
    command = [str(python), "-B", "-X", "utf8", str(generator), "--api-site",
               "--repositories", str(toolbox.parent), "--output", str(stage.resolve()),
               "--dist", str(output.resolve())]
    if figures is not None:
        command.extend(("--figures-dir", str(figures.resolve())))
    return command, toolbox


def check_public_asset(path):
    """Check the sealed package, including nested wheels and MATLAB add-ons."""
    def check(name, stream, label):
        kind = name.lower()
        if kind.endswith(IMAGE_SUFFIXES):
            raise RuntimeError(f"Public package contains an image or PDF: {label}")
        if kind.endswith(ZIP_SUFFIXES):
            with ZipFile(stream) as archive:
                for entry in archive.infolist():
                    if not entry.is_dir():
                        member(entry.filename, lambda: archive.open(entry), label)
        elif kind.endswith(TAR_SUFFIXES):
            with tarfile.open(fileobj=stream, mode="r|*") as archive:
                for entry in archive:
                    if entry.isfile():
                        member(entry.name, lambda: archive.extractfile(entry), label)

    def member(name, open_file, label):
        label += "/" + name
        kind = name.lower()
        if kind.endswith(IMAGE_SUFFIXES):
            raise RuntimeError(f"Public package contains an image or PDF: {label}")
        if kind.endswith(ZIP_SUFFIXES + TAR_SUFFIXES):
            with open_file() as source, tempfile.SpooledTemporaryFile(max_size=8 * 1024**2) as staged:
                shutil.copyfileobj(source, staged)
                staged.seek(0)
                check(name, staged, label)

    with path.open("rb") as stream:
        check(path.name, stream, path.name)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="main.py docs", description=__doc__)
    parser.add_argument("--workspace", type=Path, default=ROOT.parent, help="Parent directory of the seven source repositories.")
    parser.add_argument("--figures-dir", type=Path, help="MATLAB figure bundle directory. Omit for text-only output.")
    parser.add_argument("--output", type=Path, default=ROOT / "dist", help="Local distribution root.")
    parser.add_argument("--python", type=Path, help="Python interpreter for the Toolbox generator.")
    parser.add_argument("--doxygen", type=Path, help="Doxygen executable for C/C++ documentation.")
    parser.add_argument("--gui", action="store_true", help="Select directories with the optional PySide6 interface.")
    args = parser.parse_args(argv)
    if args.gui:
        try:
            from .desktop import show
        except ModuleNotFoundError as error:
            if error.name == "PySide6":
                parser.error("The directory picker requires PySide6 (pip install '.[gui]').")
            raise
        return show(args.workspace, args.figures_dir, args.output, args.python, args.doxygen)

    python = args.python or Path(sys.executable)
    doxygen = require_doxygen(args.doxygen)
    environment = dict(os.environ, PATH=str(doxygen.parent) + os.pathsep + os.environ.get("PATH", ""))
    if getattr(sys, "frozen", False) and not args.python:
        parser.error("The portable app requires --python when running the docs CLI.")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".docs-", dir=output) as stage:
        command, cwd = documentation_command(args.workspace, args.figures_dir, output, Path(stage) / "site", python)
        return subprocess.run(command, cwd=cwd, env=environment, check=False).returncode
