"""Discover and prepare the CUDA development files used to build PE's PTX."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from .local_windows import short_root


CUDA_VERSION = "12.6"
CUDA_PACKAGES = ("nvidia-cuda-runtime-cu12==12.6.77", "nvidia-cuda-nvrtc-cu12==12.6.85")
CUDA_INSTALL_TIMEOUT = 1200
NVRTC_PROBE = """
import ctypes as ct, os, sys
from pathlib import Path

builtins, library = sys.argv[1:]
if os.name == "nt":
    directory = os.add_dll_directory(str(Path(library).parent))
    ct.WinDLL(builtins)
    compiler = ct.WinDLL(library)
else:
    ct.CDLL(builtins)
    compiler = ct.CDLL(library)
major, minor = ct.c_int(), ct.c_int()
if compiler.nvrtcVersion(ct.byref(major), ct.byref(minor)):
    raise RuntimeError("nvrtcVersion failed")
print(f"{major.value}.{minor.value}")
"""


def managed_sdk(work):
    base = short_root() / "cuda" if os.name == "nt" else work / "cuda-dev"
    return base / CUDA_VERSION


def sdk_query(source, python, arguments):
    from .local_build import probe, python_candidates

    script = source / "tools/cuda/sdk.py"
    if not script.is_file():
        raise ValueError(f"PE 源码缺少 CUDA 工具：{script}")
    interpreters = python_candidates(None, docs=True) if not python else [python]
    if not interpreters:
        raise ValueError("检查 CUDA 开发文件需要可用的 Python。")
    return json.loads(probe([str(interpreters[0]), "-I", "-B", str(script), *arguments], timeout=20))


def cuda_candidates(source, work, python=None):
    managed = managed_sdk(work) / "nvidia"
    # sdk.py searches the NVIDIA installation and explicit environment settings.
    # Pass only the managed installation as an additional automatic location.
    extra = ["--search", str(managed)] if managed.is_dir() else []
    return sdk_query(source, python, extra)


def resolve_cuda(source, work, root=None, python=None):
    root = root or os.getenv("OPENOCEAN_CUDA_ROOT")
    if root:
        return sdk_query(source, python, ["--root", str(root)])
    candidates = cuda_candidates(source, work, python)
    if not candidates:
        raise ValueError("未找到 CUDA 开发文件（cuda.h、NVRTC 和 builtins）。"
                         "请安装 NVIDIA CUDA Toolkit，或在 Release 中准备 CUDA 开发依赖。")
    # The PE resolver lists Toolkit installations before the additional managed root.
    return candidates[0]


def verify_nvrtc(sdk, python):
    from .local_build import probe

    if not python or not python.is_file():
        raise ValueError("从 CUDA 源码生成 PTX 需要当前构建工具链的 Python 解释器。")
    try:
        version = probe([str(python), "-I", "-B", "-c", NVRTC_PROBE,
                         sdk["builtins"], sdk["library"]], timeout=20).strip()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f"无法加载 NVRTC 或 builtins（{sdk['root']}）：{error}") from error
    if version != sdk["version"]:
        raise ValueError(f"CUDA 头文件版本 {sdk['version']} 与 NVRTC {version} 不匹配：{sdk['root']}")
    return version


def prepare_cuda(source, work):
    """Install NVIDIA's matched components in a private directory after approval."""
    from .local_build import external_options, msvc_python_candidates, probe
    from .local_runner import execution_lock

    candidates = msvc_python_candidates() if os.name == "nt" else [Path(sys.executable)]
    if not candidates:
        raise ValueError("安装 CUDA 开发组件需要 Windows x64 CPython（与 UCRT64 Python 分开）。")
    bootstrap = candidates[0]
    destination = managed_sdk(work)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with execution_lock(destination.parent / ".lock", "另一个 Release 进程正在准备 CUDA 开发组件。"):
        if destination.exists():
            sdk = sdk_query(source, bootstrap, ["--root", str(destination / "nvidia")])
            verify_nvrtc(sdk, bootstrap)
            return sdk
        with tempfile.TemporaryDirectory(prefix=".cuda-", dir=destination.parent) as folder:
            stage = Path(folder)
            environment = stage / "venv"
            probe([str(bootstrap), "-I", "-B", "-m", "venv", str(environment)], timeout=90)
            python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            install = stage / "development"
            command = [str(python), "-I", "-B", "-m", "pip", "--isolated", "install", "--no-cache-dir",
                       "--disable-pip-version-check", "--no-input", "--no-deps", "--only-binary=:all:",
                       "--index-url", "https://pypi.org/simple", "--target", str(install), *CUDA_PACKAGES]
            try:
                subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=CUDA_INSTALL_TIMEOUT, check=True,
                               **external_options({"PIP_CONFIG_FILE": os.devnull}))
            except subprocess.CalledProcessError as error:
                output = error.stdout.decode("utf-8", errors="replace").strip()
                raise ValueError(f"NVIDIA CUDA {CUDA_VERSION} 开发组件安装失败：\n{output}") from error
            except subprocess.TimeoutExpired as error:
                raise ValueError("下载 NVIDIA CUDA 开发组件超时。请检查到 PyPI 的网络后重试。") from error
            root = install / "nvidia"
            sdk = sdk_query(source, bootstrap, ["--root", str(root)])
            verify_nvrtc(sdk, bootstrap)
            # Keep the wheel metadata and licenses next to the files they cover.
            install.rename(destination)
        return sdk_query(source, bootstrap, ["--root", str(destination / "nvidia")])
