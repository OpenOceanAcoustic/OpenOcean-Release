"""Portable source inputs for a confirmed remote build."""

from hashlib import sha256
from pathlib import Path
import os
from zipfile import ZipFile, ZIP_DEFLATED


DIRECTORIES = {"apps", "bindings", "cmake", "docs", "examples", "include", "kernels",
               "modules", "openocean_release", "python", "scripts", "src", "third-party",
               "toolbox", "tools", "matlab", "mex", "experiments"}
ROOT_FILES = {"VERSION", "CMakeLists.txt", "asset.json", "build.sh", "build-tui.sh", "main.py",
              "pyproject.toml", "setup.py", "setup.cfg", "MANIFEST.in", "README.md",
              "LICENSE", "LICENSE.txt", "LICENSE.md", "THIRD_PARTY_NOTICES.md"}
IGNORED = {".git", ".deps", "__pycache__", "node_modules", ".venv", "venv"}
OUTPUT_TYPES = {".png", ".pdf", ".jpg", ".jpeg", ".webp", ".oof", ".obj", ".pyd", ".so", ".dll",
                ".tar", ".gz", ".whl", ".zip", ".mltbx", ".pyc", ".exe", ".ptx"}


def source_files(root):
    files = [root / name for name in ROOT_FILES if (root / name).is_file() and not (root / name).is_symlink()]
    for directory in sorted(DIRECTORIES):
        parent = root / directory
        if not parent.is_dir() or parent.is_symlink():
            continue
        for current, folders, names in os.walk(parent):
            folders[:] = [name for name in folders if name not in IGNORED
                          and not name.startswith(("build-", "build_")) and not (Path(current) / name).is_symlink()]
            for name in names:
                path = Path(current) / name
                if (not path.is_symlink() and not name.startswith(".") and name != "config.local.json"
                        and path.suffix.lower() not in OUTPUT_TYPES):
                    files.append(path)
    return sorted(files, key=lambda path: path.relative_to(root).as_posix())


def source_stamp(root):
    digest = sha256()
    for path in source_files(root):
        identity = sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                identity.update(block)
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0" + identity.digest())
    return digest.hexdigest()


def write_snapshot(source, archive):
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as compressed:
        for path in source_files(source):
            compressed.write(path, path.relative_to(source).as_posix())


# Also usable when the server lacks Release. The destination is an explicitly
# confirmed, fresh directory and is only published after complete extraction.
EXTRACT_SNAPSHOT = r"""
import os, shutil, sys, tempfile, zipfile
from pathlib import Path, PurePosixPath
target = Path(sys.argv[1])
if not target.is_absolute() or target.exists() or target.is_symlink():
    sys.exit("Snapshot destination must be an unused absolute path: " + str(target))
target.parent.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix=".openocean-upload-", dir=target.parent) as temporary:
    stage = Path(temporary)
    archive = stage / "sources.zip"
    with archive.open("wb") as stream:
        shutil.copyfileobj(sys.stdin.buffer, stream)
    content = stage / "tree"
    content.mkdir()
    with zipfile.ZipFile(archive) as compressed:
        seen = set()
        for item in compressed.infolist():
            path = PurePosixPath(item.filename)
            if (path.is_absolute() or not path.parts or ".." in path.parts
                    or "\\" in item.filename or item.is_dir() or path in seen
                    or (item.external_attr >> 16) & 0o170000 == 0o120000):
                sys.exit("Invalid source snapshot member: " + item.filename)
            seen.add(path)
            file = content.joinpath(*path.parts)
            file.parent.mkdir(parents=True, exist_ok=True)
            with compressed.open(item) as source, file.open("xb") as destination:
                shutil.copyfileobj(source, destination)
    if not (content / sys.argv[2]).is_file():
        sys.exit("Missing snapshot entry point: " + sys.argv[2])
    target.mkdir(exist_ok=False)
    try:
        os.rename(content, target)
    except OSError:
        target.rmdir()
        raise
"""
