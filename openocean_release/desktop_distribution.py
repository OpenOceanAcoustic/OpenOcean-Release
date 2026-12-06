"""Artifact review widgets shared by build results and local distribution."""

from pathlib import Path, PurePosixPath

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QFileDialog, QHBoxLayout, QHeaderView, QLabel, QStackedWidget, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)
from qfluentwidgets import CheckBox, LineEdit, SegmentedWidget

from .desktop_widgets import SettingsGroup, action
from .local_distribution import assemble_distribution, load_artifacts, plan_distribution


KINDS = {"c": "C SDK", "cpp": "C++ SDK", "sdk": "SDK", "cli": "命令行",
         "python": "Python wheel", "python-offline": "Python 离线包",
         "wasm": "WASM", "matlab": "MATLAB", "docs": "文档"}
DATA = Qt.ItemDataRole.UserRole


def artifact_labels(data):
    host = data.get("host", "")
    platform = "Windows" if host.startswith("windows") else "Linux" if host.startswith("linux") else ""
    compiler = ("MSVC" if host.endswith("-msvc") else "UCRT64" if host.endswith("-ucrt")
                else data.get("compiler", "") or host)
    product = " / ".join(filter(None, (data.get("role"), ", ".join(data.get("models", ())))))
    kinds = data.get("kind", "")
    category = " / ".join(filter(None, (KINDS.get(kinds, kinds), data.get("linkage", ""))))
    return platform, compiler, product, category


class ArtifactTable(QWidget):
    def __init__(self, *, selectable=False):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.filter = LineEdit()
        self.filter.setPlaceholderText("筛选平台、编译器、模型或产物类型")
        self.filter.setClearButtonEnabled(True)
        layout.addWidget(self.filter)
        self.tree = QTreeWidget()
        self.tree.setObjectName("artifactTable")
        self.tree.setHeaderLabels(("平台", "编译器", "库 / 模型", "类型 / 链接", "文件 / 路径", "大小", "状态"))
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setRootIsDecorated(selectable)
        header = self.tree.header()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        for column, width in ((0, 84), (1, 92), (2, 130), (3, 120), (5, 77), (6, 100)):
            header.resizeSection(column, width)
        layout.addWidget(self.tree, 1)
        self.filter.textChanged.connect(self.apply_filter)

    def apply_filter(self):
        words = self.filter.text().casefold().split()
        for index in range(self.tree.topLevelItemCount()):
            row = self.tree.topLevelItem(index)
            text = " ".join(row.text(index) for index in range(row.columnCount())).casefold()
            child_matches = False
            for child_index in range(row.childCount()):
                child = row.child(child_index)
                haystack = text + " " + " ".join(child.text(i) for i in range(child.columnCount())).casefold()
                visible = all(word in haystack for word in words)
                child_matches |= visible
                child.setHidden(not visible)
            row.setHidden(not (child_matches or all(word in text for word in words)))

    def add(self, data, path, size=None, status="", *, parent=None, payload=None, selected=None):
        item = QTreeWidgetItem((*artifact_labels(data), str(path),
                               "" if size is None else f"{size / 1024**2:,.2f} MiB", status))
        item.setToolTip(4, str(path))
        item.setToolTip(6, status)
        item.setData(0, DATA, payload)
        if parent is None:
            self.tree.addTopLevelItem(item)
        else:
            parent.addChild(item)
        if selected is not None:
            item.setCheckState(0, Qt.CheckState.Checked if selected else Qt.CheckState.Unchecked)
        return item

    def clear(self):
        self.tree.clear()


class OrganizePage(QWidget):
    def __init__(self, owner):
        super().__init__()
        from .desktop import PathPicker

        self.owner = owner
        self.sources = []
        self.artifacts = []
        self.saved_plan = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        settings = SettingsGroup("发版设置")
        layout.addWidget(settings)
        saved = owner.preferences.get("organize", {})
        self.version = LineEdit()
        self.version.setPlaceholderText("例如 20261129.1.0.0")
        self.version.setText(saved.get("version", ""))
        self.output = PathPicker()
        self.output.choose(saved.get("output") or owner.output.path() or "")
        self.mode = SegmentedWidget()
        self.mode.addItem("separate", "保持单包")
        self.mode.addItem("bundle", "合成大包")
        self.mode.addItem("matlab", "MATLAB 交付")
        layout_mode = saved.get("layout")
        self.mode.setCurrentItem(layout_mode if layout_mode in ("separate", "bundle", "matlab") else "separate")
        settings.add_row("分发版本号", self.version)
        settings.add_row("输出目录", self.output, wide=True)
        settings.add_row("交付方式", self.mode)
        self.docs = CheckBox("生成匹配的离线文档")
        self.docs.setChecked(bool(saved.get("docs", False)))
        self.verify = SegmentedWidget()
        for key, label in (("none", "关闭"), ("selected", "精选"), ("all", "全量")):
            self.verify.addItem(key, label)
        profile = saved.get("verify")
        self.verify.setCurrentItem(profile if profile in ("selected", "all") else "selected" if profile is True else "none")
        self.specials = LineEdit()
        self.specials.setPlaceholderText("选填，专项 ID 以逗号分隔，如 pec,cuda")
        self.specials.setText(saved.get("specials", ""))
        settings.add_row("文档", self.docs)
        settings.add_row("验收", self.verify)
        settings.add_row("专项", self.specials, wide=True)
        for signal in (self.docs.toggled, self.verify.currentItemChanged, self.specials.textChanged):
            signal.connect(self.invalidate)
            signal.connect(owner.schedule_save)

        actions = QHBoxLayout()
        self.add_sources = action("导入分发清单")
        self.add_sources.clicked.connect(self.select_sources)
        self.clear_sources = action("清空清单")
        self.clear_sources.clicked.connect(self.reset_sources)
        self.preview_button = action("预览整理")
        self.preview_button.clicked.connect(self.preview)
        self.execute = action("开始整理", primary=True, enabled=False)
        self.execute.clicked.connect(self.start)
        self.open_output = action("打开交付目录", enabled=False)
        self.open_output.clicked.connect(lambda: self.owner.open_path(self.saved_plan.destination))
        self.back = action("返回待整理清单")
        self.back.clicked.connect(self.invalidate)
        self.back.hide()
        self.fetch = action("下载所选 Linux 包")
        self.fetch.clicked.connect(self.download)
        self.fetch.setEnabled(False)
        for button in (self.add_sources, self.clear_sources, self.fetch, self.preview_button,
                       self.execute, self.open_output, self.back):
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)
        self.note = QLabel("导入单库或 Release 的 manifest.json。", wordWrap=True)
        self.note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.note)
        self.table = ArtifactTable(selectable=True)
        self.delivery = ArtifactTable(selectable=True)
        self.tables = QStackedWidget()
        self.tables.addWidget(self.table)
        self.tables.addWidget(self.delivery)
        layout.addWidget(self.tables, 1)
        self.table.tree.itemChanged.connect(lambda *_: self.invalidate())
        self.table.tree.currentItemChanged.connect(self.update_download)
        self.version.textChanged.connect(self.invalidate)
        self.mode.currentItemChanged.connect(self.invalidate)
        self.output.edit.editTextChanged.connect(self.invalidate)
        for field in (owner.docs_workspace, owner.doc_python, owner.figures, owner.sources["toolbox"]):
            field.edit.editTextChanged.connect(self.invalidate)
        for signal in (self.version.textChanged, self.mode.currentItemChanged, self.output.edit.editTextChanged):
            signal.connect(owner.schedule_save)

    def preferences(self):
        return dict(version=self.version.text(), output=self.output.edit.currentText(), layout=self.mode.currentRouteKey(),
                    docs=self.docs.isChecked(), verify=self.verify.currentRouteKey(), specials=self.specials.text())

    def invalidate(self, *_):
        self.saved_plan = None
        self.tables.setCurrentWidget(self.table)
        self.back.hide()
        self.execute.setEnabled(False)
        self.open_output.setEnabled(False)

    def select_sources(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "导入分发清单", "", "分发清单 (manifest.json);;JSON (*.json)")
        if paths:
            self.import_sources(paths)

    def reset_sources(self):
        self.sources.clear()
        self.artifacts.clear()
        self.table.clear()
        self.invalidate()
        self.note.setText("导入单库或 Release 的 manifest.json。")

    def import_sources(self, paths, version=""):
        sources = list(dict.fromkeys([*self.sources, *(Path(path).resolve() for path in paths)]))
        try:
            artifacts = load_artifacts(sources)
        except (OSError, KeyError, TypeError, ValueError) as error:
            self.note.setText(str(error))
            return
        selected = self.selected()
        previous = {item.id for item in self.artifacts}
        self.sources, self.artifacts = sources, artifacts
        if version and not self.version.text():
            self.version.setText(version)
        self.table.clear()
        for item in artifacts:
            status = item.problem()
            name = item.source.name if item.source else PurePosixPath(item.original).name
            row = self.table.add(item.data, name, item.size,
                                 status or ("可选文档" if item.covers else "可用"), payload=item.id,
                                 selected=item.id in selected or (item.id not in previous and not (item.covers or status)))
            row.setToolTip(4, f"{item.manifest}\n{item.original}")
        self.invalidate()
        self.note.setText(f"已导入 {len(sources)} 份清单，共 {len(artifacts)} 项。")
        self.table.apply_filter()

    def update_download(self, row, _previous=None):
        artifact = next((item for item in self.artifacts if row and item.id == row.data(0, DATA)), None)
        self.fetch.setEnabled(bool(artifact and artifact.remote and not artifact.source))

    def download(self):
        from .local_build import read_json
        from .local_ssh import fetch_package
        from .local_windows import fs_path

        row = self.table.tree.currentItem()
        artifact = next((item for item in self.artifacts if row and item.id == row.data(0, DATA)), None)
        if not artifact or not artifact.remote:
            return
        plan = artifact.manifest.parent / "plan.json"
        try:
            manifest = read_json(artifact.manifest)
            remote = next((group["remote"]["plan"] for group in manifest["packages"]
                           if any(file.get("remote_path") == artifact.remote for file in group["packages"])), None)
            task = next((task["name"] for task in read_json(plan)["tasks"]
                         if task.get("remote_plan") == remote and task["kind"] == "ssh"), None)
            if not task or not fs_path(plan).is_file():
                raise ValueError("请在原构建批次中下载这份 Linux 产物。")
        except (OSError, ValueError, KeyError) as error:
            self.note.setText(str(error))
            return
        self.owner.background("organize-fetch", lambda: fetch_package(plan, task, artifact.remote))

    def selected(self):
        tree = self.table.tree
        return {item.data(0, DATA) for index in range(tree.topLevelItemCount())
                if (item := tree.topLevelItem(index)).checkState(0) == Qt.CheckState.Checked}

    def preview(self):
        self.invalidate()
        if not self.output.path():
            self.note.setText("请选择发版输出目录。")
            return
        try:
            plan = plan_distribution(
                self.artifacts, self.selected(), self.version.text().strip(), self.output.path(),
                self.mode.currentRouteKey(), workspace=self.owner.docs_workspace.path() or self.owner.workspace.path(),
                toolbox=self.owner.sources["toolbox"].path(), doc_python=self.owner.doc_python.path(),
                figures=self.owner.figures.path(), docs=self.docs.isChecked(),
                validation="" if self.verify.currentRouteKey() == "none" else self.verify.currentRouteKey(),
                specials=tuple(name.strip() for name in self.specials.text().split(",") if name.strip())
                if self.verify.currentRouteKey() != "none" else ())
        except (OSError, KeyError, TypeError, ValueError) as error:
            self.note.setText(str(error))
            return
        paths = {row.item.id: row for row in plan.entries}
        tree = self.table.tree
        tree.blockSignals(True)
        for index in range(tree.topLevelItemCount()):
            row = tree.topLevelItem(index)
            if preview := paths.get(row.data(0, DATA)):
                row.setText(4, preview.path)
                row.setText(6, preview.status)
            else:
                row.setText(6, "未选")
        tree.blockSignals(False)
        self.saved_plan = plan
        self.execute.setEnabled(plan.ready)
        output = plan.destination
        if plan.archive_name:
            output /= plan.archive_name
        note = str(output)
        if plan.generate_docs:
            _, _, figures = plan.documentation
            note += "\n按选中成品生成一份离线文档。"
            note += f"\n图件目录：{figures}" if figures else ""
        if plan.validation:
            from .local_validation import preview_delivery_validation
            try:
                tasks = preview_delivery_validation(plan, plan.entries)
            except (OSError, ValueError) as error:
                self.execute.setEnabled(False)
                self.note.setText(str(error))
                return
            note += "\n验收计划\n" + "\n".join(
                f"{item['id']}  {item.get('reason') or '待运行'}" for item in tasks)
        self.note.setText(note if plan.ready else "请处理清单内的缺件或冲突，再重新预览。")
        self.table.apply_filter()

    def start(self):
        if self.saved_plan and self.saved_plan.ready:
            plan = self.saved_plan
            if self.owner.background("organize", lambda: (plan, assemble_distribution(plan))):
                self.execute.setEnabled(False)
                self.note.setText("正在整理所选产物和离线文档…" if plan.generate_docs else "正在整理所选产物…")

    def finished(self, plan, result):
        self.saved_plan = plan
        self.delivery.clear()
        root = None
        if plan.archive_name:
            file = result["delivery"][0]
            root = self.delivery.add({}, file["path"], file["size"], "已交付")
            root.setExpanded(True)
        for file in result["packages"]:
            self.delivery.add(file, file["path"], file["size"], "已交付", parent=root)
        self.open_output.setEnabled(True)
        self.back.show()
        self.note.setText(str(plan.destination / "manifest.json"))
        self.tables.setCurrentWidget(self.delivery)
        self.delivery.apply_filter()
