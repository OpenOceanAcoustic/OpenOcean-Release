"""Discover existing Field sources and prepare missing checkouts for the desktop."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .local_build import PRODUCTS, external_options, probe, unique_paths


@dataclass(frozen=True)
class LocalSource:
    role: str
    path: Path | None
    url: str
    ref: str
    status: str


def find_sources(workspace, overrides, refs):
    sources = {}
    for role, name in PRODUCTS.items():
        override = overrides.get(role)
        path = override or (workspace / name if workspace else None)
        if path and all((path / name).is_file() for name in ("build.sh", "cmake/query.cmake")):
            status = "ready"
        elif override or path and (path.exists() or path.is_symlink()):
            status = "conflict"
        else:
            status = "missing"
        sources[role] = LocalSource(role, path, f"https://github.com/OpenOceanAcoustic/{name}.git",
                                    refs.get(role, "").strip(), status)
    return sources


def git_candidates():
    roots = [os.environ.get(key) for key in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)")]
    return [path for path in unique_paths([shutil.which("git"),
            *(Path(root) / "Git/cmd/git.exe" for root in roots if root)]) if path.is_file()]


def remote_branches(git, url):
    output = probe([str(git), "ls-remote", "--symref", "--", url, "HEAD", "refs/heads/*"],
                   env={"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"}, timeout=15)
    prefix = "refs/heads/"
    default = ""
    branches = set()
    for line in output.splitlines():
        value, _, ref = line.partition("\t")
        if ref == "HEAD" and value.startswith("ref: " + prefix):
            default = value.removeprefix("ref: " + prefix)
        elif ref.startswith(prefix):
            branches.add(ref.removeprefix(prefix))
    return default, sorted(branches, key=lambda name: (name != default, name.casefold(), name))


def source_tasks(sources, roles, git, run, *, package_only=False):
    needed = []
    for role in dict.fromkeys(roles):
        source = sources[role]
        if source.status == "ready":
            continue
        if source.status == "conflict":
            raise ValueError(f"{PRODUCTS[role]} 的源码路径不完整或已被占用：{source.path}。请选择有效目录。")
        if package_only:
            raise ValueError(f"仅打包需要现有 {PRODUCTS[role]} 源码中的 build.sh：{source.path or '未选择工作区'}")
        if source.path is None:
            raise ValueError("请选择源码工作区。")
        if source.ref and (source.ref.startswith("-") or any(char.isspace() for char in source.ref)
                           or ":" in source.ref):
            raise ValueError(f"{PRODUCTS[role]} 的版本无效：{source.ref}")
        needed.append(source)
    if needed and (not git or not git.is_file()):
        raise ValueError("克隆源码需要本机 Git，请在「本机源码与分支」选择 git.exe。")
    return [
        dict(name=f"clone-{source.role}", kind="clone", cwd=str(source.path.parent),
             output=str(run / f"clone-{source.role}"), git=str(git), role=source.role, url=source.url,
             destination=str(source.path), ref=source.ref)
        for source in needed
    ]


def checkout(task, log):
    destination = Path(task["destination"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"克隆目标已存在：{destination}")
    git, ref, url = task["git"], task["ref"], task["url"]

    def run(*args):
        subprocess.run([git, *args], cwd=destination.parent, check=True, stdin=subprocess.DEVNULL,
                       stdout=log, stderr=subprocess.STDOUT, **external_options())

    with tempfile.TemporaryDirectory(prefix=".openocean-clone-", dir=destination.parent) as temporary:
        stage = Path(temporary) / destination.name
        if ref.startswith(("refs/heads/", "refs/tags/")) or re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", ref):
            run("init", str(stage))
            run("-C", str(stage), "remote", "add", "origin", url)
            run("-C", str(stage), "fetch", "--depth=1", "origin", ref)
            run("-C", str(stage), "checkout", "--detach", "FETCH_HEAD")
        else:
            branch = ["--branch", ref] if ref else []
            run("clone", "--depth=1", "--single-branch", *branch, "--", url, str(stage))
        if not all((stage / name).is_file() for name in ("build.sh", "cmake/query.cmake")):
            raise ValueError(f"该版本缺少 build.sh 或 cmake/query.cmake：{task['role']}")
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"克隆期间目标已出现，保留现有目录：{destination}")
        stage.rename(destination)


def source_identity(path, git):
    identity = {"path": str(path), "commit": None, "dirty": None}
    if not git or not git.is_file():
        return identity
    command = [str(git), "--no-optional-locks", "-C", str(path)]
    try:
        if Path(probe([*command, "rev-parse", "--show-toplevel"]).strip()).resolve() == path.resolve():
            identity["commit"] = probe([*command, "rev-parse", "HEAD"]).strip()
            identity["dirty"] = bool(probe([*command, "status", "--porcelain=1", "--untracked-files=normal"]).strip())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        identity["git_diagnostic"] = str(error)
    return identity
