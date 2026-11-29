"""Read-only tool and installed-build discovery for the desktop menu."""

from dataclasses import replace
import os
from pathlib import Path
import subprocess

from .local_build import (HOST, HOST_MSVC, Msvc, BuildRequest, capabilities, check_build_environment, check_python,
                          check_wasm, csv, probe, read_json, UCRT_ENV, unique_paths)
from .local_windows import managed_work


def dependency_candidates(workspace, work, sources):
    roots = [root for parent in (workspace, work, *sources) if parent
             for root in (parent, parent / ".deps", parent / "deps")]
    node = unique_paths([os.getenv("OPENOCEAN_NODE_DEPS_ROOT"), *(root / "node" for root in roots)])
    offline = unique_paths([os.getenv("OPENOCEAN_OFFLINE_DEPS"), *(root / "wheels" for root in roots)])
    deps = unique_paths([os.getenv("OPENOCEAN_DEPENDENCY_PREFIX"),
                         *os.getenv("CMAKE_PREFIX_PATH", "").split(os.pathsep)])
    return {
        "node": [path for path in node if path.is_dir() and any(path.glob("*/*/package-lock.json"))],
        "offline": [path for path in offline if path.is_dir() and any(path.glob("*.whl"))],
        "deps": [path for path in deps if path.is_dir()],
    }


def error_from(check, *args):
    try:
        check(*args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        message = str(error)
        if message.startswith("CMake Error") and "\n" in message:
            message = message.split("\n", 1)[1].split("Call Stack", 1)[0].strip()
            return " ".join(message.split())
        return message
    return ""


def product_environment(msys, cmake, asset, source, work, paths, can_supply_core):
    if cmake is None:
        return {"common": "需要可用的 MSYS2 UCRT64 和 CMake。"}
    role = asset["role"]
    caps = capabilities(cmake, source)
    linkage = ("shared",) if asset["linkages"] else ("none",)
    models = tuple(asset["models"]) or ("none",)
    msvc = isinstance(msys, Msvc)
    request = BuildRequest(role, source, (), models, linkage, work / "build", work / "install",
                           python=paths["python"], matlab=paths["matlab"], cuda=paths["cuda"],
                           sdk=paths["sdk"], node_deps=paths["node"], dependencies=paths["deps"],
                           host=HOST_MSVC if msvc else HOST)
    state = {
        "native": (error_from(check_build_environment, cmake, msys, replace(request, cuda=None),
                              [(linkage[0], "native", "", "")], caps) if asset["linkages"] else ""),
        "matlab_bundle": "" if request.matlab and request.matlab.is_file() else "完整 .mltbx 需要本机 MATLAB。",
        "core": "" if can_supply_core else "缺少 OpenOcean-Field-Core 源码，请先准备源码。",
    }
    python_tool = error_from(check_python, cmake, msys, request,
                             {"python_mode": "interpreter", "bindings": "OFF"}, {})
    state["cuda"] = python_tool
    if "wasm" in asset["components"] and msvc:
        state["wasm"] = {model: "WASM 使用原有 Emscripten 构建入口。" for model in asset["wasmModels"]}
    elif "wasm" in asset["components"]:
        shell = [str(msys / "usr/bin/bash.exe"), "--login"] if msys else ["bash"]
        script = 'for x in emcc emcmake node npm; do command -v "$x" >/dev/null || printf "%s\n" "$x"; done; true'
        try:
            if msys:
                script = 'export PATH="/ucrt64/bin:/usr/bin:$PATH"; ' + script
            tools = probe([*shell, "-c", script], env=UCRT_ENV if msys else None).split()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            tools = [str(error)]
        missing_tools = "缺少 WASM 工具：" + "、".join(tools) if tools else ""
        if not request.node_deps:
            failed = "WASM 需要已准备好的 Node 依赖目录。"
            missing_tools = "\n".join(filter(None, (missing_tools, failed)))
        state["wasm"] = {
            model: (missing_tools or python_tool
                    or error_from(check_wasm, msys, source, (model,), request.node_deps))
            for model in asset["wasmModels"]
        }
    return state


def recorded_builds(workspace, work, sources, host=HOST):
    def directories(path):
        try:
            return [child for child in path.iterdir() if child.is_dir()]
        except OSError:
            return []

    bases = [path for source in sources for path in directories(source) if path.name.startswith("build")]
    if workspace:
        bases.extend(path for path in directories(workspace) if path.name.startswith(("build", ".")))
        bases.extend(directories(workspace / "tmp"))
    bases.extend(directories(work / "build"))
    if windows := managed_work(work, host):
        bases.extend(directories(windows / "b"))
        bases.extend(directories(windows / "d"))
    folders = unique_paths([*bases, *(child for base in bases for child in directories(base))])
    records = {}
    for folder in folders:
        for kind, record in records_in(folder, host).items():
            records.setdefault(record["role"], {}).setdefault(folder, {})[kind] = record
    return records


def records_in(folder, host=HOST):
    result = {}
    for kind in ("", "static", "shared", "wasm"):
        path = folder / kind / "dist-record.json"
        if not path.is_file():
            continue
        try:
            record = read_json(path)
            if (record["host"] != host or Path(record["build"]).resolve() != path.parent.resolve()
                    or not Path(record["prefix"]).is_dir()):
                continue
            if kind == "" and record["selection"]["linkage"] not in ("none", "shared"):
                continue
            result[kind] = record
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return result


def matching_builds(records, components, models, linkages, config, cuda):
    native = set(components) - {"wasm"}
    selected = {}
    for kind in linkages:
        requested = native - {"python"} if kind == "static" and "shared" in linkages else native
        if requested:
            selected[kind] = requested
    if "wasm" in components:
        selected["wasm"] = {"wasm"}
    matching = {}
    if not selected:
        return matching
    for folder, entries in records.items():
        prefixes = set()
        for kind, requested in selected.items():
            flat = kind == "none" or kind == "shared" and set(selected) == {"shared"} and kind not in entries
            record = entries.get("" if flat else kind)
            if record is None:
                break
            saved = record.get("selection", {})
            if (set(csv(saved.get("requested", ""))) != requested or set(csv(saved.get("models", ""))) != set(models)
                    or saved.get("configuration") != config or saved.get("linkage") != ("static" if kind == "wasm" else kind)
                    or saved.get("device") != ("cuda" if cuda and kind != "wasm" else "cpu")):
                break
            prefix = Path(record["prefix"])
            prefixes.add(prefix if flat else prefix.parent)
        else:
            if len(prefixes) == 1:
                matching[folder] = prefixes.pop()
    return matching
