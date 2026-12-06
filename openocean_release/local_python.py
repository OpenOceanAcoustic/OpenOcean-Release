"""Resolve and provision Python dependencies for selected Release products."""

from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from uuid import uuid4

from .local_build import (HOST, HOST_MSVC, Msvc, UCRT_ENV, build_cmake, check_python, check_sdk,
                          describe, dependency_components, external_options, msvc_python_candidates,
                          probe, python_candidates, read_json)
from .local_environment import error_from


PYPI_INDEX = "https://pypi.org/simple"

# Older source refs express these same profiles in tools/ucrt_build.py.
LEGACY_PROFILES = {
    "toolbox": ["numpy", "pydantic", "matplotlib"],
    "interpreter": ["numpy"],
    "development": ["numpy", "pydantic", "pybind11", "pybind11-stubgen"],
    "core": ["mypy", "wheel", "setuptools"],
}
UCRT_PACKAGES = {
    name: "mingw-w64-ucrt-x86_64-python-" + name
    for name in ("numpy", "pydantic", "matplotlib")
}
IDENTITY = """
import importlib.metadata as m, importlib.util, json, sys, sysconfig
print(json.dumps(dict(platform=sysconfig.get_platform(), version=list(sys.version_info[:2]), abi=getattr(sys, "abiflags", ""),
    implementation=sys.implementation.name, base=sys.base_prefix,
    venv=bool(importlib.util.find_spec("venv")), ensurepip=bool(importlib.util.find_spec("ensurepip")),
    packages={d.metadata['Name'].lower().replace('_', '-'): d.version for d in m.distributions()
              if d.metadata.get('Name')})))
"""


def python_selected(build):
    return bool({"python", "python-wheel"}.intersection(build.get("integrations", ()))) or any(
        "python" in row["components"] or "python" in row.get("bundle", "").split("+")
        for row in build.get("products", ()))


def binding_requirements(cmake, requests, sources, *, toolchain=None, work=None):
    checks = {}
    for req in requests:
        if "python" not in req.components and "python" not in req.bundle.split("+"):
            continue
        _, _, needs = describe(cmake, req)
        if needs["bindings"] != "ON":
            continue
        info = {}
        if needs["sdk_kinds"] and not req.package_only and req.sdk:
            info = check_sdk(cmake, req, needs, req.sdk)
        checks[req.role, needs["python_mode"]] = (req, needs, info)
        if not needs["sdk_kinds"] or req.package_only or info:
            continue
        dependencies = {(req.configuration, kind, role): (components, req.python)
                        for kind, role, components in dependency_components(req, needs)}
        reused = {}
        if work is not None and isinstance(toolchain, Path) and req.role == "toolbox" and req.bundle and req.python:
            from .local_integration import reusable_dependencies
            reused = reusable_dependencies(toolchain, req, sources, work, dependencies)
        for key, (components, _) in dependencies.items():
            role = key[2]
            if key not in reused and "python" in components and role in sources:
                dependency = replace(req, role=role, source=sources[role])
                checks.setdefault((role, "development"),
                                  (dependency, {"python_mode": "development", "bindings": "ON"}, {}))
    return list(checks.values())


def package_policies(checks):
    policies = {}
    for req, needs, _ in checks:
        manifest = read_json(req.source / "cmake/dependency-versions.json")
        profiles = manifest.get("python_profiles", LEGACY_PROFILES)
        mode = needs["python_mode"]
        names = profiles["toolbox" if req.role == "toolbox" else mode]
        if req.role == "core" and mode == "development":
            names = names + profiles["core"]
        for name in names:
            rule = manifest["python"][name]
            rules = policies.setdefault(name, [])
            if rule not in rules:
                rules.append(rule)
    return policies


def requirement(name, policies):
    operators = {"exact": "==", "minimum": ">=", "maximum_exclusive": "<"}
    return name + ",".join(dict.fromkeys(operators[key] + value for rule in policies for key, value in rule.items()))


def satisfies(version, policies):
    if not version:
        return False
    match = re.match(r"\d+(?:\.\d+)*", version)
    numeric = tuple(map(int, match[0].split("."))) if match else ()
    for rule in policies:
        if "exact" in rule:
            if version != rule["exact"]:
                return False
        elif numeric < tuple(map(int, rule["minimum"].split("."))):
            return False
        elif "maximum_exclusive" in rule and numeric >= tuple(map(int, rule["maximum_exclusive"].split("."))):
            return False
    return True


def venv_candidates(directory):
    if not directory:
        return []
    root = Path(directory)
    return [root / "Scripts/python.exe", root / "bin/python.exe", root / "bin/python3", root / "bin/python"]


def python_options(toolchain, work, sources, explicit):
    managed = work / "python-envs"
    ready = sorted(managed.glob("*/.openocean-ready")) if managed.is_dir() else []
    values = [explicit, *(path for item in ready for path in venv_candidates(item.parent)),
              *venv_candidates(os.getenv("VIRTUAL_ENV"))]
    if isinstance(toolchain, Msvc):
        values.extend(msvc_python_candidates(sources.values()))
    elif toolchain:
        values.extend(python_candidates(toolchain, docs=False, sources=sources.values()))
    else:
        values.extend((sys.executable, shutil.which("python3")))
        for root in (work, *sources.values()):
            for name in (".venv", "venv", "python"):
                values.extend(venv_candidates(root / name))
        for root in os.getenv("OPENOCEAN_PYTHON_SEARCH_PATHS", "").split(os.pathsep):
            if root:
                values.extend((root, *venv_candidates(root)))
    # Resolving a Linux venv's python symlink would change its environment.
    return list(dict.fromkeys(Path(value).expanduser().absolute() for value in values if value))


def identity(python, toolchain):
    try:
        info = json.loads(probe([str(python), "-I", "-B", "-c", IDENTITY], timeout=10))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    tag = info["platform"]
    if info["implementation"] != "cpython" or info["version"] < [3, 10]:
        return None
    if isinstance(toolchain, Msvc):
        return info if tag == "win-amd64" else None
    if toolchain:
        return info if tag == "mingw_x86_64_ucrt_gnu" and Path(info["base"]).resolve() == (toolchain / "ucrt64").resolve() else None
    return info if tag.startswith("linux-") else None


def target_plan(document):
    from .local_targets import target_requests

    if not python_selected(document):
        return {"status": "unused"}
    toolchain, requests, work, sources = target_requests(document)
    cmake = build_cmake(toolchain)
    checks = binding_requirements(cmake, requests, sources)
    if not checks:
        return {"status": "unused"}
    candidates = python_options(toolchain, work, sources, requests[0].python)
    compatible = []
    unavailable = []
    for candidate in candidates:
        if not candidate.is_file() or not (info := identity(candidate, toolchain)):
            continue
        candidate_checks = checks
        if document.get("integrations"):
            candidate_checks = binding_requirements(cmake, [replace(req, python=candidate) for req in requests],
                                                    sources, toolchain=toolchain, work=work)
        prerequisites = [error_from(check_python, cmake, toolchain, replace(req, python=candidate),
                                   {**needs, "bindings": "OFF"}, sdk) for req, needs, sdk in candidate_checks]
        if reason := next(filter(None, prerequisites), ""):
            unavailable.append(reason)
            continue
        diagnostics = [error_from(check_python, cmake, toolchain, replace(req, python=candidate), needs, sdk)
                       for req, needs, sdk in candidate_checks]
        if not any(diagnostics):
            return {"status": "ready", "python": str(candidate)}
        compatible.append((candidate, info, next(reason for reason in diagnostics if reason), candidate_checks))
    ucrt = toolchain if toolchain and not isinstance(toolchain, Msvc) else None
    base, info, reason, checks = compatible[0] if compatible else (
        None, {}, next(iter(unavailable), "找不到匹配的 Python 解释器。"), checks)
    native = []
    if ucrt:
        system = ucrt / "ucrt64/bin/python.exe"
        # UCRT environments inherit native packages from this installation.
        base, info = system, identity(system, toolchain) or {}
        if not info:
            native.append("mingw-w64-ucrt-x86_64-python")
        if not info or "pip" not in info["packages"]:
            native.append("mingw-w64-ucrt-x86_64-python-pip")
    policies = package_policies(checks)
    if ucrt:
        native.extend(UCRT_PACKAGES[name] for name, rules in policies.items() if name in UCRT_PACKAGES
                      and not satisfies(info.get("packages", {}).get(name), rules))
    installer = ""
    if base is None and not unavailable and isinstance(toolchain, Msvc) and shutil.which("winget.exe"):
        installer = "WinGet: Python.Python.3.12（x64，当前用户）"
    if base is None and not installer:
        raise ValueError(reason + "请在目标主机准备匹配的 Python，再查询。")
    if not toolchain and not (info["venv"] and info["ensurepip"]):
        raise ValueError("目标 Linux 的 Python 缺少 venv/ensurepip，请安装发行版的 Python venv 组件后再查询。")
    requirements = [requirement(name, rules) for name, rules in policies.items()
                    if not ucrt or name not in UCRT_PACKAGES]
    return {"status": "install", "base": str(base or ""), "installer": installer, "native": native,
            "requirements": requirements, "pip_index": PYPI_INDEX, "reason": reason,
            "destination": str(work / "python-envs"), "host": HOST_MSVC if isinstance(toolchain, Msvc) else HOST}


def install_environment(document, plan):
    from .local_targets import target_requests

    toolchain, requests, work, sources = target_requests(document)
    if plan != target_plan(document):
        raise ValueError("Python 环境或依赖清单已变化，请重新查询并确认。")
    if plan["status"] != "install":
        raise ValueError("没有已确认的 Python 环境安装计划。")
    log = []

    def run(command, env=None):
        command = [str(arg) for arg in command]
        log.append(subprocess.list2cmdline(command))
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              encoding="utf-8", errors="replace", timeout=1200, **external_options(env))
        log.append(done.stdout.strip())
        if done.returncode:
            raise ValueError("\n".join(log))

    if plan["native"]:
        run([toolchain / "usr/bin/bash.exe", "--login", "-c", 'pacman -S --needed --noconfirm -- "$@"',
             "openocean-release", *plan["native"]], UCRT_ENV)
    base = Path(plan["base"]) if plan["base"] else None
    if plan["installer"]:
        run(["winget.exe", "install", "--id", "Python.Python.3.12", "--exact", "--architecture", "x64",
             "--scope", "user", "--source", "winget", "--no-upgrade", "--accept-source-agreements", "--accept-package-agreements",
             "--disable-interactivity"])
        base = next(iter(msvc_python_candidates(sources.values())), None)
    if not base or not (info := identity(base, toolchain)):
        raise ValueError("安装后未找到匹配的 Python。\n" + "\n".join(log))
    abi = "cp" + "".join(map(str, info["version"])) + info["abi"]
    root = Path(plan["destination"]).resolve()
    root.mkdir(parents=True, exist_ok=True)
    folder = root / f"{plan['host']}-{abi}-{uuid4().hex[:8]}"
    ucrt = bool(toolchain and not isinstance(toolchain, Msvc))
    run([base, "-I", "-B", "-m", "venv", *(["--system-site-packages"] if ucrt else []), folder])
    python = next((path for path in venv_candidates(folder) if path.is_file()), None)
    if not python:
        raise ValueError(f"虚拟环境未生成 Python：{folder}")
    requirements = folder / "requirements.txt"
    requirements.write_text("\n".join(plan["requirements"]) + "\n", encoding="utf-8")
    if plan["requirements"]:
        run([python, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-input",
             "install", "--index-url", plan["pip_index"], "--only-binary=:all:", "-r", requirements],
            {"PIP_CONFIG_FILE": os.devnull})
    cmake = build_cmake(toolchain)
    checks = binding_requirements(cmake, [replace(req, python=python) for req in requests], sources,
                                   toolchain=toolchain, work=work if document.get("integrations") else None)
    for req, needs, sdk in checks:
        reason = error_from(check_python, cmake, toolchain, replace(req, python=python), needs, sdk)
        if reason:
            raise ValueError(f"{req.role} · {reason}\n" + "\n".join(log))
    (folder / ".openocean-ready").touch()
    return {"python": str(python), "log": "\n".join(filter(None, log))}
