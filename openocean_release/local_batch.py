"""Combine independently planned targets into one desktop distribution."""

import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from .docs import ROOT
from .local_build import (PRODUCTS, listed_artifacts, read_json, release_doc_sources, release_docs_task, save_json)
from .local_snapshot import source_stamp
from .local_sources import git_candidates
from .local_ssh import LinuxTarget, package_entry, safe_member
from .local_targets import requests_for_target
from .local_windows import fs_path


def python_plans(document):
    from .local_python import PYPI_INDEX, python_selected, target_plan

    plans = {}
    for key, target in document.get("targets", {}).items():
        build = target["build"]
        if not build.get("package_only") and python_selected(build):
            connection = target.get("connection")
            plan = (LinuxTarget(connection).call("python-plan", document=build, timeout=180)
                    if connection else target_plan(build))
            if connection and plan["status"] == "install" and plan.get("pip_index") != PYPI_INDEX:
                raise ValueError("SSH 主机的 Release 使用旧版 Python 安装流程，请上传配套的 Release 后重试。")
            plans[key] = plan
    return plans


def apply_python_plans(document, plans, *, install=False, activity=None):
    from .local_python import install_environment

    targets = document.get("targets", {}).copy()
    for key, plan in plans.items():
        if plan["status"] == "unused":
            continue
        target = targets[key]
        build, connection = target["build"], target.get("connection")
        if plan["status"] == "ready":
            python = plan["python"]
        else:
            if not install:
                raise ValueError(f"{key} 需要确认 Python 环境安装。")
            if activity:
                activity("Python 环境", f"{key} · 准备 {plan['destination']}")
            details = {"build": build, "plan": plan}
            result = (LinuxTarget(connection).call("python-install", document=details, timeout=3600)
                      if connection else install_environment(build, plan))
            python = result["python"]
            if activity:
                activity("Python 安装日志", result["log"])
        if activity:
            activity("Python 环境", f"{key} · {python}")
        targets[key] = {**target, "build": {**build, "paths": {**build.get("paths", {}), "python": python}}}
    return {**document, "targets": targets}


def upload_sources(connection, document, local_sources, roles, *, upload_release=False):
    if document.get("package_only"):
        raise ValueError("仅打包使用服务器现有源码与登记产物。")
    target = LinuxTarget(connection)
    work = PurePosixPath(document["work"])
    if not work.is_absolute():
        raise ValueError("服务器工作目录需要绝对路径。")
    stage = work / "snapshots" / uuid4().hex
    if upload_release:
        release_root = Path(sys.executable).resolve().parent / "server-source" if getattr(sys, "frozen", False) else ROOT
        if not (release_root / "openocean_release/local_ssh.py").is_file():
            raise ValueError("请选择带远端入口的 Release 源码目录，或先在服务器准备 Release。")
        destination = stage / "OpenOcean-Release"
        target.upload(release_root, str(destination), "main.py")
        connection = {**connection, "release": str(destination)}
        target = LinuxTarget(connection)
    overrides = document.get("sources", {}).copy()
    for role in roles:
        source = Path(local_sources[role])
        destination = stage / PRODUCTS[role]
        target.upload(source, str(destination), "build.sh")
        overrides[role] = str(destination)
    return connection, {**document, "sources": overrides}


def prepare_batch(document):
    from .local_cli import new_run
    from .local_runner import write_plan

    version = document.get("release_version", "")
    if not isinstance(version, str):
        raise ValueError("分发版本号必须是字符串。")
    version = version.strip()
    if version and not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,3}", version):
        raise ValueError("分发版本号请填写三段或四段数字，例如 3.1.0 或 2026.11.28.1。")
    version_directory = f"v{version}" if version else ""
    run = new_run(Path(document["output"]).expanduser().resolve() / version_directory)
    profile = document.get("targets", {})
    tasks = []
    for target in ("ucrt64", "msvc", "linux"):
        if target not in profile:
            continue
        selected = profile[target]
        selection = selected["build"]
        name = f"target-{target}"
        if target == "linux" and selected.get("connection"):
            connection = selected["connection"]
            server = LinuxTarget(connection)
            remote_root = PurePosixPath(selection["work"])
            if not remote_root.is_absolute():
                raise ValueError("服务器工作目录需要绝对路径。")
            remote = server.call("prepare", str(remote_root / "runs" / version_directory / run.name), document=selection)
            tasks.append(dict(name=name, kind="ssh", cwd=str(Path.cwd()), output=str(run / name),
                              host="linux", connection=connection, remote_plan=remote["plan"],
                              download=selected.get("download", True), previews=remote["tasks"]))
        else:
            nodes, _ = requests_for_target(selection, run / name)
            for task in nodes:
                task["name"] = f"{name}-{task['name']}"
                task["requires"] = [f"{name}-{dependency}" for dependency in task.get("requires", ())]
            tasks.extend(nodes)
    if not tasks:
        raise ValueError("请选择支持当前任务的构建目标。")
    distribution = dict(name="distribution", kind="batch-publish", cwd=str(Path.cwd()), output=str(run / "publish"),
                        docs=document.get("docs", {}))
    if version:
        distribution["release_version"] = version
    tasks.append(distribution)
    git = git_candidates()
    return write_plan(run, tasks, git[0] if git else None), tasks


def package_source(task, publish=False):
    if task["kind"] != "package" or not task.get("build"):
        return
    stamp = task.get("source_snapshot")
    receipt = Path(task["build"]) / "release-source.json"
    if task.get("package_only"):
        task["source_snapshot"] = read_json(receipt)["source"] if receipt.is_file() else None
    elif stamp and source_stamp(Path(task["cwd"])) != stamp:
        raise ValueError(f"{task['role']} 的源码在构建期间发生变化。")
    elif publish and (stamp or task.get("sdk")):
        save_json(receipt, {"source": stamp, "sdk": task.get("sdk", "")})


def publish_release_archive(root, package, row, release_version):
    """Publish a native archive under the release label, preserving its build record."""
    original = row.get("build_path") or row.get("path") or row.get("remote_path")
    project, library_version = package.get("project"), package.get("library_version")
    if not (original and project and library_version):
        return
    filename = PurePosixPath(original).name
    prefix = f"{project}-{library_version}-"
    if not filename.startswith(prefix) or not filename.endswith((".zip", ".tar.gz")):
        return
    name = f"{project}-{release_version}-{filename[len(prefix):]}"
    if not row.get("path"):
        row["release_name"] = name
        return
    target = f"publish/{package['host']}/{name}"
    source = fs_path(safe_member(root, original))
    destination = fs_path(safe_member(root, target))
    if not source.is_file() or source.stat().st_size != row["size"]:
        raise ValueError(f"分发源文件缺失或大小不符：{source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".archive-", dir=destination.parent) as folder:
        staged = Path(folder) / name
        shutil.copyfile(source, staged)
        if staged.stat().st_size != row["size"]:
            raise ValueError(f"分发文件大小不符：{name}")
        staged.replace(destination)
    row.update(path=target, build_path=original, release_name=name)


def publish_batch(root, task, plan, result, run_command):
    statuses = {entry["name"]: entry for entry in result["tasks"]}
    packages = []
    for item in plan["tasks"]:
        entry = statuses[item["name"]]
        if item["kind"] == "package" and entry["status"] == "succeeded":
            packages.append(package_entry(root, {**item, "source_snapshot": entry.get("source_snapshot",
                                                                                     item.get("source_snapshot"))}))
        if item["kind"] == "ssh":
            packages.extend(entry.get("packages", ()))
    manifest = root / "manifest.json"
    documents = [entry for entry in packages if entry["documents"]]
    summary = {"schema": 1, "packages": packages,
               "tasks": [{"name": name, "status": entry["status"]} for name, entry in statuses.items()
                         if name != task["name"]], "documentation": {"status": "skipped"}}
    if version := task.get("release_version"):
        summary["release_version"] = version
        published_paths = {}
        for package in packages:
            for row in package["packages"]:
                original = row.get("path")
                publish_release_archive(root, package, row, version)
                if original and row["path"] != original:
                    published_paths[Path(original).as_posix()] = row["path"]
        for entry in statuses.values():
            entry["artifacts"] = [published_paths.get(Path(path).as_posix(), path)
                                  for path in entry["artifacts"]]
    save_json(manifest, summary)
    artifacts = [manifest.name]
    if not documents or (root / ".cancel").exists() or any(entry["status"] == "disconnected" for entry in statuses.values()):
        return artifacts
    settings = task["docs"]
    repositories = {role: Path(path).resolve() for role, path in settings.get("repositories", {}).items()}
    descriptions = [dict(name=entry["task"], role=entry["role"], selection=entry["scope"]) for entry in documents]
    try:
        stamps = {}
        for entry in documents:
            role = entry["role"]
            if role in repositories and role not in stamps:
                stamps[role] = source_stamp(repositories[role])
            if not entry["source"] or entry["source"] != stamps.get(role):
                raise ValueError(f"{role} · {entry['host']} 的打包源码与本地文档源码无法核对。")
        for role in release_doc_sources(descriptions):
            if role not in repositories:
                raise ValueError(f"缺少文档源码：{PRODUCTS[role]}")
        output = root / "docs"
        output.mkdir(exist_ok=True)
        doc_task = release_docs_task(descriptions, repositories,
                                     Path(settings["figures"]) if settings.get("figures") else None,
                                     Path(settings["python"]) if settings.get("python") else None,
                                     root, Path(settings.get("work", root)),
                                     all(entry["package_only"] for entry in documents))
        try:
            doc_roles = release_doc_sources(descriptions)
            for role in doc_roles:
                if role not in stamps:
                    stamps[role] = source_stamp(repositories[role])
            scope = {"products": [{**entry["scope"], "host": entry["host"]} for entry in documents],
                     "repositories": {role: str(repositories[role]) for role in doc_roles},
                     "source_revisions": stamps}
            save_json(Path(doc_task["scope"]), scope)
            if run_command(doc_task):
                raise ValueError("Toolbox 文档生成失败，请查看构建日志。")
            artifacts += [path.relative_to(root).as_posix() for path in listed_artifacts(root)]
        finally:
            shutil.rmtree(output / ".site-stage", ignore_errors=True)
        summary["documentation"] = {"status": "succeeded", "artifacts": artifacts[1:]}
    except (OSError, ValueError, KeyError) as error:
        summary["documentation"] = {"status": "failed", "error": str(error)}
        save_json(manifest, summary)
        raise
    save_json(manifest, summary)
    return artifacts
