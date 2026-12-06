"""Reuse registered dependencies and plan Toolbox assembly without changing library entry points."""

from dataclasses import replace
from pathlib import Path
import shutil

from .local_build import (BUNDLE_MODELS, HOST, UCRT_ENV, build_command, csv, probe, read_json, save_json, sdk_candidates)
from .local_ssh import safe_member
from .local_windows import fs_path, package_stage


INTEGRATIONS = ("matlab-interface", "matlab", "python-wheel", "python")


def toolbox_product(selection):
    choices = set(selection)
    if unknown := choices.difference(INTEGRATIONS):
        raise ValueError("未知 Toolbox 产物：" + "、".join(sorted(unknown)))
    modes = [mode for mode in ("matlab", "python") if mode in choices]
    components = [language for language, interface in (("matlab", "matlab-interface"), ("python", "python-wheel"))
                  if language in choices or interface in choices]
    return dict(role="toolbox", components=components, models=["none"], linkage=["none"], bundle="+".join(modes))


def registered_files(record):
    for group in ("files", "runtime", "cli_runtime", "python_runtime", "licenses"):
        yield from record.get(group, ())


def files_present(record):
    return all((path := fs_path(Path(item["source"]))).is_file() and path.stat().st_size == item["size"]
               for item in registered_files(record))


def python_tag(python):
    if not python:
        return None
    abi, platform = probe([str(python), "-I", "-B", "-c",
                           "import sys,sysconfig; print('cp%d%d%s' % (*sys.version_info[:2],getattr(sys,'abiflags','')));"
                           "print(sysconfig.get_platform().replace('-','_').replace('.','_'))"]).splitlines()
    return abi, platform


def reusable_dependencies(msys, consumer, sources, work, requirements):
    """Reuse installed components from a coherent Core build."""
    from .local_environment import recorded_builds
    policy = read_json(consumer.source / "cmake/dependency-versions.json")["suite"]
    compiler = msys / "ucrt64/bin/g++.exe"
    compiler_version = probe([str(compiler), "-dumpfullversion"]).strip()
    python_abi = None
    if any("python" in components for components, _ in requirements.values()) and consumer.python:
        python_abi = python_tag(consumer.python)
    candidates = sdk_candidates(sources.values(), work, consumer.host)
    best = {}
    inventories = []

    def matches(path, key, components):
        _, kind, role = key
        logical = "core" if role == "runner" else role
        try:
            record = read_json(path)
            selection = record["selection"]
            compiler_info = record["build_info"]
            if (record["role"] != logical or record["host"] != HOST or record["provider_abi"] != 5
                    or record["version"] != policy[logical] or selection["linkage"] != kind
                    or selection["configuration"] != consumer.configuration or selection["device"] != "cpu"
                    or selection["models"] != BUNDLE_MODELS.get(logical, "none")
                    or not components.issubset(csv(selection["components"]))
                    or compiler_info.get("CMAKE_CXX_COMPILER_ID") != "GNU"
                    or compiler_info.get("CMAKE_CXX_COMPILER_VERSION") != compiler_version
                    or not files_present(record)):
                return False
            if "python" in components:
                python = record.get("python", {})
                if (python.get("implementation"), python.get("platform")) != python_abi:
                    return False
                prefix = Path(record["prefix"])
                if logical == "core" and not any((prefix / "wheels/core").glob("openocean_field_core-*.whl")):
                    return False
            return True
        except (OSError, KeyError, TypeError, ValueError):
            return False

    for root in candidates:
        registered = root / "shared" if (root / "shared/.openocean-build/core.dist.json").is_file() else root
        selected = {}
        for key, (components, _) in requirements.items():
            role = key[2]
            logical = "core" if role == "runner" else role
            path = registered / ".openocean-build" / (logical + ".dist.json")
            if matches(path, key, components):
                selected[key] = str(path)
        if set(selected) == requirements.keys():
            return selected
        inventories.append(selected)
    if not any(key[2] == "core" for selected in inventories for key in selected):
        return best
    builds = recorded_builds(consumer.source.parent, work, sources.values(), consumer.host)

    def core_binary(record_path):
        record = read_json(Path(record_path))
        return next((item.get("sha256") for item in (*record["files"], *record.get("runtime", ()))
                     if Path(item["path"]).name == "libOpenOcean-Field-Core.dll"), None)

    for selected in inventories:
        core = next((path for key, path in selected.items() if key[2] == "core"), None)
        if not core:
            continue
        fingerprint = core_binary(core)
        if fingerprint:
            for key, (components, _) in requirements.items():
                role = key[2]
                if key in selected or role in ("core", "runner"):
                    continue
                peers = [candidate[key] for candidate in inventories if key in candidate]
                for records in builds.get(role, {}).values():
                    if record := records.get("shared") or records.get(""):
                        installed = Path(record["prefix"]) / ".openocean-build" / (role + ".dist.json")
                        if matches(installed, key, components):
                            peers.append(str(installed))
                if path := next((path for path in peers if core_binary(path) == fingerprint), None):
                    selected[key] = path
        if len(selected) > len(best):
            best = selected
    return best


def stage_dependencies(records, prefix):
    """Materialize registered install files in Release's private SDK, never in the original prefix."""
    registry = prefix / "shared/.openocean-build"
    fs_path(registry).mkdir(parents=True, exist_ok=False)
    copied = {}
    for name in records:
        path = Path(name)
        record = read_json(path)
        if not files_present(record):
            raise ValueError(f"复用的安装产物已变化：{path}")
        for item in record["files"]:
            target = safe_member(prefix / "shared", item["path"])
            source = fs_path(Path(item["source"]))
            if target in copied:
                if item.get("sha256") != copied[target]:
                    raise ValueError(f"配套安装记录包含冲突文件：{item['path']}")
                continue
            copied[target] = item.get("sha256")
            fs_path(target.parent).mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, fs_path(target))
        for wheel in (path.parent.parent / "wheels/core").glob("openocean_field_core-*.whl") if record["role"] == "core" else ():
            target = fs_path(prefix / "shared/wheels/core" / wheel.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(wheel, target)
        # Keep original producer paths in the record for the existing Toolbox packager.
        save_json(registry / path.name, record)
        for suffix in (".json", ".dependencies.json"):
            metadata = path.with_name(record["role"] + suffix)
            if metadata.is_file():
                shutil.copy2(metadata, fs_path(registry / metadata.name))


def assembly_tasks(msys, request, output, name, windows, choices, requires):
    """Use Toolbox's existing package-only stage; expose only requested files."""
    tasks = []
    for mode, implementation in (("matlab", "matlab-interface"), ("python", "python-wheel")):
        if mode not in choices and implementation not in choices:
            continue
        output_path = output / mode
        req = replace(request, package=True, package_only=True, bundle=mode if mode in choices else "",
                      sdk=request.sdk if mode in choices else None)
        stage = package_stage(output_path, windows.parent.parent) if windows else output_path.with_name(f".{mode}-stage")
        task = dict(name=f"{name}-{mode}", role="toolbox", kind="package", cwd=str(req.source),
                    host=req.host, output=str(output_path), build=str(req.build), prefix=str(req.prefix),
                    sdk=str(req.sdk) if req.sdk else "", package_docs=False, package_only=True, requires=requires,
                    selection=dict(components=(mode,), models=req.models, linkage=req.linkage, bundle=req.bundle),
                    integration=[choice for choice in (mode, implementation) if choice in choices],
                    command=build_command(msys, req, stage), env=UCRT_ENV if isinstance(msys, Path) else {})
        task["staging_output"] = str(stage)
        if windows:
            task["build_lock"] = str(windows / ".lock")
        tasks.append(task)
    return tasks


def integration_member(path, choices):
    path = Path(path)
    if "python-offline" in path.parts:
        return "python" in choices
    if "python" in path.parts:
        return "python-wheel" in choices and path.suffix == ".whl"
    if "matlab" in path.parts:
        if path.suffix == ".mltbx":
            return "matlab" in choices
        return "matlab-interface" in choices and "-runtime-" not in path.name and path.suffix == ".zip"
    return False
