"""Target-side inspection and planning shared by Windows, SSH and WSL."""

from argparse import Namespace
from dataclasses import replace
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

from .local_assets import read_asset
from .local_build import (HOST, HOST_MSVC, Msvc, PRODUCTS, build_cmake, capabilities, csv,
                          local_plan, matlab_candidates, msvc_python_candidates, probe, python_candidates)
from .local_cuda import SDK_PROBE, cuda_candidates, prepare_cuda
from .local_environment import dependency_candidates, product_environment, recorded_builds
from .local_msvc import tools as msvc_tools
from .local_snapshot import source_stamp
from .local_sources import find_sources, git_candidates


def ready_sources(document):
    workspace = Path(document["workspace"]).expanduser().resolve()
    overrides = {role: Path(path).expanduser().resolve() for role, path in document.get("sources", {}).items() if path}
    return workspace, find_sources(workspace, overrides, {})


def target_work(document, toolchain):
    work = Path(document["work"]).expanduser().resolve()
    return work / "msvc" if isinstance(toolchain, Msvc) else work


def prepare_target_cuda(document, source=None):
    from .local_cli import select_toolchain

    toolchain = select_toolchain(document.get("toolchain"), document.get("msys"), document.get("visual_studio"))
    cmake = build_cmake(toolchain)
    if source is None:
        _, sources = ready_sources(document)
        ready = [item.path for item in sources.values() if item.status == "ready" and (item.path / SDK_PROBE).is_file()]
    else:
        ready = [Path(source).expanduser().resolve()]
        if not (ready[0] / SDK_PROBE).is_file():
            raise ValueError(f"CUDA 构建缺少 Toolkit 探测入口：{ready[0] / SDK_PROBE}")
    supported = [path for path in ready if csv(capabilities(cmake, path).get("cuda_models", ""))]
    if not supported:
        raise ValueError("请提供声明了 CUDA 模型和 Toolkit 探测入口的源码库。")
    return prepare_cuda(supported, target_work(document, toolchain), cmake)


def inspect_target(document):
    from .local_cli import select_toolchain

    toolchain = select_toolchain(document.get("toolchain"), document.get("msys"), document.get("visual_studio"))
    workspace, sources = ready_sources(document)
    work = target_work(document, toolchain)
    host = HOST_MSVC if isinstance(toolchain, Msvc) else HOST
    ready = [item.path for item in sources.values() if item.status == "ready"]
    options = document.get("paths", {})
    records = recorded_builds(workspace, work, ready, host)
    candidates = dependency_candidates(workspace, work, ready)
    if isinstance(toolchain, Msvc):
        candidates["visual_studio"] = [toolchain.installation]
        candidates["python"] = msvc_python_candidates(ready)
    elif toolchain:
        candidates["msys"] = [toolchain]
        candidates["python"] = python_candidates(toolchain, docs=False, sources=ready)
        candidates["matlab"] = matlab_candidates()
    else:
        candidates["python"] = [Path(sys.executable)]
    tool_versions, reports, notes = {}, {}, []
    cuda, cuda_errors = {}, []
    cuda_can_prepare = False
    cuda_override = options.get("cuda")
    binaries = {name: shutil.which(name) for name in ("git", "ninja", "bash", "gcc", "g++")}
    if toolchain and not isinstance(toolchain, Msvc):
        binaries.update({name: str(toolchain / "ucrt64/bin" / (name + ".exe")) for name in ("gcc", "g++", "ninja")})
        binaries["bash"] = str(toolchain / "usr/bin/bash.exe")
    if isinstance(toolchain, Msvc):
        for name in ("gcc", "g++", "bash"):
            binaries.pop(name)
        try:
            selected, environment, _ = msvc_tools(toolchain)
            binaries["ninja"] = str(selected["ninja"])
            version = next((value for name, value in environment.items() if name.upper() == "VCTOOLSVERSION"), "")
            tool_versions["compiler"] = {"path": str(selected["cl"]), "version": f"MSVC {version}".strip()}
        except (OSError, ValueError, subprocess.SubprocessError):
            binaries.pop("ninja", None)
    for name, binary in binaries.items():
        if binary:
            try:
                line = probe([binary, "--version"], timeout=4).splitlines()[0]
                tool_versions[name] = {"path": binary, "version": line}
            except (IndexError, OSError, ValueError, subprocess.SubprocessError):
                continue
    try:
        cmake = build_cmake(toolchain)
        tool_versions["cmake"] = {"path": str(cmake), "version": probe([str(cmake), "--version"]).splitlines()[0]}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        cmake = None
        notes.append(str(error))
    for role, item in sources.items():
        status = {"path": str(item.path), "status": item.status}
        reports[role] = status
        if item.status != "ready":
            continue
        try:
            asset = read_asset(item.path, role, cmake)
            status["asset"] = asset
            paths = {}
            for key in ("python", "deps", "sdk", "node", "matlab"):
                values = candidates.get(key, [])
                explicit = options.get(key)
                paths[key] = Path(explicit) if explicit else values[0] if len(values) == 1 else None
            paths["cuda"] = None
            cuda_error = ""
            if asset["backends"]["gpu"] and cmake:
                try:
                    toolkits = cuda_candidates(item.path, work, cmake, cuda_override)
                    paths["cuda"] = Path(toolkits[0]["root"])
                    for sdk in toolkits:
                        cuda.setdefault(sdk["root"], sdk)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    cuda_error = str(error)
                    cuda_errors.append(f"{PRODUCTS[role]}：{cuda_error}")
                    cuda_can_prepare |= (item.path / SDK_PROBE).is_file()
            status["paths"] = paths
            can_supply = bool(paths["sdk"] or sources["core"].status == "ready")
            errors = product_environment(toolchain, cmake, asset, item.path, work, paths, can_supply)
            if cuda_error:
                errors["cuda"] = cuda_error
            if role == "core" and not paths["sdk"] and any(sources[k].status != "ready" for k in
                                                               ("pe", "normal_mode", "ray_mode", "wi", "couple")):
                errors["runner"] = "完整 Runner 需要五个模型库源码。"
            if not toolchain or isinstance(toolchain, Msvc):
                errors["bundles"] = "完整 .mltbx 和七库离线套件使用现有 UCRT64 分发入口。"
            status["errors"] = errors
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            status["errors"] = {"common": str(error)}
    candidates["cuda"] = list(cuda)
    driver = ""
    if shutil.which("nvidia-smi"):
        try:
            driver = probe(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"], timeout=6).strip()
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    records = {role: {str(folder): variants for folder, variants in builds.items()} for role, builds in records.items()}
    machine = dict(hostname=platform.node(), system=platform.system(), architecture=platform.machine())
    return dict(protocol=1, host=host, machine=machine, workspace=workspace, work=work, tools=tool_versions, candidates=candidates,
                roles=reports, notes=notes, cuda=list(cuda.values()), cuda_selected=next(iter(cuda.values()), None),
                cuda_error="\n".join(cuda_errors) if not cuda else "", cuda_can_prepare=cuda_can_prepare,
                cuda_runtime=driver, records=records)


def target_requests(document):
    from .local_cli import make_request, select_toolchain
    from .local_integration import toolbox_product

    toolchain = select_toolchain(document.get("toolchain"), document.get("msys"), document.get("visual_studio"))
    _, reports = ready_sources(document)
    build_root = Path(document["work"]).expanduser().resolve()
    sources = {role: entry.path for role, entry in reports.items() if entry.status == "ready"}
    paths = document.get("paths", {})
    requests = []
    roles = set()
    entries = list(document["products"])
    if document.get("integrations"):
        overrides = document.get("integration_paths", {})
        entries.append({**toolbox_product(document["integrations"]),
                        "build": overrides.get("build_dir"), "prefix": overrides.get("prefix")})
    for entry in entries:
        role = entry["role"]
        if role in roles:
            raise ValueError(f"同一目标中重复选择库：{role}")
        if role not in sources:
            from .local_build import MissingSources
            raise MissingSources((role,))
        roles.add(role)
        cuda = entry.get("device", "cpu") == "cuda"
        args = Namespace(product=role, components=",".join(entry["components"]), models=",".join(entry["models"]),
                         linkage=",".join(entry["linkage"]), device="cuda" if cuda else "cpu",
                         config=document.get("configuration", "Release"), jobs=document.get("jobs", 4),
                         build_only=False, package_only=document.get("package_only", False),
                         bundle=entry.get("bundle", ""), package_docs=entry.get("docs", False),
                         build_dir=entry.get("build"), prefix=entry.get("prefix"), sdk_prefix=paths.get("sdk"),
                         python=paths.get("python"), matlab=paths.get("matlab"), offline_deps=paths.get("offline"),
                         node_deps_root=paths.get("node"), dependency_prefix=paths.get("deps"),
                         cuda_root=paths.get("cuda") if cuda else None)
        requests.append(make_request(args, sources[role], toolchain, build_root))
    if not requests:
        raise ValueError("目标需要至少一项产品。")
    return toolchain, requests, target_work(document, toolchain), sources


def requests_for_target(document, run, integration_root=None):
    toolchain, requests, working, sources = target_requests(document)
    integration = document.get("integrations")
    host = requests[0].host
    platform = Path("windows") / ("msvc" if host == HOST_MSVC else "ucrt64") if host.startswith("windows") else Path("linux")
    tasks = local_plan(toolchain, requests, run, working, sources, integrations=integration,
                       integration_output=(integration_root or run / "integrations") / platform)
    for task in tasks:
        if task["kind"] in ("package", "sdk") and task.get("build"):
            task["source_snapshot"] = source_stamp(Path(task["cwd"]))
    return tasks, sources
