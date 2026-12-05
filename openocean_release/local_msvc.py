"""MSVC adapter for the Field CMake build and recorded packaging entry points."""

from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import shutil
import subprocess


HOST_MSVC = "windows-x86_64-msvc"


@dataclass(frozen=True)
class Msvc:
    installation: Path


def installations():
    if os.name != "nt":
        return []
    from .local_build import probe

    installer = Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft Visual Studio/Installer"
    vswhere = shutil.which("vswhere.exe") or installer / "vswhere.exe"
    if not Path(vswhere).is_file():
        return []
    try:
        paths = probe([str(vswhere), "-utf8", "-products", "*", "-requires",
                       "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                       "-property", "installationPath"], timeout=15)
    except (ValueError, OSError, subprocess.SubprocessError):
        return []
    return [Path(line) for line in paths.splitlines() if line.strip()]


@lru_cache(maxsize=8)
def tools(toolchain):
    from .local_build import external_options

    setup = toolchain.installation / "Common7/Tools/VsDevCmd.bat"
    if not setup.is_file() or any(char in str(setup) for char in '"%\r\n'):
        raise ValueError(f"缺少有效的 Visual Studio 开发环境：{setup}")
    options = external_options()
    env = options["env"]
    for key in ("MSYSTEM", "MINGW_PREFIX", "CC", "CXX", "VSCMD_VER", "VSINSTALLDIR"):
        env.pop(key, None)
    command = f'call "{setup}" -no_logo -arch=x64 -host_arch=x64 >nul && set'
    # cmd /u produces UTF-16 for its internal set command, including paths.
    cmd = os.environ.get("ComSpec", "cmd.exe")
    result = subprocess.run(f'"{cmd}" /d /u /s /c "{command}"', executable=cmd,
                            capture_output=True, timeout=30, **options)
    if result.returncode:
        raise ValueError(f"无法初始化 Visual Studio x64：{result.stderr.decode('utf-16-le', errors='replace').strip()}")
    output = result.stdout
    env = dict(line.split("=", 1) for line in output.decode("utf-16-le").splitlines()
               if "=" in line and not line.startswith("="))
    search = next((value for key, value in env.items() if key.upper() == "PATH"), "")
    bundled = toolchain.installation / "Common7/IDE/CommonExtensions/Microsoft/CMake"
    cmake = bundled / "CMake/bin/cmake.exe"
    ninja = bundled / "Ninja/ninja.exe"
    needed = {"cl": shutil.which("cl.exe", path=search),
              "link": shutil.which("link.exe", path=search),
              "rc": shutil.which("rc.exe", path=search),
              "dumpbin": shutil.which("dumpbin.exe", path=search),
              "cmake": cmake if cmake.is_file() else shutil.which("cmake.exe", path=search),
              "ninja": ninja if ninja.is_file() else shutil.which("ninja.exe", path=search)}
    missing = [name for name, path in needed.items() if not path]
    if missing:
        raise ValueError("MSVC x64 缺少构建工具：" + "、".join(missing))
    redist = Path(next((value for key, value in env.items() if key.upper() == "VCTOOLSREDISTDIR"), ""))
    crt = next((path for path in sorted((redist / "x64").glob("Microsoft.VC*.CRT"))
                if (path / "vcruntime140.dll").is_file()), None)
    return {key: Path(path) for key, path in needed.items()}, env, crt


def compile_product(document, output):
    from .local_build import (BuildRequest, capabilities, describe, flat_record, query, data_lines,
                              external_options)

    fields = ("source", "build", "prefix", "sdk", "python", "matlab", "cuda", "offline", "node_deps", "dependencies")
    values = document["request"]
    for key in fields:
        if values.get(key):
            values[key] = Path(values[key])
    req = BuildRequest(**values)
    toolchain = Msvc(Path(document["installation"]))
    available, environment, crt = tools(toolchain)
    cmake = available["cmake"]
    caps, (selection, nodes, _) = capabilities(cmake, req.source), describe(cmake, req)
    sdk_root = req.sdk or req.prefix
    record_paths = []
    options = external_options()
    options["env"] = environment

    def run(command):
        subprocess.run([str(arg) for arg in command], cwd=req.source, stdin=subprocess.DEVNULL,
                       check=True, **options)

    for kind, system, products, _ in nodes:
        if system != "native":
            raise ValueError("MSVC 入口仅处理原生产物。")
        flat = kind == "none" or flat_record(req)
        build, prefix = (req.build, req.prefix) if flat else (req.build / kind, req.prefix / kind)
        sdk = sdk_root if kind == "none" or req.custom_prefix and not (sdk_root / kind).is_dir() else sdk_root / kind
        if (sdk_root / "lib/cmake/OpenOceanFieldCore/OpenOceanFieldCoreConfig.cmake").is_file():
            sdk = sdk_root
        record_paths.append(str(build / "dist-record.json"))
        if req.package_only:
            continue
        node = data_lines(query(cmake, req.source, "resolve", {
            "OO_REQUEST_COMPONENTS": products, "OO_REQUEST_MODELS": selection["models"],
            "OO_REQUEST_LINKAGE": kind, "OO_REQUEST_CUDA": "ON" if req.cuda else "OFF"}))
        linkage = node["linkage"]
        variables = dict(ROOT=toolchain.installation.as_posix(), BUILD=build.as_posix(), PREFIX=prefix.as_posix(),
                         ROLE=req.role, COMPONENTS=node["components"], MODELS=selection["models"],
                         REQUESTED=products, HOST="msvc", TOOLCHAIN="native", CONFIGURATION=req.configuration,
                         CC=available["cl"].as_posix(), CXX=available["cl"].as_posix(),
                         NINJA=available["ninja"].as_posix(), DEVICE=node["device"], NATIVE=caps["native"],
                         PYTHON_MODE=node["python_mode"], EXPLICIT="ON", LINKAGE=linkage,
                         OWNER_PATH=caps["owner_path"])
        prepare = req.source / "tools/ucrt_prepare.cmake"
        opts = [f"-DUCRT_{key}={value}" for key, value in variables.items()]
        run([cmake, *opts, "-P", prepare])
        if node["python_mode"] != "none":
            run([req.python, "-I", "-B", req.source / "tools/ucrt_build.py", "prepare",
                 "--build", build, "--prefix", prefix, "--role", req.role,
                 "--mode", node["python_mode"], "--bindings", node["bindings"], "--models", selection["models"]])
        roots = ";".join(path.as_posix() for path in (req.dependencies, prefix, sdk, sdk_root) if path)
        args = [f"-DCMAKE_PREFIX_PATH={roots}", f"-DCMAKE_BUILD_TYPE={req.configuration}",
                f"-DCMAKE_INSTALL_PREFIX={prefix.as_posix()}", "-DBUILD_TESTING=OFF",
                "-DOPENOCEAN_FIELD_BUILD_DIST=OFF", "-DOPENOCEAN_CONTRACTS=OFF",
                "-DCMAKE_FIND_USE_PACKAGE_REGISTRY=OFF", "-DCMAKE_FIND_USE_SYSTEM_PACKAGE_REGISTRY=OFF",
                f"-DOPENOCEAN_COMPONENTS={products}", f"-DOPENOCEAN_MODELS={selection['models']}",
                f"-DOPENOCEAN_LIBRARY_TYPE={linkage.upper()}", "-DOPENOCEAN_PYTHON_INSTALL_DIR=Lib/site-packages",
                f"-DOPENOCEAN_ENABLE_CUDA={'ON' if req.cuda else 'OFF'}"]
        if req.cuda:
            args += [f"-DOPENOCEAN_CUDA_ROOT={req.cuda.as_posix()}"]
        if node.get("has_fieldcore") == "ON":
            args += [f"-DOpenOceanFieldCore_DIR={(sdk / 'lib/cmake/OpenOceanFieldCore').as_posix()}"]
            if node.get("has_python") == "ON":
                args += [f"-DOPENOCEAN_FIELDCORE_PYTHON_WHEEL_DIR={(sdk / 'wheels/core').as_posix()}"]
        run([cmake, "-S", req.source, "-B", build, "-G", "Ninja", "-C", build / "ucrt-initial.cmake", *args])
        run([cmake, "--build", build, "--parallel", req.jobs])
        run([cmake, "--install", build])
        run([cmake, *opts, "-DUCRT_ACTION=publish", "-P", prepare])
        run([cmake, "-DOO_ACTION=record", f"-DOO_BUILD={build.as_posix()}",
             f"-DOO_SOURCE={req.source.as_posix()}", f"-DOO_INSTALL_ROOT={prefix.as_posix()}",
             f"-DOO_SDK_PREFIX={sdk.as_posix()}", f"-DOO_HOST={HOST_MSVC}",
             f"-DOO_COMPILER_RUNTIME={crt.as_posix() if crt else ''}",
             f"-DOO_PYTHON={req.python.as_posix() if req.python else ''}",
             "-P", req.source / "tools/dist.cmake"])
        if req.role == "core" and node.get("has_python") == "ON":
            run([req.python, "-I", "-B", req.source / "tools/dist_wheel.py",
                 "--record", build / "dist-record.json", "--output", prefix / "wheels/core"])
    if req.package:
        run([cmake, "-DOO_ACTION=package", f"-DOO_SOURCE={req.source.as_posix()}",
             "-DOO_RECORDS=" + ";".join(Path(path).as_posix() for path in record_paths),
             f"-DOO_OUTPUT={output.as_posix()}", f"-DOO_REQUESTED={selection['requested']}",
             f"-DOO_SELECTED_MODELS={selection['models']}", f"-DOO_HOST={HOST_MSVC}",
             f"-DOO_DEVICE={'cuda' if req.cuda else 'cpu'}", f"-DOO_CONFIGURATION={req.configuration}",
             f"-DOO_PYTHON={req.python.as_posix() if req.python else ''}", "-P", req.source / "tools/dist.cmake"])
    return 0
