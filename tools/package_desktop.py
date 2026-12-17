"""Assemble the Windows x64 portable desktop distribution."""

import argparse
from importlib.metadata import distribution
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from datetime import datetime, timezone
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
NAME = "OpenOcean-Release"


def copy_licenses(destination):
    for name in ("PySide6-Essentials", "shiboken6", "PyInstaller", "PySide6-Fluent-Widgets",
                 "PySideSix-Frameless-Window", "darkdetect", "pywin32"):
        package = distribution(name)
        files = [file for file in package.files
                 if "licenses" in file.parts or file.name.lower().startswith(("license", "copying"))]
        if not files:
            raise RuntimeError(f"No license files found for {name}")
        for file in files:
            source = Path(package.locate_file(file))
            if source.is_file():
                parts = file.parts
                relative = Path(*parts[parts.index("licenses")+1:]) if "licenses" in parts else Path(file.name)
                target = destination / name / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
    license_file = Path(sys.base_prefix) / "LICENSE.txt"
    if not license_file.is_file():
        raise RuntimeError(f"Cannot locate the CPython license: {license_file}")
    shutil.copy2(license_file, destination / "CPython-LICENSE.txt")


def main():
    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument("--output", type=Path, default=ROOT / "dist/desktop")
    options = arguments.parse_args()
    if sysconfig.get_platform() != "win-amd64":
        arguments.error("Use an official Windows x64 CPython virtual environment for the desktop build.")
    version = (ROOT / "VERSION").read_text(encoding="ascii").strip()
    if len(version.split(".")) != 3 or not all(part.isdigit() for part in version.split(".")):
        raise ValueError("Expected major.minor.patch in VERSION")
    output = options.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    filename = f"{NAME}-{version}-win-x64.zip"
    environment = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
    environment["PYTHONNOUSERSITE"] = "1"
    with tempfile.TemporaryDirectory(prefix=".desktop-", dir=output) as staging:
        folder = Path(staging)
        hook = folder / "release_build.py"
        stamp = (version, f"built {datetime.now(timezone.utc):%Y-%m-%d} UTC")
        hook.write_text(f"import sys\nsys._openocean_release_build = {stamp!r}\n", encoding="ascii")
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--noupx", "--onedir",
                        "--runtime-hook", str(hook), "--windowed", "--name", NAME, "--distpath", str(folder / "dist"),
                        "--workpath", str(folder / "work"), "--specpath", str(folder / "spec"),
                        "--paths", str(ROOT), str(ROOT / "tools/desktop_entry.py")], cwd=ROOT,
                       env=environment, check=True)
        app = folder / "dist" / NAME
        if not (app / (NAME + ".exe")).is_file() or not list(app.rglob("qwindows.dll")):
            raise RuntimeError("Portable application or Qt Windows platform plugin is missing.")
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--noupx", "--onefile",
                        "--console", "--name", "openocean-inspect", "--distpath", str(app),
                        "--add-data", f"{ROOT / 'VERSION'}{os.pathsep}.",
                        "--workpath", str(folder / "work"), "--specpath", str(folder / "spec"),
                        str(ROOT / "openocean_release/inspect_binary.py")],
                       cwd=ROOT, env=environment, check=True)
        worker_source = app / "server-source"
        (worker_source / "openocean_release").mkdir(parents=True)
        shutil.copy2(ROOT / "main.py", worker_source / "main.py")
        shutil.copy2(ROOT / "VERSION", worker_source / "VERSION")
        for path in (ROOT / "openocean_release").glob("*.py"):
            shutil.copy2(path, worker_source / "openocean_release" / path.name)
        copy_licenses(app / "licenses")
        (app / "快速开始.txt").write_text(
            "OpenOcean Release\n\n"
            "解压整个 ZIP，双击 OpenOcean-Release.exe。\n"
            "1. 打开「创建交付」，选择「从源码构建」或「复用已有基础包」。\n"
            "2. 从源码构建时，选择主机，在「库与模型」选择原生产物，在「Toolbox 集成打包」选择 MATLAB 或 Python 产物。\n"
            "3. 两类任务可以一键执行。构建完成后，在交付预览审阅实际文件，再选择是否生成交付包。\n"
            "Python：依赖按选中的产物检查，确认后创建独立环境并用 pip 安装。\n"
            "Linux 主机支持 SSH 别名、地址和本机 WSL 发行版。SSH 断线可打开原 plan.json 重连。\n"
            "任务中心提供执行预览、终端日志、过程日志和分发产物。\n"
            "源码：在「选择主机」打开「本机源码与分支」，设置库路径或克隆缺失的库。\n"
            "路径：展开当前主机的「显示路径与依赖」。\n"
            "仅打包：自动匹配已有 dist-record.json，找到多个时可从下拉列表选择。\n"
            "FieldCore SDK：选择接入组件时自动从 Core 源码构建。\n"
            "CUDA：按模型库声明的能力和目标主机的 Toolkit 开启。Python 绑定按所选产物启用。\n"
            "文档：附带 API 文档只需 Python 和 Toolbox 源码。完整网站另外使用 Doxygen。\n"
            "图件：可选包含 manifest.json 的 figures 目录。\n"
            "MATLAB 交付：导入清单后，在交付预览勾选一个完整 .mltbx，再选择「MATLAB 交付」。\n"
            "在「工具 → 独立生成离线文档」设置文档 Python、含 Core 与 Toolbox 的源码工作区和可选图件目录。\n"
            "若 Toolbox 使用单独工作树，在「本机源码与分支」指定它。请使用包含 MATLAB 专用文档生成器的 Toolbox 源码。\n"
            "离线查询版本：openocean-inspect.exe 文件路径 --json。\n"
            "配置自动保存到 OpenOcean-Release.exe 同目录的 config.json。\n"
            "「构建选项」提供终端命令预览。窗口关闭时保存选项。\n",
            encoding="utf-8-sig")
        package = folder / filename
        with ZipFile(package, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
            for path in sorted(app.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(app.parent).as_posix())
        package.replace(output / filename)
    print(output / filename)


if __name__ == "__main__":
    main()
