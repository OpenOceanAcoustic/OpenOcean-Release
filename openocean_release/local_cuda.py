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


def managed_sdk(work):
    base = short_root() / "cuda" if os.name == "nt" else work / "cuda-dev"
    return base / CUDA_VERSION


def sdk_query(source, cmake, *, root=None, search=None):
    from .local_build import probe

    script = source / "tools/cuda/sdk.cmake"
    if not script.is_file():
        raise ValueError(f"PE 源码缺少 CUDA Toolkit 探测入口：{script}")
    arguments = [str(cmake)]
    if root:
        arguments.append(f"-DOO_CUDA_ROOT={Path(root).expanduser().as_posix()}")
    if search:
        arguments.append(f"-DOO_CUDA_SEARCH={Path(search).as_posix()}")
    return json.loads(probe([*arguments, "-P", str(script)], timeout=20))


def cuda_candidates(source, work, cmake):
    managed = managed_sdk(work) / "nvidia"
    return sdk_query(source, cmake, search=managed if managed.is_dir() else None)


def resolve_cuda(source, work, cmake, root=None):
    root = root or os.getenv("OPENOCEAN_CUDA_ROOT")
    if root:
        return sdk_query(source, cmake, root=root)
    candidates = cuda_candidates(source, work, cmake)
    if not candidates:
        raise ValueError("未找到 CUDA 开发文件（cuda.h、NVRTC 和 builtins）。"
                         "请安装 NVIDIA CUDA Toolkit，或在 Release 中准备 CUDA 开发依赖。")
    return candidates[0]


def prepare_cuda(source, work, cmake):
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
            return sdk_query(source, cmake, root=destination / "nvidia")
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
            sdk_query(source, cmake, root=root)
            # Keep the wheel metadata and licenses next to the files they cover.
            install.rename(destination)
        return sdk_query(source, cmake, root=destination / "nvidia")
