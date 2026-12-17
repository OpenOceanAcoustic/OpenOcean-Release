"""Read package manifests and assemble a local distribution of finished files."""

from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_STORED, ZipFile

from .local_build import PRODUCTS, external_options, listed_artifacts, read_json, release_docs_task, save_json
from .local_ssh import safe_member
from .local_windows import fs_path


LINKAGES = ("static", "shared")
NATIVE_ARCHIVES = ("cli", "c", "cpp", "sdk", "matlab")
MATLAB_RUNTIME_MANIFEST = "fsroot/runtime/win64/runtime-manifest.json"
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){2,3}")


def values(value):
    return tuple(value.split(",")) if isinstance(value, str) and value else tuple(value or ())


def describe_artifact(path, package):
    """Use per-file metadata when recorded, and read old CMake paths losslessly."""
    directory = PurePosixPath(path).parts
    if not directory:
        raise ValueError("清单包含空的产物路径。")
    name = directory[-1]
    kind = next((kind for kind in (*NATIVE_ARCHIVES, "wasm", "python-offline", "python")
                 if kind in directory[:-1]), "")
    if not kind:
        kind = next((entry for entry in NATIVE_ARCHIVES if f"-{entry}-" in name), "")
    if name.endswith(".whl") and kind != "python-offline":
        kind = "python"
    elif name.endswith(".tgz"):
        kind = "wasm"
    if not kind:
        raise ValueError(f"清单文件缺少已知产物类型：{path}")
    linkage = next((link for link in LINKAGES if link in directory[:-1] or f"-{kind}-{link}-" in name
                    or (kind == "sdk" and f"-sdk-{link}-" in name)), "")
    builds = package.get("builds", ())
    component = {"python": "python", "python-offline": "python", "matlab": "matlab", "wasm": "wasm"}.get(kind)
    candidates = [build for build in builds if not component or component in values(
        build["selection"].get("requested") or build["selection"].get("components"))]
    record = next((build for build in candidates if linkage and build["selection"].get("linkage") == linkage), None)
    if record is None:
        tool = "emscripten" if kind == "wasm" else "native"
        record = next((build for build in candidates if build["selection"].get("toolchain") == tool), {})
    selection = record.get("selection", {})
    scope = package.get("scope", {})
    components = values(selection.get("requested") or package.get("requested") or scope.get("components"))
    if kind == "sdk" and "fieldcore" not in components:
        bindings = set(components) & {"c", "cpp"}
        if len(bindings) == 1:
            kind, = bindings
    relevant = {"sdk": {"cpp", "c", "fieldcore"}, "cpp": {"cpp", "fieldcore"}, "c": {"c"}, "cli": {"cli", "runner"},
                "python": {"python"}, "python-offline": {"python"}, "matlab": {"matlab"}, "wasm": {"wasm"}}
    if kind in relevant:
        components = tuple(component for component in components if component in relevant[kind])
    versions = package.get("library_version") or record.get("version", "")
    project = package.get("project", "")
    if not project and kind in NATIVE_ARCHIVES:
        # Old remote batch rows lack the nested manifest and project name.
        match = re.match(r"^(.+?)-([0-9]+(?:\.[0-9]+){2,3})-(?:sdk|cpp|c|cli|matlab)-", name)
        if match:
            project, versions = match.groups()
    compiler = record.get("build_info", {})
    return dict(kind=kind, linkage=linkage, project=project, library_version=versions,
                compiler=compiler.get("CMAKE_CXX_COMPILER_ID", ""),
                compiler_version=compiler.get("CMAKE_CXX_COMPILER_VERSION", ""),
                models=values(selection.get("models") or package.get("models") or scope.get("models")),
                components=components, role=record.get("role") or selection.get("role") or package.get("role", ""),
                devices=values(selection.get("device") or scope.get("devices") or "cpu"),
                bundle=("matlab" if name.endswith(".mltbx") else "python" if kind == "python-offline" else ""),
                host=package["host"], revisions=package.get("revisions", ()) or
                ((record["revision"],) if record.get("revision") else ()))


def artifact_products(rows):
    """Return capability tuples, keeping components tied to the files carrying them."""
    products = []
    for row in rows:
        if row["kind"] == "docs":
            continue
        if not row.get("role") or not row.get("host") or not row.get("components"):
            raise ValueError("分发清单缺少包所属的库、平台或组件，无法确定交付范围。")
        product = dict(role=row["role"], host=row["host"], components=tuple(row["components"]),
                       models=tuple(row.get("models") or ("none",)),
                       linkage=(row.get("linkage") or "none",),
                       devices=tuple(row.get("devices") or ("cpu",)), bundle=row.get("bundle", ""))
        if product not in products:
            products.append(product)
    return products


@dataclass(frozen=True)
class Artifact:
    id: str
    manifest: Path
    source: Path | None
    original: str
    size: int
    data: dict
    remote: str = ""
    covers: tuple[str, ...] = ()

    def problem(self):
        if self.source is None:
            return "待下载"
        path = fs_path(self.source)
        if not path.is_file():
            return "文件缺失"
        if path.stat().st_size != self.size:
            return "文件大小与清单不符"
        return ""


def package_artifacts(manifest, package, rows, start, *, details=None):
    result = []
    for row in rows:
        if row.get("kind") in ("docs", "validation"):
            continue
        filename = row.get("path") or row["remote_path"]
        original = row.get("build_path") or row.get("remote_path") or filename
        direct = ("kind" in row and "host" in row and "role" in row and
                  details is None and "builds" not in package and "scope" not in package)
        data = ({key: value for key, value in row.items()
                 if key not in ("id", "path", "size", "source_manifest", "source_path", "also_from")}
                if direct else describe_artifact(original, details or package))
        data.update({key: row[key] for key in data if key in row and row[key] not in ("", None)})
        remote = package.get("remote", {})
        if remote:
            data["remote_plan"] = remote["plan"]
            data["transport"] = remote.get("transport") or ("wsl" if remote["alias"].startswith("WSL") else "ssh")
        source = safe_member(manifest.parent, filename) if row.get("path") else None
        if not isinstance(row["size"], int) or row["size"] < 0:
            raise ValueError(f"无效产物大小：{filename}")
        result.append(Artifact(str(start + len(result)), manifest, source, original, row["size"], data,
                               row.get("remote_path", "")))
    return result


def load_artifacts(manifests):
    """Both standalone TUI and Release batch manifests use paths relative to themselves."""
    result = []
    for path in dict.fromkeys(Path(path).expanduser().resolve() for path in manifests):
        document = read_json(path)
        if document.get("schema") != 1 or "packages" not in document:
            raise ValueError(f"无法识别此分发清单：{path}")
        if "tasks" not in document:
            if document.get("layout") in ("bundle", "matlab"):
                raise ValueError("请导入 Release 批次或模型基础包清单。合成交付的成员保存在 ZIP 内。")
            result.extend(package_artifacts(path, document, document["packages"], len(result) + 1))
            continue
        documented = []
        for package in document["packages"]:
            nested = safe_member(path.parent, package["manifest"]) if package.get("manifest") else None
            details = read_json(nested) if nested and fs_path(nested).is_file() else None
            entries = package_artifacts(path, package, package["packages"], len(result) + 1, details=details)
            if package.get("documents"):
                documented.extend(item.id for item in entries)
            result.extend(entries)
        docs = document.get("documentation", {})
        if documented and docs.get("status") == "succeeded":
            for filename in docs["artifacts"]:
                if filename.endswith(".zip"):
                    archive = safe_member(path.parent, filename)
                    size = fs_path(archive).stat().st_size if fs_path(archive).is_file() else 0
                    result.append(Artifact(str(len(result) + 1), path, archive, filename, size,
                                           {"kind": "docs", "components": (), "models": ()},
                                           covers=tuple(documented)))
    return result


def expected_artifacts(task):
    selection = task["selection"]
    if choices := task.get("integration"):
        for choice in choices:
            kind = {"matlab": "matlab", "matlab-interface": "matlab",
                    "python": "python-offline", "python-wheel": "python"}[choice]
            yield dict(kind=kind, host=task["host"], role=task["role"], models=selection["models"],
                       components=selection["components"], linkage="")
        return
    components = set(selection["components"])
    kinds = [component for component in ("c", "cpp") if component in components]
    if "fieldcore" in components and "cpp" not in components:
        kinds.append("sdk")
    linkages = [link for link in selection["linkage"] if link in LINKAGES]
    expected = []
    for linkage in linkages:
        sdk_kinds = kinds if linkage in selection.get("sdk_views", ()) else ["sdk"] if kinds else []
        expected.extend((kind, linkage) for kind in sdk_kinds)
        if components & {"runner", "cli"}:
            expected.append(("cli", linkage))
    expected.extend((kind, "") for kind in ("python", "wasm", "matlab") if kind in components)
    if selection.get("bundle") and "python" in selection["bundle"]:
        expected.append(("python-offline", ""))
    for kind, linkage in expected:
        yield dict(kind=kind, linkage=linkage, host=task["host"], role=task["role"],
                   models=selection["models"], components=selection["components"])


def destination_for(item, version):
    data = item.data
    name = PurePosixPath(item.original).name
    kind, link = data["kind"], data.get("linkage", "")
    if kind in ("docs", "wasm"):
        return f"{kind}/{name}"
    host = data["host"]
    if host.startswith("windows-"):
        toolchain = {"msvc": "msvc", "ucrt": "ucrt64", "ucrt64": "ucrt64"}.get(host.rsplit("-", 1)[-1])
        if not toolchain:
            raise ValueError(f"清单缺少 Windows 工具链：{host}")
        base = f"windows/{toolchain}"
    elif host.startswith("linux-"):
        compiler = data.get("compiler", "").lower()
        compiler = {"gnu": "gcc", "appleclang": "clang", "": "native"}.get(compiler, compiler)
        architecture = host.removeprefix("linux-")
        if not all(re.fullmatch(r"[a-z0-9_+-]+", part) for part in (compiler, architecture)):
            raise ValueError(f"无效的 Linux 编译器或架构：{compiler}/{architecture}")
        base = f"linux/{compiler}/{architecture}"
    else:
        raise ValueError(f"未知的产物平台：{host}")
    if kind in NATIVE_ARCHIVES:
        project, library_version = data.get("project"), data.get("library_version")
        prefix = f"{project}-{library_version}-"
        if project and library_version and name.startswith(prefix):
            name = f"{project}-{version}-{name[len(prefix):]}"
    if kind == "python-offline":
        original = PurePosixPath(item.original).parts
        # Preserve the package's installer, wheels and offline repository layout.
        tail = "/".join(original[original.index(kind) + 1:])
        return f"{base}/python/offline/{tail}"
    category = "python/wheel" if kind == "python" else "/".join(filter(None, (kind, link)))
    return f"{base}/{category}/{name}"


def same_file(first, second):
    if first.source == second.source:
        return True
    if first.size != second.size:
        return False
    with fs_path(first.source).open("rb") as one, fs_path(second.source).open("rb") as two:
        while block := one.read(1024 * 1024):
            if block != two.read(len(block)):
                return False
        return two.read(1) == b""


@dataclass(frozen=True)
class Delivery:
    item: Artifact
    path: str
    status: str

    def metadata(self):
        return dict(id=self.item.id, path=self.path, size=self.item.size, **self.item.data,
                    source_manifest=f"{self.item.manifest.parent.name}/{self.item.manifest.name}",
                    source_path=self.item.original)


@dataclass(frozen=True)
class Distribution:
    destination: Path
    version: str
    layout: str
    entries: tuple[Delivery, ...]
    documentation: tuple[dict[str, Path], Path, Path | None] | None = None
    products: tuple[dict, ...] = ()
    validation: str = ""
    specials: tuple[str, ...] = ()
    work: Path | None = None
    generate_docs: bool = False

    @property
    def ready(self):
        return bool(self.entries) and all(row.status in ("就绪", "重复") for row in self.entries)

    @property
    def archive_name(self):
        if self.layout == "matlab":
            return f"OpenOcean-Field-MATLAB-v{self.version}.zip"
        if self.layout == "bundle":
            return f"OpenOcean-Field-v{self.version}.zip"
        return ""


def matlab_installer(item):
    return (item.data.get("role") == "toolbox" and item.data.get("host", "").startswith("windows-")
            and PurePosixPath(item.original).suffix.lower() == ".mltbx")


def documentation_sources(workspace, toolbox, python, figures, products):
    if workspace is None:
        raise ValueError("请选择包含 Field 仓库的文档源码工作区。")
    workspace = Path(workspace).expanduser().resolve()
    roles = {"toolbox", *(entry["role"] for entry in products)}
    bundles = {entry["bundle"] for entry in products}
    if any("fieldcore" in entry["components"] or "runner" in entry["components"] for entry in products):
        roles.add("core")
    if bundles & {"matlab", "python"}:
        roles.add("core")
    if "python" in bundles or any("runner" in entry["components"] for entry in products):
        roles.update(("pe", "normal_mode", "ray_mode", "couple", "wi"))
    repositories = {role: workspace / PRODUCTS[role] for role in roles}
    if toolbox:
        repositories["toolbox"] = Path(toolbox).expanduser().resolve()
    python = Path(python).expanduser().absolute() if python else (
        None if getattr(sys, "frozen", False) else Path(sys.executable))
    figures = Path(figures).expanduser().resolve() if figures else None
    for role, source in repositories.items():
        if not (source / "docs/api-index.json").is_file():
            raise ValueError(f"找不到 {PRODUCTS[role]} 文档源码：{source}。")
    release_docs_task([], repositories, figures, python, workspace, workspace, False)
    return repositories, python, figures


def plan_distribution(artifacts, selected, version, output, layout, *,
                      workspace=None, toolbox=None, doc_python=None, figures=None,
                      docs=False, validation="", specials=(), work=None):
    if not VERSION.fullmatch(version):
        raise ValueError("分发版本号须为三段或四段数字。")
    if layout not in ("separate", "bundle", "matlab"):
        raise ValueError(f"未知交付方式：{layout}")
    target = Path(output).expanduser().absolute() / f"v{version}"
    if fs_path(target).exists():
        raise ValueError(f"版本目录已存在：{target}")
    include = set(selected)
    unknown = include - {item.id for item in artifacts}
    if unknown:
        raise ValueError(f"清单没有这些产物：{', '.join(sorted(unknown))}")
    if layout == "matlab":
        include = {item.id for item in artifacts if item.id in include and matlab_installer(item)}
        if len(include) != 1:
            raise ValueError("请勾选一个完整的 Windows Toolbox .mltbx 安装包。")
    available_docs = [item for item in artifacts if item.id in include and item.covers]
    package_ids = include - {item.id for item in available_docs}
    rows = []
    seen = {}
    for item in artifacts:
        if item.id not in include:
            continue
        status = item.problem()
        if item.covers and (len(available_docs) != 1 or package_ids != set(item.covers)):
            status = "文档范围与所选产物不符"
        path = destination_for(item, version)
        safe_member(target, path)
        key = path.casefold()
        if key in seen and not status:
            previous = rows[seen[key]]
            if previous.status == "就绪" and same_file(item, previous.item):
                status = "重复"
            else:
                status = "目标路径冲突"
                rows[seen[key]] = Delivery(previous.item, previous.path, status)
        if key not in seen:
            seen[key] = len(rows)
        rows.append(Delivery(item, path, status or "就绪"))
    if not package_ids:
        raise ValueError("至少选择一项可交付产物。")
    products = artifact_products([row.item.data for row in rows if row.item.data["kind"] != "docs"]) \
        if validation or docs or layout == "matlab" else []
    if (docs or layout == "matlab") and available_docs:
        raise ValueError("请选择生成文档或复用文档其中一种方式。")
    if specials and not validation:
        raise ValueError("专项用例需要同时启用验收。")
    if validation not in ("", "selected", "all"):
        raise ValueError(f"未知的验收范围：{validation}")
    documentation = documentation_sources(workspace, toolbox, doc_python, figures, products) \
        if docs or layout == "matlab" else None
    if validation and not (workspace or toolbox):
        raise ValueError("验收需要 Toolbox 源码，请设置工作区或 --toolbox-source。")
    validation_work = Path(work).expanduser().absolute() if work else target.parent / ("validation-v" + version)
    if validation and not documentation:
        source = Path(toolbox).expanduser().resolve() if toolbox else (
            Path(workspace).expanduser().resolve() / PRODUCTS["toolbox"])
        python = Path(doc_python).expanduser().absolute() if doc_python else (
            None if getattr(sys, "frozen", False) else Path(sys.executable))
        if not (source / "tools/case_catalog.py").is_file() or python is None or not python.is_file():
            raise ValueError("验收需要 Toolbox 算例目录和可用的 Python。")
        documentation = ({"toolbox": source}, python, None)
    return Distribution(target, version, layout, tuple(rows), documentation, tuple(products),
                        validation, tuple(specials), validation_work if validation else None, docs or layout == "matlab")


def check_matlab_installer(installer):
    try:
        with ZipFile(fs_path(installer.item.source)) as package:
            required = {"fsroot/+openocean/docs.m", MATLAB_RUNTIME_MANIFEST,
                        "fsroot/runtime/win64/bin/openocean-field-runner.exe"}
            if not required.issubset(package.namelist()):
                raise ValueError("所选 .mltbx 缺少 Toolbox 接口或运算程序。")
    except BadZipFile as error:
        raise ValueError("所选 .mltbx 无法打开。") from error


def matlab_cuda_models(item):
    with ZipFile(fs_path(item.source)) as package:
        try:
            with package.open(MATLAB_RUNTIME_MANIFEST) as manifest:
                runtimes = json.load(manifest)
        except KeyError:
            return set()
    models = set()
    for runtime in runtimes:
        selection = runtime.get("selection", {})
        if runtime.get("role") == "pe" and selection.get("device") == "cuda":
            models.update(values(selection.get("models")))
    return models & {"ram", "ramgeo"}


def delivery_documentation(plan, work, current_figures=None):
    repositories, python, figures = plan.documentation
    task = release_docs_task([], repositories, figures, python, work, work, False)
    if current_figures:
        task["command"].extend(("--current-figures-dir", str(current_figures)))
    scope = Path(task["scope"])
    cuda_models = set().union(*(matlab_cuda_models(row.item) for row in plan.entries
                               if row.status == "就绪" and matlab_installer(row.item)))
    products = [dict(product, cuda_models=sorted(cuda_models))
                if product["role"] == "toolbox" and "matlab" in product["bundle"].split("+")
                else product for product in plan.products]
    save_json(scope, {"products": products,
                      "repositories": {role: str(path) for role, path in repositories.items()}})
    executed = subprocess.run(task["command"], cwd=task["cwd"], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                              **external_options())
    if executed.returncode:
        raise ValueError("发布文档生成失败。\n" + executed.stdout.strip())
    archives = [path for path in listed_artifacts(work) if path.suffix == ".zip"]
    if len(archives) != 1:
        raise ValueError("文档生成器应登记一个离线 ZIP。")
    source = archives[0]
    item = Artifact("delivery-docs", scope, source, source.name, fs_path(source).stat().st_size,
                    {"kind": "docs", "components": (), "models": (), "revisions": ()})
    return Delivery(item, destination_for(item, plan.version), "就绪")


def assemble_distribution(plan):
    if not plan.ready:
        raise ValueError("请先解决产物清单中的冲突和缺件。")
    output = fs_path(plan.destination)
    if output.exists():
        raise ValueError(f"版本目录已存在：{plan.destination}")
    output.parent.mkdir(parents=True, exist_ok=True)
    files = [row for row in plan.entries if row.status == "就绪"]
    with TemporaryDirectory(prefix=".oo-dist-", dir=output.parent) as directory:
        stage = Path(directory) / "release"
        stage.mkdir()
        for row in files:
            if error := row.item.problem():
                raise ValueError(f"{error}：{row.item.original}")
        if plan.layout == "matlab":
            [installer] = files
            check_matlab_installer(installer)
        report = None
        current_figures = None
        if plan.validation:
            from .local_validation import run_delivery_validation
            report, current_figures = run_delivery_validation(plan, files)
        if plan.generate_docs:
            files.append(delivery_documentation(plan, Path(directory), current_figures))
        if report:
            validation = Artifact("validation", report, report, report.name, report.stat().st_size,
                                  {"kind": "validation", "components": (), "models": ()})
            files.append(Delivery(validation, "validation/report.json", "就绪"))
            html = report.with_suffix(".html")
            if html.is_file():
                view = Artifact("validation-html", report, html, html.name, html.stat().st_size, validation.data)
                files.append(Delivery(view, "validation/report.html", "就绪"))
        manifest = {"schema": 1, "release_version": plan.version, "layout": plan.layout,
                    "packages": [row.metadata() for row in files]}
        published = {row["path"].casefold(): row for row in manifest["packages"]}
        for row in plan.entries:
            if row.status == "重复":
                origin = row.metadata()
                published[row.path.casefold()].setdefault("also_from", []).append(
                    {key: origin[key] for key in ("source_manifest", "source_path", "revisions")})
        if name := plan.archive_name:
            with ZipFile(stage / name, "w", compression=ZIP_STORED, allowZip64=True) as archive:
                for row in files:
                    archive.write(fs_path(row.item.source), row.path)
                    if archive.getinfo(row.path).file_size != row.item.size:
                        raise ValueError(f"打包时文件已变化：{row.item.original}")
                if plan.layout != "matlab":
                    archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
            manifest["delivery"] = [{"path": name, "size": (stage / name).stat().st_size}]
        else:
            for row in files:
                target = stage / row.path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(fs_path(row.item.source), target)
                if target.stat().st_size != row.item.size:
                    raise ValueError(f"整理时文件已变化：{row.item.original}")
            manifest["delivery"] = [{"path": row.path, "size": row.item.size} for row in files]
        (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if output.exists():
            raise ValueError(f"版本目录已存在：{plan.destination}")
        stage.rename(output)
    return manifest
