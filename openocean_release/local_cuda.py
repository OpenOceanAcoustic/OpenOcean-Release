"""Discover CUDA toolkits through each product's build rules."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from .local_windows import short_root


SDK_PROBE = "tools/cuda/sdk.cmake"
CUDA_VERSION = "12.6"
CUDA_PACKAGES = ("nvidia-cuda-runtime-cu12==12.6.77", "nvidia-cuda-nvrtc-cu12==12.6.85")
CUDA_INSTALL_TIMEOUT = 1200


def managed_sdk(work):
    base = short_root() / "cuda" if os.name == "nt" else work / "cuda-dev"
    return base / CUDA_VERSION


def sdk_query(source, cmake, *, root=None, search=None):
    from .local_build import probe

    script = source / SDK_PROBE
    if not script.is_file():
        raise ValueError(f"CUDA 构建缺少 Toolkit 探测入口：{script}")
    arguments = [str(cmake)]
    if root:
        arguments.append(f"-DOO_CUDA_ROOT={Path(root).expanduser().as_posix()}")
    if search:
        arguments.append(f"-DOO_CUDA_SEARCH={Path(search).as_posix()}")
    result = json.loads(probe([*arguments, "-P", str(script)], timeout=20))
    rows = [result] if root else result
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not all(isinstance(row.get(key), str) and row[key]
                                             for key in ("root", "version"))
        for row in rows
    ):
        raise ValueError(f"CUDA Toolkit 探测返回无效的目录或版本：{script}")
    return result


def cuda_candidates(source, work, cmake, root=None):
    root = root or os.getenv("OPENOCEAN_CUDA_ROOT")
    if root:
        return [sdk_query(source, cmake, root=root)]
    managed = managed_sdk(work) / "nvidia"
    candidates = sdk_query(source, cmake, search=managed if managed.is_dir() else None)
    if not candidates:
        raise ValueError(f"未找到与 {source.name} 的构建规则匹配的 CUDA Toolkit。"
                         "请安装所需 Toolkit 或指定开发目录。")
    return candidates


def resolve_cuda(source, work, cmake, root=None):
    return cuda_candidates(source, work, cmake, root)[0]


def prepare_cuda(sources, work, cmake):
    """Install NVIDIA's matched components in a private directory after approval."""
    from .local_build import external_options, msvc_python_candidates, probe
    from .local_runner import execution_lock

    candidates = msvc_python_candidates() if os.name == "nt" else [Path(sys.executable)]
    if not candidates:
        raise ValueError("安装 CUDA 开发组件需要 Windows x64 CPython（与 UCRT64 Python 分开）。")
    bootstrap = candidates[0]
    def compatible_sdk(root):
        errors = []
        for source in sources:
            try:
                return sdk_query(source, cmake, root=root)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                errors.append(f"{source.name}：{error}")
        raise ValueError("CUDA 开发组件与已选源码的探测规则不匹配。\n" + "\n".join(errors))

    destination = managed_sdk(work)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with execution_lock(destination.parent / ".lock", "另一个 Release 进程正在准备 CUDA 开发组件。"):
        if destination.exists():
            return compatible_sdk(destination / "nvidia")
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
            compatible_sdk(install / "nvidia")
            # Keep the wheel metadata and licenses next to the files they cover.
            install.rename(destination)
        return compatible_sdk(destination / "nvidia")
