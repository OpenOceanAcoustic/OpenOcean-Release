"""Plan local distributions using the selected repositories' build interfaces."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import ctypes
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import platform
import re
import shutil
import subprocess
import sys

from .docs import ROOT, documentation_command, require_doxygen
from .local_msvc import HOST_MSVC, Msvc, tools as msvc_tools
from .local_windows import fs_path, managed_work, package_stage, slot


HOST = "windows-x86_64-ucrt" if os.name == "nt" else f"linux-{platform.machine()}"
UCRT_ENV = {"MSYSTEM": "UCRT64", "CHERE_INVOKING": "1", "MSYS2_PATH_TYPE": "inherit"}
PRODUCTS = {
    "core": "OpenOcean-Field-Core",
    "pe": "OpenOcean-Field-PE",
    "normal_mode": "OpenOcean-Field-NormalMode",
    "ray_mode": "OpenOcean-Field-RayMode",
    "couple": "OpenOcean-Field-Couple",
    "wi": "OpenOcean-Field-WI",
    "toolbox": "OpenOcean-Field-Toolbox",
}
BUNDLE_MODELS = {"pe": "ram,ramgeo,rams", "normal_mode": "kraken,krakenc",
                 "ray_mode": "2d,nx2d,3d", "couple": "couple", "wi": "oast"}
RUNNER_PACKAGES = {
    "OpenOceanFieldPE": "pe", "OpenOceanFieldNormalMode": "normal_mode",
    "OpenOceanFieldRayModeBellhop": "ray_mode", "OpenOceanFieldCouple": "couple",
    "OpenOceanCouple": "couple", "OpenOceanFieldWI": "wi",
}
BASH_ENTRY = 'set -e; repo=$(/usr/bin/cygpath -u -- "$1"); shift; cd -- "$repo"; exec /usr/bin/bash -- "$repo/build.sh" "$@"'


def application_argv(*args):
    if getattr(sys, "frozen", False):
        return [sys.executable, "local", *args]
    if (ROOT / "main.py").is_file():
        return [sys.executable, str(ROOT / "main.py"), "local", *args]
    return [sys.executable, "-m", "openocean_release.local_cli", *args]


def read_json(path: Path):
    return json.loads(fs_path(path).read_text(encoding="utf-8-sig"))


def data_lines(text: str) -> dict[str, str]:
    return dict(line.partition("=")[::2] for line in text.splitlines() if "=" in line)


def csv(value: str) -> tuple[str, ...]:
    return tuple(filter(None, value.split(",")))


def external_options(extra=None, path_prepend=()) -> dict:
    env = os.environ.copy()
    if getattr(sys, "frozen", False):
        bundle = Path(sys._MEIPASS)
        env["PATH"] = os.pathsep.join(part for part in env.get("PATH", "").split(os.pathsep)
                                      if part and not Path(part).resolve().is_relative_to(bundle))
        if os.name == "nt":
            ctypes.windll.kernel32.SetDllDirectoryW(None)
    env.update(PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    env.update(extra or {})
    if path_prepend:
        env["PATH"] = os.pathsep.join([*path_prepend, env.get("PATH", "")])
    return {"env": env, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def probe(command, *, env=None, path_prepend=(), timeout=45) -> str:
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=timeout, **external_options(env, path_prepend))
    if result.returncode:
        raise ValueError(result.stderr.strip() or result.stdout.strip() or f"退出代码 {result.returncode}")
    return result.stdout


def unique_paths(values) -> list[Path]:
    return list(dict.fromkeys(Path(value).expanduser().resolve() for value in values if value))


def valid_msys(root: Path) -> bool:
    return (root / "ucrt64").is_dir() and all((root / name).is_file()
        for name in ("usr/bin/bash.exe", "usr/bin/cygpath.exe", "usr/bin/msys-2.0.dll", "etc/msystem"))


def installed_locations(pattern):
    if os.name != "nt":
        return
    import winreg

    uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, uninstall, 0, winreg.KEY_READ | view) as key:
                    for index in range(winreg.QueryInfoKey(key)[0]):
                        try:
                            with winreg.OpenKey(key, winreg.EnumKey(key, index)) as item:
                                if not re.match(pattern, winreg.QueryValueEx(item, "DisplayName")[0], re.I):
                                    continue
                                for name in ("InstallLocation", "DisplayIcon", "UninstallString"):
                                    try:
                                        value = os.path.expandvars(winreg.QueryValueEx(item, name)[0]).strip()
                                    except OSError:
                                        continue
                                    if name == "InstallLocation":
                                        yield value.strip('"')
                                    elif match := re.match(r'^"([^"]+)"|^(.+?\.exe)(?:[ ,]|$)', value, re.I):
                                        yield match[1] or match[2]
                        except OSError:
                            continue
            except OSError:
                continue


def detect_msys() -> list[Path]:
    paths = unique_paths([os.getenv("OPENOCEAN_MSYS2_ROOT"), os.getenv("MINGW_PREFIX"),
                          os.getenv("MSYSTEM_PREFIX"), *os.get_exec_path(),
                          *installed_locations(r"^MSYS2(?:$|[\s(])")])
    return list(dict.fromkeys(parent for path in paths for parent in (path, *path.parents[:3])
                              if valid_msys(parent)))


def build_cmake(msys: Path | None) -> Path:
    if isinstance(msys, Msvc):
        return msvc_tools(msys)[0]["cmake"]
    if os.name == "nt":
        if msys and valid_msys(msys) and (cmake := msys / "ucrt64/bin/cmake.exe").is_file():
            return cmake
        raise ValueError("需要 MSYS2 UCRT64 Bash 和 CMake，请选择 MSYS2 根目录。")
    if sys.platform.startswith("linux"):
        cmake = shutil.which("cmake")
        if cmake and shutil.which("bash"):
            return Path(cmake)
        raise ValueError("Linux 构建需要 PATH 中的 Bash 和 CMake。")
    raise ValueError("本地构建支持 Windows UCRT64 和 Linux。")


def matlab_candidates() -> list[Path]:
    roots = unique_paths(installed_locations(r"^MATLAB(?:$|[\s(])"))
    return [path for path in unique_paths([os.getenv("OPENOCEAN_MATLAB"), shutil.which("matlab.exe"),
            *(parent / "bin/matlab.exe" for root in roots for parent in (root, *root.parents[:2]))])
            if path.is_file()]


def python_candidates(msys: Path | None, *, docs: bool, sources=()) -> list[Path]:
    exe = "python.exe" if os.name == "nt" else "python3"
    values = [os.environ.get("OPENOCEAN_UCRT_PYTHON"), msys / "ucrt64/bin/python.exe" if msys else None]
    for folder in os.get_exec_path():
        values.append(Path(folder) / exe)
    configured = unique_paths(os.environ.get("OPENOCEAN_PYTHON_SEARCH_PATHS", "").split(";"))
    for folder in [*configured, *(source / subdir for source in sources for subdir in (".venv", "venv"))]:
        values.extend([folder, folder / "Scripts" / exe, folder / "bin" / exe])
    if docs and not getattr(sys, "frozen", False):
        values.insert(0, sys.executable)
    if docs and os.name == "nt" and (launcher := shutil.which("py.exe")):
        try:
            values.extend(re.findall(r"^\s*-\S+\s+(?:\*\s+)?(.+?\.exe)\s*$",
                                     probe([launcher, "-0p"]), re.MULTILINE | re.IGNORECASE))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    if docs and os.name == "nt":
        values.extend(Path(location) / "python.exe" for location in installed_locations(r"^Python [0-9]"))
    values = [path for path in unique_paths(values)
              if "windowsapps" not in str(path).lower()
              and path.name.lower() in {"python.exe", "python3.exe", "python3", "python"} and path.is_file()]
    if docs:
        return values
    if not msys:
        return []
    ucrt = (msys / "ucrt64").resolve()
    explicit = os.environ.get("OPENOCEAN_UCRT_PYTHON")
    accepted = []
    for path in values:
        config = path.parent.parent / "pyvenv.cfg"
        venv = data_lines(config.read_text(encoding="utf-8", errors="replace").replace(" = ", "=")) if config.is_file() else {}
        home = venv.get("home")
        if (path.is_relative_to(ucrt) or home and Path(home).resolve().is_relative_to(ucrt)
                or explicit and path == Path(explicit).resolve()):
            accepted.append(path)
    return accepted


def msvc_python_candidates(sources=()):
    result = []
    for path in python_candidates(None, docs=True, sources=sources):
        try:
            if path.is_file() and probe([str(path), "-I", "-B", "-c",
                    "import sys,sysconfig;print(sys.implementation.name,sysconfig.get_platform())"],
                    timeout=5).strip() == "cpython win-amd64":
                result.append(path)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return result


def sdk_candidates(sources, work: Path, host=HOST) -> list[Path]:
    seeds = set(sources)
    seeds.update(path.parent for path in sources)
    prefixes = [path for name in ("OPENOCEAN_SDK_SEARCH_PATHS", "CMAKE_PREFIX_PATH")
                for path in os.getenv(name, "").replace(";", os.pathsep).split(os.pathsep)]
    seeds.update(unique_paths([os.getenv("OPENOCEAN_SDK_PREFIX"), *prefixes, work / "sdk"]))
    candidates = set(seeds)
    if (work / "sdk").is_dir():
        candidates.update(path for path in (work / "sdk").iterdir() if path.is_dir())
    if windows := managed_work(work, host):
        for store in (windows / "i", windows / "s"):
            if store.is_dir():
                candidates.update(path for path in store.iterdir() if path.is_dir())
    for base in seeds:
        children = list(base.iterdir()) if base.is_dir() else []
        for root in [base, *(folder for folder in children if folder.is_dir())]:
            candidates.update((root / "sdk", root / "install", root / "build-ucrt/install"))
            installed = root / "build-ucrt/install"
            if installed.is_dir():
                candidates.update(path for path in installed.iterdir() if path.is_dir())
    return sorted(path.resolve() for path in candidates
                  if any((path / part / ".openocean-build/core.dist.json").is_file()
                         for part in ("", "shared", "static")))


@dataclass(frozen=True)
class BuildRequest:
    role: str
    source: Path
    components: tuple[str, ...]
    models: tuple[str, ...]
    linkage: tuple[str, ...]
    build: Path
    prefix: Path
    configuration: str = "Release"
    jobs: int = 4
    package_only: bool = False
    package_docs: bool = False
    package: bool = True
    bundle: str = ""
    sdk: Path | None = None
    python: Path | None = None
    matlab: Path | None = None
    cuda: Path | None = None
    offline: Path | None = None
    node_deps: Path | None = None
    dependencies: Path | None = None
    custom_prefix: bool = False
    host: str = HOST
    custom_build: bool = False


def profile_paths(work, role, components, models, cuda, config):
    profile = "-".join(("-".join(components), "-".join(models), "cuda" if cuda else "cpu", config))
    return work / "build" / role / profile, work / "install" / role / profile


def query(cmake: Path, root: Path, action: str, options=None) -> str:
    script = root / "cmake/query.cmake"
    if not script.is_file():
        raise ValueError(f"找不到构建能力查询：{script}")
    command = [str(cmake), f"-DOO_ACTION={action}"]
    command.extend(f"-D{key}={value}" for key, value in (options or {}).items())
    return probe([*command, "-P", str(script)])


def capabilities(cmake: Path, root: Path) -> dict:
    return data_lines(query(cmake, root, "capabilities"))


def describe(cmake: Path, req: BuildRequest):
    if not (req.source / "build.sh").is_file():
        raise ValueError(f"找不到 build.sh：{req.source}")
    if req.build == req.prefix:
        raise ValueError("构建目录和安装目录必须不同。")
    if req.bundle and os.name != "nt":
        raise ValueError("完整 .mltbx 和七库 Python 离线包当前使用 Windows 分发规则。")
    if req.host == HOST_MSVC and (req.bundle or "wasm" in req.components):
        raise ValueError("MSVC 入口提供原生 SDK、CLI、FieldCore 和独立 wheel。完整套件及 WASM 请使用原有入口。")
    for mode in req.bundle.split("+") if req.bundle else ():
        if req.role != "toolbox" or mode not in req.components:
            raise ValueError(f"完整集成包要求选择 Toolbox 的 {mode} 组件。")
    opts = dict(OO_REQUEST_COMPONENTS=",".join(req.components), OO_REQUEST_MODELS=",".join(req.models),
                OO_REQUEST_LINKAGE=",".join(req.linkage), OO_REQUEST_CUDA="ON" if req.cuda else "OFF",
                OO_REQUEST_CONTRACTS="OFF", OO_PACKAGE_ONLY="ON" if req.package_only else "OFF",
                OO_MATLAB_RUNTIME="ON" if req.bundle else "OFF")
    output = query(cmake, req.source, "plan", opts)
    nodes = [line.split("=", 1)[1].split("|") for line in output.splitlines() if line.startswith("node=")]
    return data_lines(output), nodes, data_lines(query(cmake, req.source, "requirements", opts))


def check_records(req: BuildRequest, nodes, canonical: dict) -> None:
    for kind, toolchain, products, _ in nodes:
        folder = req.build if kind == "none" or flat_record(req) else req.build / kind
        path = folder / "dist-record.json"
        if not path.is_file():
            raise ValueError(f"未找到登记产物：{path}")
        record = read_json(path)
        mode = "cpu" if toolchain == "emscripten" or not req.cuda else "cuda"
        wanted = dict(requested=products, configuration=req.configuration, device=mode,
                      models=canonical["models"], toolchain=toolchain,
                      linkage="static" if kind == "wasm" else kind)
        selection = record.get("selection", {})
        changes = [f"{key}：记录 {selection.get(key)}，请求 {value}" for key, value in wanted.items()
                   if selection.get(key) != value]
        if record.get("host") != req.host or record.get("role") != req.role:
            changes.append(f"平台或库不匹配：{record.get('host')} / {record.get('role')}")
        if changes:
            raise ValueError(f"{path}\n" + "\n".join(changes))


def flat_record(req: BuildRequest) -> bool:
    return (req.package_only and req.linkage == ("shared",)
            and (req.build / "dist-record.json").is_file()
            and not (req.build / "shared/dist-record.json").exists()
            and "wasm" not in req.components)


def check_bundle(sdk: Path, mode: str) -> None:
    prefix = sdk / "shared" if (sdk / "shared/.openocean-build/core.dist.json").is_file() else sdk
    issues = []
    abi = None
    for role in ("core", *BUNDLE_MODELS):
        path = prefix / ".openocean-build" / f"{role}.dist.json"
        if not path.is_file():
            issues.append(f"{role} 缺少安装记录 {path}")
            continue
        data = read_json(path)
        selected = csv(data.get("selection", {}).get("components", ""))
        if data.get("host") != HOST or data.get("provider_abi") != 6:
            issues.append(f"{role} 平台或 provider ABI 不匹配")
        if mode == "matlab":
            required = "runner" if role == "core" else "cli"
            if required not in selected:
                issues.append(f"{role} 缺少 {required}")
        else:
            if "python" not in selected or role != "core" and "fieldcore" not in selected:
                issues.append(f"{role} 缺少 Python wheel 或 FieldCore provider")
            info = data.get("python", {})
            pair = (info.get("implementation"), info.get("platform"))
            if role == "core":
                abi = pair
            if not all(pair) or pair != abi:
                issues.append(f"{role} Python ABI 不匹配：{pair}")
        if role in BUNDLE_MODELS and data.get("selection", {}).get("models") != BUNDLE_MODELS[role]:
            issues.append(f"{role} 需要全部模型：{BUNDLE_MODELS[role]}")
    if issues:
        options = ("Core: --components cpp,runner；五个模型库: --components cpp,cli,fieldcore"
                   if mode == "matlab" else
                   "Core: --components cpp,python；五个模型库: --components cpp,python,fieldcore")
        raise ValueError("配套 SDK 不完整：\n" + "\n".join(issues) + f"\n所需选项（Shared）\n{options}")


def check_sdk(cmake: Path, req: BuildRequest, needs: dict, sdk: Path) -> dict:
    if req.bundle:
        for mode in req.bundle.split("+"):
            check_bundle(sdk, mode)
    variables = dict(SDK_ROOT=str(sdk), SDK_KINDS=needs["sdk_kinds"], SDK_PACKAGES=needs["sdk_packages"],
                     SDK_HOST=req.host, SDK_CONFIG=req.configuration, SDK_CORE_WHEEL=needs["core_wheel"],
                     SDK_RUNTIME="ON" if req.bundle else "OFF")
    args = [str(cmake), *(f"-D{key}={value}" for key, value in variables.items()),
            "-P", str(req.source / "tools/probe_sdk.cmake")]
    return data_lines(probe(args))


def check_python(cmake: Path, msys: Path | None, req: BuildRequest, needs: dict, sdk: dict) -> None:
    mode = needs["python_mode"]
    if mode == "none":
        return
    msvc = isinstance(msys, Msvc)
    if not req.python or not req.python.is_file():
        raise ValueError("该组合需要 Windows x64 CPython。" if msvc else
                         "该组合需要选择 UCRT64 Python。" if msys else "该组合需要可用的本机 Python。")
    variables = dict(PROBE_PYTHON=str(req.python), PROBE_HOST="msvc" if msvc else "ucrt64" if msys else "linux",
                     PROBE_HOST_TAG=req.host, PROBE_UCRT=str(msys / "ucrt64") if msys and not msvc else "/usr",
                     PROBE_ROLE=req.role,
                     PROBE_MODE=mode,
                     PROBE_BINDINGS=needs["bindings"], PROBE_WHEEL_DIR=sdk.get("wheel_dir", ""))
    probe([str(cmake), *(f"-D{key}={value}" for key, value in variables.items()),
           "-P", str(req.source / "tools/run_python_probe.cmake")])


def check_wasm(msys, source, models, node_deps):
    if not node_deps or not node_deps.is_dir():
        raise ValueError("WASM 需要已准备好的 Node 依赖目录。")
    root_arg = 'root=$(/usr/bin/cygpath -u -- "$1")' if msys else 'root=$1'
    script = ('set -e; die() { echo "$*" >&2; exit 2; }; ' + root_arg +
              '; models=$2; node_deps=$3; source "$root/tools/build_host.sh"; oo_wasm_environment')
    shell = [str(msys / "usr/bin/bash.exe"), "--login"] if msys else ["bash"]
    probe([*shell, "-c", script, "openocean-release", source.as_posix(), ",".join(models),
           node_deps.as_posix()], env=UCRT_ENV if msys else None)


def check_build_environment(cmake: Path, msys: Path | None, req: BuildRequest, nodes, caps: dict) -> None:
    if "matlab" in req.bundle and (not req.matlab or not req.matlab.is_file()):
        raise ValueError("完整 .mltbx 需要本机 MATLAB，请选择 matlab.exe。")
    if req.package_only:
        return
    msvc = isinstance(msys, Msvc)
    system_prefix = msys / "ucrt64" if msys and not msvc else (None if msvc else Path("/usr"))
    missing = [name for name in csv(caps.get("required_files", "")) if not (req.source / name).is_file()]
    if caps.get("native") == "ON" and any(node[1] == "native" for node in nodes):
        if msvc:
            msvc_tools(msys)
        elif msys:
            missing.extend(str(system_prefix / "bin" / name) for name in ("gcc.exe", "g++.exe", "ninja.exe")
                           if not (system_prefix / "bin" / name).is_file())
        else:
            missing.extend(name for name in (os.getenv("CC", "gcc"), os.getenv("CXX", "g++"), "ninja")
                           if not shutil.which(name))
    if missing:
        raise ValueError(f"{req.role} 缺少本机构建依赖：\n" + "\n".join(missing))
    if req.cuda:
        from .local_cuda import sdk_query

        sdk_query(req.source, cmake, root=req.cuda)
    for kind, toolchain, _, _ in nodes:
        prefix = req.prefix if kind == "none" else req.prefix / kind
        roots = [str(path) for path in (req.dependencies, prefix, req.sdk,
                                       req.sdk / kind if req.sdk and kind != "none" else None, system_prefix) if path]
        probe([str(cmake), "-DOO_DEPENDENCY_PREFIXES=" + ";".join(roots),
               "-P", str(req.source / "cmake/check-dependencies.cmake")])
        if toolchain == "emscripten":
            check_wasm(msys, req.source, req.models, req.node_deps)


def build_command(msys: Path | None, req: BuildRequest, output: Path) -> list[str]:
    if isinstance(msys, Msvc):
        document = {"installation": str(msys.installation), "request": asdict(req)}
        return application_argv("msvc-product", json.dumps(document, default=str), str(output))
    args = ["--components", ",".join(req.components), "--models", ",".join(req.models),
            "--config", req.configuration, "--jobs", str(req.jobs),
            "--build-dir", req.build.as_posix(), "--prefix", req.prefix.as_posix(),
            "--dist-dir", output.as_posix()]
    if req.linkage != ("none",) and not flat_record(req):
        args += ["--linkage", ",".join(req.linkage)]
    args += ["--package-only" if req.package_only else "--package" if req.package else "--no-package"]
    for mode in req.bundle.split("+") if req.bundle else ():
        args += ["--matlab-mltbx" if mode == "matlab" else "--python-offline"]
    for option, path in (("--sdk-prefix", req.sdk), ("--python", req.python), ("--matlab", req.matlab),
                         ("--cuda-root", req.cuda), ("--offline-deps", req.offline),
                         ("--node-deps-root", req.node_deps), ("--dependency-prefix", req.dependencies)):
        if path:
            args += [option, path.as_posix()]
    if msys:
        return [str(msys / "usr/bin/bash.exe"), "--login", "-c", BASH_ENTRY, "openocean-release",
                req.source.as_posix(), *args]
    return ["bash", "--", str(req.source / "build.sh"), *args]


class MissingSources(ValueError):
    def __init__(self, roles):
        self.roles = tuple(roles)
        super().__init__("缺少构建依赖源码：" + "、".join(PRODUCTS[role] for role in self.roles))


def prepare_request(cmake, msys, req):
    caps = capabilities(cmake, req.source)
    if caps.get("role") != req.role:
        raise ValueError(f"{req.source} 的构建角色为 {caps.get('role')}，当前任务需要 {req.role}。")
    actual, nodes, needs = describe(cmake, req)
    req = replace(req, components=csv(actual["requested"]), models=csv(actual["models"]))
    if "matlab" in req.bundle.split("+") and not req.matlab:
        matlab = os.getenv("OPENOCEAN_MATLAB") or shutil.which("matlab.exe")
        if matlab:
            req = replace(req, matlab=Path(matlab).resolve())
    if not req.python and needs["python_mode"] != "none":
        if isinstance(msys, Msvc):
            interpreters = msvc_python_candidates()
            if len(interpreters) == 1:
                req = replace(req, python=interpreters[0])
        elif msys:
            interpreters = python_candidates(msys, docs=False, sources=(req.source,))
            if len(interpreters) == 1:
                req = replace(req, python=interpreters[0])
        else:
            default = os.getenv("OPENOCEAN_PYTHON") or (None if getattr(sys, "frozen", False) else sys.executable)
            python = shutil.which(default) if default else None
            if python:
                req = replace(req, python=Path(python).absolute())
    if req.package_only:
        check_records(req, nodes, actual)
    return req, nodes, needs, caps


def resolve_sdk(cmake, msys, req, needs, candidates):
    sdk = req.sdk
    if not sdk and req.package_only:
        receipt = req.build / "release-source.json"
        if receipt.is_file() and (recorded := read_json(receipt).get("sdk")):
            sdk = Path(recorded)
    if req.package_only and not req.bundle:
        # The model's recorded runtime paths are sufficient for ordinary packages.
        # Keep the SDK provenance even when CMake drops build-only requirements.
        check_python(cmake, msys, req, needs, {})
        return replace(req, sdk=sdk), False
    if not needs["sdk_kinds"]:
        check_python(cmake, msys, req, needs, {})
        return replace(req, sdk=None), False
    if sdk:
        check_python(cmake, msys, req, needs, check_sdk(cmake, req, needs, sdk))
        return replace(req, sdk=sdk), False
    if not req.package_only:
        check_python(cmake, msys, req, needs, {})
        return req, True
    valid = {}
    failures = []
    for candidate in candidates:
        try:
            info = check_sdk(cmake, req, needs, candidate)
            check_python(cmake, msys, req, needs, info)
            valid.setdefault(info["signature"], candidate)
        except (ValueError, OSError) as error:
            failures.append(f"{candidate}：{error}")
    if len(valid) > 1:
        locations = "\n".join(str(path) for path in valid.values())
        raise ValueError(f"{req.role} 有多个匹配 SDK，请选择 SDK 路径或指定 --sdk-prefix：\n{locations}")
    if valid:
        return replace(req, sdk=next(iter(valid.values()))), False
    detail = "\n".join(failures)
    raise ValueError(f"{req.role} 仅打包需要登记的 FieldCore SDK ({needs['sdk_kinds']})。\n{detail}".strip())


def dependency_components(req, needs):
    modes = req.bundle.split("+")
    packages = csv(needs["sdk_packages"])
    unknown = set(packages).difference(RUNNER_PACKAGES)
    if unknown:
        raise ValueError("Release 无法定位这些 SDK 对应的源码库：" + "、".join(sorted(unknown)))
    models = BUNDLE_MODELS if req.bundle else dict.fromkeys(RUNNER_PACKAGES[name] for name in packages)
    for kind in csv(needs["sdk_kinds"]):
        python = kind == "shared" and ("python" in modes or needs["core_wheel"] == "ON")
        core = {"cpp", "python"} if python else {"cpp"}
        yield kind, "core", core
        for role in models:
            components = {"cpp", "fieldcore"}
            if "matlab" in modes:
                components.add("cli")
            if "python" in modes:
                components.add("python")
            yield kind, role, components
        if "matlab" in modes:
            yield kind, "runner", core | {"runner"}


def same_sdk_build(selected, dependency, pending, selected_nodes, dependency_nodes):
    return (not selected.package_only and not selected.custom_prefix and not selected.bundle
            and not selected.cuda and not selected.sdk
            and (dependency.sdk is None or selected.role in pending)
            and selected.configuration == dependency.configuration and selected.linkage == dependency.linkage
            and selected.models == dependency.models
            and {node[3] for node in selected_nodes} == {node[3] for node in dependency_nodes}
            and selected.dependencies == dependency.dependencies
            and ("python" not in dependency.components or selected.python == dependency.python))


def reuse_windows_build(cmake, req, windows):
    from .local_environment import matching_builds, records_in

    folders = [req.build]
    if not req.custom_build and (windows / "b").is_dir():
        folders.extend(path for path in (windows / "b").iterdir() if path.is_dir())
    canonical, _, _ = describe(cmake, req)
    records = {path: {kind: record for kind, record in records_in(path, req.host).items()
                      if record["role"] == req.role} for path in folders}
    matches = matching_builds(records, csv(canonical["requested"]), csv(canonical["models"]),
                               req.linkage, req.configuration, bool(req.cuda))
    if req.custom_prefix:
        matches = {build: prefix for build, prefix in matches.items() if prefix == req.prefix}
    if len(matches) > 1:
        raise ValueError("存在多个匹配的 Windows 构建，请指定构建目录。\n" + "\n".join(map(str, matches)))
    if not matches:
        return req
    build, prefix = next(iter(matches.items()))
    return replace(req, build=build, prefix=prefix)


def reusable_request(cmake, original, attached, windows):
    from .local_integration import files_present, python_tag
    from .local_snapshot import source_stamp

    canonical, nodes, _ = describe(cmake, original)
    for candidate in (attached, original):
        try:
            req = replace(candidate, package_only=True)
            if candidate is original and windows:
                req = reuse_windows_build(cmake, req, windows)
            receipt = read_json(req.build / "release-source.json")
            if (req.components != ("matlab",) or req.role != "toolbox") and receipt.get("sdk", "") != str(req.sdk or ""):
                continue
            if receipt.get("source") != source_stamp(req.source):
                continue
            check_records(req, nodes, canonical)
            records = [read_json((req.build if kind == "none" or flat_record(req) else req.build / kind)
                                 / "dist-record.json") for kind, *_ in nodes]
            if "python" in req.components:
                tags = {(record["python"]["implementation"], record["python"]["platform"])
                        for record in records if record.get("python")}
                if tags != {python_tag(req.python)}:
                    continue
            if all(files_present(record) for record in records):
                return req
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def reusable_dependency_package(cmake, req, records):
    if req.linkage != ("shared",) or req.custom_build or req.custom_prefix:
        return None
    for path in dict.fromkeys(records):
        record = read_json(Path(path))
        build = Path(record["build"])
        base = build.parent if build.name == "shared" else build
        prefix = Path(record["prefix"])
        receipt = read_json(base / "release-source.json") if (base / "release-source.json").is_file() else {}
        sdk = Path(receipt["sdk"]) if receipt.get("sdk") else None
        candidate = replace(req, build=base, prefix=prefix.parent if prefix.name == "shared" else prefix, sdk=sdk)
        if found := reusable_request(cmake, candidate, candidate, None):
            return found
    return None


def local_plan(msys: Path | None, requests, run: Path, work: Path, sources, *, integrations=None, integration_output=None):
    from .local_integration import assembly_tasks, reusable_dependencies

    cmake = build_cmake(msys)
    windows = managed_work(work, requests[0].host)
    resolved = {}
    selections = {}
    requirements = {}
    pending = {}
    candidates = sdk_candidates(sources.values(), work, requests[0].host) if any(
        req.package_only and req.bundle and not req.sdk for req in requests) else ()
    for req in requests:
        if windows and req.package_only:
            req = reuse_windows_build(cmake, req, windows)
        req, nodes, needs, caps = prepare_request(cmake, msys, req)
        if integrations is not None and not req.package_only and req.role != "toolbox" and windows:
            req = reusable_request(cmake, req, req, windows) or req
        try:
            req, build_sdk = resolve_sdk(cmake, msys, req, needs, candidates)
        except ValueError:
            if not (integrations and req.role == "toolbox" and req.bundle and req.package_only and not req.sdk):
                raise
            build_sdk = True
        check_build_environment(cmake, msys, req, nodes, caps)
        resolved[req.role] = req
        selections[req.role] = nodes
        if build_sdk:
            pending[req.role] = []
            for kind, role, components in dependency_components(req, needs):
                key = (req.configuration, kind, role)
                accumulated, python = requirements.setdefault(key, (set(), None))
                accumulated.update(components)
                if "python" in components and req.python:
                    if python and python != req.python:
                        raise ValueError("同一配置的 Core SDK 和 provider 需要同一个 Python 解释器。")
                    requirements[key] = accumulated, req.python
                pending[req.role].append(key)
    sdk_roots = {}
    for config, _, _ in requirements:
        if config in sdk_roots:
            continue
        profile = [(kind, role, sources.get("core" if role == "runner" else role), tuple(sorted(components)), python)
                   for (cfg, kind, role), (components, python) in sorted(requirements.items()) if cfg == config]
        includes = tuple(sorted(str(resolved[name].dependencies) for name, keys in pending.items()
                                if any(key[0] == config for key in keys)))
        base = windows / "s" if windows else work / "sdk"
        sdk_roots[config] = base / slot(msys, requests[0].host, config, profile, includes)
    dependency_names = {}
    fulfilled = set()
    jobs = []
    reused = {}
    seed = ""
    if integrations and (toolbox := resolved.get("toolbox")) and toolbox.bundle and pending.get("toolbox"):
        keys = pending["toolbox"]
        required = {key: requirements[key] for key in keys}
        reused = reusable_dependencies(msys, toolbox, sources, work, required)
        if toolbox.package_only and set(required) - reused.keys():
            missing = dict.fromkeys(key[2] for key in required if key not in reused)
            raise ValueError("仅打包缺少匹配的集成构件：" + "、".join(missing))
        if reused:
            config = toolbox.configuration
            records = tuple(dict.fromkeys(reused.values()))
            roots = {Path(path).parent.parent for path in records}
            if len(roots) == 1 and not {key for key in requirements if key[0] == config} - reused.keys():
                installed = next(iter(roots))
                sdk_roots[config] = installed.parent if installed.name == "shared" else installed
            else:
                prefix = sdk_roots[config].with_name(slot("integration", run, config))
                sdk_roots[config] = prefix
                seed = "reuse-toolbox-sdk"
                jobs.append(dict(name=seed, kind="sdk-stage", cwd=str(toolbox.source), host=toolbox.host,
                                 output=str(run / seed), prefix=str(prefix), records=list(records),
                                 build_lock=str(windows / ".lock")))
                dependency_names.update(dict.fromkeys(reused, seed))
    source_roles = dict.fromkeys("core" if role == "runner" else role
                                 for config, kind, role in requirements if (config, kind, role) not in reused)
    if missing := [role for role in source_roles if not sources.get(role)]:
        raise MissingSources(missing)

    def attach_paths(req, nodes):
        if not windows or req.package_only or req.custom_build and req.custom_prefix:
            return req
        key = slot(msys, req.source, req.role, req.models, tuple(nodes), req.configuration, req.bundle, req.python, req.sdk,
                   req.cuda, req.dependencies, req.node_deps, req.build if req.custom_build else "",
                   req.prefix if req.custom_prefix else "")
        return replace(req, build=req.build if req.custom_build else windows / "b" / key,
                       prefix=req.prefix if req.custom_prefix else windows / "i" / key)

    def stage(key):
        return {"core": 0, "runner": 2}.get(key[2], 1)

    for key in sorted(requirements, key=stage):
        if key in reused:
            continue
        config, kind, role = key
        components, python = requirements[key]
        source_role = "core" if role == "runner" else role
        if role == "runner":
            base_components, base_python = requirements[config, kind, "core"]
            components = components | base_components
            python = python or base_python
        consumer = next(resolved[name] for name, keys in pending.items() if key in keys)
        prefix = sdk_roots[config]
        dependency_build = (windows / "d" / slot(prefix, kind, role) if windows
                            else work / "build-dependencies" / prefix.name / role)
        req = BuildRequest(source_role, sources[source_role], tuple(sorted(components)),
                           csv(BUNDLE_MODELS.get(role, "none")), (kind,),
                           dependency_build, prefix,
                           configuration=config, jobs=consumer.jobs, package=False,
                           sdk=prefix if role != "core" else None, python=python,
                           dependencies=consumer.dependencies, host=consumer.host)
        req, nodes, needs, caps = prepare_request(cmake, msys, req)
        check_build_environment(cmake, msys, req, nodes, caps)
        check_python(cmake, msys, req, needs, {})
        selected = resolved.get(source_role)
        if (selected and source_role not in fulfilled
                and same_sdk_build(selected, req, pending, selections[source_role], nodes)):
            req = replace(attach_paths(selected, selections[source_role]), prefix=prefix, sdk=req.sdk)
            fulfilled.add(source_role)
            name = source_role
        else:
            name = f"sdk-{config}-{kind}-{role}"
        task = build_task(msys, req, run, name, windows)
        task["requires"] = list(dict.fromkeys(
            dependency_names[previous] for previous in dependency_names
            if previous[:2] == key[:2] and stage(previous) < stage(key)
            and (role == "runner" or previous[2] == "core")))
        if seed and config == toolbox.configuration and kind == "shared" and seed not in task["requires"]:
            task["requires"].insert(0, seed)
        dependency_names[key] = name
        jobs.append(task)

    for req in resolved.values():
        if req.role in fulfilled:
            continue
        keys = pending.get(req.role, ())
        if keys:
            req = replace(req, sdk=sdk_roots[req.configuration])
        required = list(dict.fromkeys(dependency_names[key] for key in keys if key in dependency_names))
        if integrations and req.role == "toolbox":
            if not req.package_only:
                attached = attach_paths(req, selections[req.role])
                existing = reusable_request(cmake, req, attached, windows)
                if existing:
                    req = existing
                else:
                    req = attached
                    prepare = build_task(msys, replace(req, package=False, bundle=""), run, "toolbox-interface", windows)
                    prepare["requires"] = required
                    jobs.append(prepare)
                    required = [prepare["name"]]
            assembly = assembly_tasks(msys, req, integration_output, "toolbox", windows, integrations, required)
            for task in assembly:
                task["reused_records"] = sorted(set(reused.values()))
            jobs.extend(assembly)
            continue
        attached = attach_paths(req, selections[req.role])
        if integrations is not None and not req.package_only:
            records = (path for (cfg, _, role), path in reused.items()
                       if cfg == req.configuration and (role == req.role or role == "runner" and req.role == "core"))
            attached = (reusable_dependency_package(cmake, req, records)
                        or reusable_request(cmake, req, attached, windows) or attached)
        task = build_task(msys, attached, run, req.role, windows)
        task["requires"] = required
        jobs.append(task)
    return jobs


def build_task(msys: Path | None, req: BuildRequest, run: Path, name: str, windows=None) -> dict:
    output = run / name
    staging = package_stage(output, windows.parent.parent) if windows and req.package else output
    task = dict(name=name, role=req.role, kind="package" if req.package else "sdk", cwd=str(req.source), host=req.host,
                output=str(output), build=str(req.build), prefix=str(req.prefix), sdk=str(req.sdk) if req.sdk else "",
                package_docs=req.package_docs, package_only=req.package_only,
                selection=dict(components=req.components, models=req.models, linkage=req.linkage, bundle=req.bundle),
                command=build_command(msys, req, staging), env=UCRT_ENV if msys and not isinstance(msys, Msvc) else {})
    if req.package:
        sdk_views = []
        for linkage in ("static", "shared"):
            if linkage not in req.linkage:
                continue
            if req.package_only:
                folder = req.build if flat_record(req) else req.build / linkage
                if "sdk_c_files" not in read_json(folder / "dist-record.json"):
                    continue
            sdk_views.append(linkage)
        task["selection"]["sdk_views"] = sdk_views
    if windows:
        task["build_lock"] = str(windows / ".lock")
    if staging != output:
        task["staging_output"] = str(staging)
    return task


def docs_task(workspace: Path, figures, python: Path, run: Path, doxygen=None) -> dict:
    missing = [repo for repo in PRODUCTS.values() if not (workspace / repo / "docs/api-index.json").is_file()]
    if missing:
        raise ValueError("文档工作区缺少接口清单：" + "、".join(missing))
    output = run / "documentation"
    doxygen = require_doxygen(doxygen)
    command, cwd = documentation_command(workspace, figures, output, output / ".site-stage", python)
    return dict(name="documentation", kind="docs", cwd=str(cwd), output=str(output), command=command, env={},
                path_prepend=[str(doxygen.parent)])


def release_doc_sources(tasks):
    roles = {"toolbox"}
    for task in tasks:
        role, selected = task["role"], task["selection"]
        roles.add(role)
        if selected["bundle"]:
            roles.update(("core", *BUNDLE_MODELS))
        if "fieldcore" in selected["components"] or role == "toolbox":
            roles.add("core")
    return [role for role in PRODUCTS if role in roles]


def release_docs_task(products, repositories, figures, python, run, work, only):
    toolbox = repositories["toolbox"]
    generator = toolbox / "tools/generate_toolbox_docs.py"
    if not generator.is_file() or not (toolbox / "tools/release_doc_scope.py").is_file():
        raise ValueError(f"当前 Toolbox 源码缺少按需文档生成器：{toolbox}")
    if not python or not python.is_file():
        raise ValueError("生成或复用分发文档需要有效的本机 Python 路径。")
    if figures and not only and not (figures / "manifest.json").is_file():
        raise ValueError(f"图件目录缺少 manifest.json：{figures}")
    output = run / "docs"
    selection = run / "documentation-scope.json"
    args = [str(python), "-B", "-X", "utf8", str(generator), "--api-site",
            "--release-scope", str(selection), "--output", str(output / ".site-stage"),
            "--dist", str(run), "--release-cache", str(work / "documentation-cache")]
    if figures:
        args.extend(("--figures-dir", str(figures)))
    if only:
        args.append("--reuse-release-docs")
    return dict(name="documentation", kind="release-docs", cwd=str(toolbox), output=str(output),
                env={}, command=args, products=[task["name"] for task in products],
                repositories={role: str(source) for role, source in repositories.items()},
                figures=str(figures) if figures else "", scope=str(selection))


def distribution_plan(msys, requests, run, work, sources, *, doc_python=None, figures=None):
    tasks = local_plan(msys, requests, run, work, sources)
    products = [task for task in tasks if task.get("package_docs") and task["kind"] == "package"]
    if products:
        roles = release_doc_sources(products)
        missing = [role for role in roles if role not in sources]
        if missing:
            raise MissingSources(missing)
        tasks.append(release_docs_task(products, {role: sources[role] for role in roles}, figures,
                                      doc_python, run, work, all(task["package_only"] for task in products)))
    return tasks


def published_doc_product(task):
    """Use the published manifest, including per-linkage selections, as the document scope."""
    manifests = list(fs_path(Path(task["output"])).glob(f"{task.get('host', HOST)}/*/manifest.json"))
    if len(manifests) != 1:
        raise ValueError(f"{task['role']} 缺少唯一的分发清单：{task['output']}")
    published = read_json(manifests[0])
    selections = [record["selection"] for record in published["builds"]]
    if not selections or any(build["role"] != task["role"] for build in selections):
        raise ValueError(f"分发清单与构建产品不匹配：{manifests[0]}")
    package_paths = [row["path"] for row in published["packages"]]
    bundle = "+".join(mode for mode, present in (
        ("matlab", any(path.endswith(".mltbx") for path in package_paths)),
        ("python", any("python-offline/" in path for path in package_paths)),
    ) if present)
    return dict(role=task["role"], components=csv(published["requested"]), models=csv(published["models"]),
                linkage=tuple(dict.fromkeys(build["linkage"] for build in selections if build["toolchain"] == "native")),
                devices=tuple(dict.fromkeys(build["device"] for build in selections)), bundle=bundle)


def published_doc_products(task):
    from .local_distribution import artifact_products, describe_artifact
    manifests = list(fs_path(Path(task["output"])).glob(f"{task.get('host', HOST)}/*/manifest.json"))
    if len(manifests) != 1:
        raise ValueError(f"{task['role']} 缺少唯一的分发清单：{task['output']}")
    document = read_json(manifests[0])
    rows = []
    for item in document["packages"]:
        rows.append({**describe_artifact(item["path"], {**document, "role": task["role"]}),
                     **{key: value for key, value in item.items() if key not in ("path", "size")}})
    return artifact_products(rows)


def listed_artifacts(output: Path, host=HOST) -> list[Path]:
    physical = fs_path(fs_path(output).resolve())
    manifests = sorted(physical.glob(f"{host}/*/manifest.json"))
    manifests.extend(sorted(physical.glob("docs/*/*/manifest.json")))
    listed = []
    for manifest in manifests:
        data = read_json(manifest)
        names = ([entry["path"] for entry in data["packages"]] if "packages" in data
                 else [data["site"], data["archive"]])
        for name in names:
            if PurePosixPath(name).is_absolute() or PureWindowsPath(name).drive or "\\" in name:
                raise ValueError(f"产物路径无效：{name}")
            path = fs_path((manifest.parent / name).resolve())
            if (not path.is_relative_to(fs_path(manifest.parent.resolve()))
                    or not path.is_relative_to(physical) or not path.is_file()):
                raise ValueError(f"已登记产物不存在或超出输出目录：{path}")
            listed.append(output / path.relative_to(physical))
    return list(dict.fromkeys(listed))


def save_json(path: Path, data) -> None:
    path = fs_path(path)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)
