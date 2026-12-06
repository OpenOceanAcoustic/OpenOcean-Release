"""Short Windows compiler paths and publication to the selected output."""

from hashlib import blake2s
import os
from pathlib import Path
import shutil
import tempfile


def slot(*values):
    text = "\0".join(str(value) for value in values)
    return blake2s(text.encode("utf-8"), digest_size=6).hexdigest()


def short_root():
    override = os.getenv("OPENOCEAN_SHORT_BUILD_ROOT")
    roots = ([Path(override).expanduser()] if override else
             [Path(value) / "OO" for value in (os.getenv("LOCALAPPDATA"), tempfile.gettempdir()) if value])
    # Reserve room for CMake object names and the packager's staging hierarchy.
    for root in roots:
        if root.is_absolute() and len(str(root.resolve())) <= 72:
            return root.resolve()
    raise ValueError("找不到足够短的 Windows 构建根目录。请设置 OPENOCEAN_SHORT_BUILD_ROOT。")


def managed_work(work, host):
    if os.name != "nt" or not host.startswith("windows-"):
        return None
    compiler = "m" if host.endswith("-msvc") else "u"
    return short_root() / compiler / slot(os.path.normcase(str(work.resolve())))


def fs_path(path):
    """Use extended paths for Python I/O, never for compiler arguments."""
    if os.name != "nt":
        return path
    name = os.path.abspath(path)
    if name.startswith(("\\\\?\\", "\\\\.\\")):
        return Path(name)
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


def package_stage(output, root=None):
    return (root or short_root()) / "p" / slot(os.path.normcase(str(output.resolve())))


def publish_packages(stage, output, host, integration=()):
    from .local_build import listed_artifacts, read_json, save_json
    from .local_integration import integration_member

    manifests = list(stage.glob(f"{host}/*/manifest.json"))
    files = listed_artifacts(stage, host)
    if len(manifests) != 1 or not files:
        raise ValueError(f"短路径打包未生成完整产物：{stage}")
    manifest = manifests[0]
    receipt = read_json(manifest)
    if receipt["host"] != host:
        raise ValueError(f"短路径打包的平台不匹配：{manifest}")
    sizes = {manifest.parent / row["path"]: row["size"] for row in receipt["packages"]}
    if any(path not in sizes or path.stat().st_size != sizes[path] for path in files):
        raise ValueError(f"短路径打包的文件与清单不一致：{manifest}")
    if integration:
        missing = [choice for choice in integration if not any(
            integration_member(row["path"], (choice,)) for row in receipt["packages"])]
        if missing:
            raise ValueError(f"未生成所选 Toolbox 集成产物：{', '.join(missing)}")
        receipt["packages"] = [row for row in receipt["packages"] if integration_member(row["path"], integration)]
        receipt["requested"] = "matlab" if any(mode.startswith("matlab") for mode in integration) else "python"
        receipt["integration"] = list(integration)
        files = [manifest.parent / row["path"] for row in receipt["packages"]]
    destination = fs_path(output)
    with tempfile.TemporaryDirectory(prefix=".publish-", dir=destination.parent) as folder:
        prepared = Path(folder) / "result"
        for source in files:
            target = prepared / source.relative_to(stage)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        if integration:
            save_json(prepared / manifest.relative_to(stage), receipt)
        else:
            shutil.copy2(manifest, prepared / manifest.relative_to(stage))
        prepared.rename(destination)
