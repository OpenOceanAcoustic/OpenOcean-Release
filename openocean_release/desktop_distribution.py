"""Artifact review widgets shared by build results and local distribution."""

from pathlib import Path, PurePosixPath

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QLabel, QPlainTextEdit,
                               QSizePolicy, QStackedWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)
from qfluentwidgets import CheckBox, LineEdit, SegmentedWidget, StrongBodyLabel, TogglePushButton

from .desktop_widgets import action, card, scroll_area
from .local_build import PRODUCTS, read_json
from .local_distribution import (VERSION, artifact_products, assemble_distribution, load_artifacts,
                                 matlab_installer, plan_distribution)


KINDS = {"c": "C SDK", "cpp": "C++ SDK", "sdk": "SDK", "cli": "命令行",
         "python": "Python wheel", "python-offline": "Python 离线包",
         "wasm": "WASM", "matlab": "MATLAB", "docs": "文档"}
MODEL_NAMES = {"ram": "RAM", "ramgeo": "RAMGeo", "rams": "RAMS", "kraken": "Kraken", "krakenc": "Krakenc",
               "2d": "Bellhop2D", "nx2d": "BellhopNx2D", "3d": "Bellhop3D", "oast": "OAST", "couple": "Couple"}
DATA = Qt.ItemDataRole.UserRole


def artifact_labels(data):
    host = data.get("host", "")
    platform = "Windows" if host.startswith("windows") else "Linux" if host.startswith("linux") else ""
    compiler = ("MSVC" if host.endswith("-msvc") else "UCRT64" if host.endswith("-ucrt")
                else data.get("compiler", "") or host)
    models = "、".join(MODEL_NAMES.get(name, name) for name in data.get("models", ()) if name != "none")
    role = data.get("role", "")
    family = PRODUCTS.get(role, role).removeprefix("OpenOcean-Field-")
    product = " / ".join(filter(None, (family, models)))
    kinds = data.get("kind", "")
    category = " / ".join(filter(None, (KINDS.get(kinds, kinds), data.get("linkage", ""))))
    return platform, compiler, product, category


class ArtifactTable(QWidget):
    def __init__(self, *, selectable=False, delivery=False):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.filter = LineEdit()
        self.filter.setPlaceholderText("筛选平台、编译器、模型或产物类型")
        self.filter.setClearButtonEnabled(True)
        layout.addWidget(self.filter)
        self.tree = QTreeWidget()
        self.allowed_ids = None
        self.delivery = delivery
        self.tree.setObjectName("artifactTable")
        self.tree.setHeaderLabels(("目标" if delivery else "平台", "编译器", "库 / 模型", "类型 / 链接",
                                   "文件名" if delivery else "文件 / 路径", "大小", "状态"))
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setRootIsDecorated(selectable)
        header = self.tree.header()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        for column, width in ((0, 104), (1, 82), (2, 146), (3, 120), (5, 77), (6, 88)):
            header.resizeSection(column, width)
        if delivery:
            self.tree.setColumnHidden(1, True)
            self.tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
            header.setStretchLastSection(False)
            for column, width in ((0, 132), (2, 138), (3, 112), (5, 68), (6, 74)):
                header.resizeSection(column, width)
        layout.addWidget(self.tree, 1)
        self.filter.textChanged.connect(self.apply_filter)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.delivery:
            width = event.size().width()
            self.tree.setColumnHidden(2, width < 630)
            self.tree.setColumnHidden(5, width < 740)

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
            allowed = self.allowed_ids is None or row.data(0, DATA) in self.allowed_ids
            row.setHidden(not allowed or not (child_matches or all(word in text for word in words)))

    def add(self, data, path, size=None, status="", *, parent=None, payload=None, selected=None):
        platform, compiler, product, category = artifact_labels(data)
        target = " / ".join(filter(None, (platform, compiler)))
        if self.delivery and platform and compiler:
            platform = f"{'Win' if platform == 'Windows' else platform} / {compiler}"
        item = QTreeWidgetItem((platform, compiler, product, category, str(path),
                               "" if size is None else f"{size / 1024**2:,.2f} MiB", status))
        item.setToolTip(0, target)
        item.setToolTip(4, str(path))
        item.setToolTip(2, item.text(2))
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
        self.failures = []
        self.delivering = False
        self.version_edited = False
        self.import_mode = True
        self.preview_timer = QTimer(self, singleShot=True, interval=180)
        self.preview_timer.timeout.connect(self.preview)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        products, product_layout = card()
        products.setMinimumWidth(0)
        layout.addWidget(products, 1)
        sources = QHBoxLayout()
        product_layout.addLayout(sources)
        sources.addWidget(StrongBodyLabel("交付成品"))
        self.add_sources = action("导入分发清单")
        self.add_sources.clicked.connect(self.select_sources)
        self.clear_sources = action("清空清单")
        self.clear_sources.clicked.connect(self.reset_sources)
        self.source_summary = QLabel()
        self.source_summary.setObjectName("deliveryCount")
        sources.addWidget(self.source_summary)
        sources.addStretch()
        sources.addWidget(self.add_sources)
        sources.addWidget(self.clear_sources)

        self.sidebar = QWidget()
        self.sidebar.setFixedWidth(344)
        sidebar_layout = QVBoxLayout(self.sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(10)
        layout.addWidget(self.sidebar)
        panel = QWidget()
        scroll = scroll_area(panel)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sidebar_layout.addWidget(scroll, 1)
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(0, 0, 6, 0)
        panel_layout.setSpacing(10)
        self.settings, settings = card("交付设置")
        panel_layout.addWidget(self.settings)
        saved = owner.preferences.get("organize", {})
        self.version = LineEdit()
        self.version.setAccessibleName("分发版本号")
        self.version.setPlaceholderText("例如 20261129.1.0.0")
        self.version.setText(saved.get("version") or owner.preferences.get("targets", {}).get("release_version", ""))
        self.version.textEdited.connect(self.mark_version_edited)
        self.output = PathPicker()
        self.output.choose(saved.get("output") or owner.output.path() or "")
        self.mode = SegmentedWidget()
        self.mode.addItem("separate", "保持单包")
        self.mode.addItem("bundle", "合成大包")
        self.mode.addItem("matlab", "MATLAB 交付")
        layout_mode = saved.get("layout")
        self.mode.setCurrentItem(layout_mode if layout_mode in ("separate", "bundle", "matlab") else "separate")
        fields = QFormLayout()
        fields.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        fields.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        fields.addRow("分发版本号", self.version)
        fields.addRow("输出目录", self.output)
        fields.addRow("交付方式", self.mode)
        settings.addLayout(fields)
        self.docs = CheckBox("生成匹配的离线文档")
        self.docs_preference = bool(saved.get("docs", False))
        self.docs.setChecked(self.docs_preference)
        self.docs.toggled.connect(self.update_docs)
        self.doc_scope = QPlainTextEdit(readOnly=True)
        self.doc_scope.setObjectName("deliveryScope")
        self.doc_scope.setAccessibleName("文档范围")
        self.doc_scope.setFixedHeight(86)
        self.docs_options = TogglePushButton("文档设置")
        docs_choice = QWidget()
        docs_layout = QHBoxLayout(docs_choice)
        docs_layout.setContentsMargins(0, 0, 0, 0)
        docs_layout.addWidget(self.docs)
        docs_layout.addWidget(self.docs_options)
        docs_layout.addStretch()
        settings.addWidget(docs_choice)

        self.docs_settings, doc_layout = card("文档设置")
        doc_fields = QFormLayout()
        doc_fields.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        doc_fields.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        doc_layout.addLayout(doc_fields)
        for label, original, files in (
            ("图件目录", owner.figures, False),
            ("文档工作区", owner.docs_workspace, False),
            ("Toolbox 源码覆盖", owner.sources["toolbox"], False),
            ("文档 Python", owner.doc_python, True),
        ):
            field = PathPicker(files=files)
            field.choose(original.edit.currentText())
            field.edit.editTextChanged.connect(original.choose)
            original.edit.editTextChanged.connect(field.choose)
            doc_fields.addRow(label, field)
        panel_layout.addWidget(self.docs_settings)
        self.docs_options.toggled.connect(self.update_details)
        settings.addWidget(self.doc_scope)

        self.verify_options = TogglePushButton("验收设置")
        settings.addWidget(self.verify_options, alignment=Qt.AlignmentFlag.AlignLeft)
        self.verify_settings, verify_layout = card("验收设置")
        panel_layout.addWidget(self.verify_settings)
        self.verify_options.toggled.connect(self.update_details)
        self.verify = SegmentedWidget()
        for key, label in (("none", "关闭"), ("selected", "精选"), ("all", "全量")):
            self.verify.addItem(key, label)
        profile = saved.get("verify")
        self.verify.setCurrentItem(profile if profile in ("selected", "all") else "selected" if profile is True else "none")
        self.specials = LineEdit()
        self.specials.setPlaceholderText("选填，专项 ID 以逗号分隔，如 pec,cuda")
        self.specials.setText(saved.get("specials", ""))
        verify_layout.addWidget(self.verify)
        verify_layout.addWidget(self.specials)
        self.verify_options.setChecked(self.verify.currentRouteKey() != "none")
        self.destination = QLabel(wordWrap=True)
        self.destination.setObjectName("deliveryDestination")
        self.destination.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        self.destination.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        panel_layout.addWidget(self.destination)
        panel_layout.addStretch()

        actions = QHBoxLayout()
        self.execute = action("生成交付包", primary=True, enabled=False)
        self.execute.clicked.connect(self.start)
        self.open_output = action("打开交付目录", enabled=False)
        self.open_output.clicked.connect(lambda: self.owner.open_path(self.saved_plan.destination))
        self.open_package = action("打开基础包", enabled=False)
        self.open_package.clicked.connect(self.open_selected_package)
        self.logs = action("查看构建日志")
        self.logs.clicked.connect(lambda: self.owner.show_results(1))
        self.partial = CheckBox("仅交付已完成项")
        self.partial.toggled.connect(self.schedule_preview)
        self.fetch = action("下载所选 Linux 包")
        self.fetch.clicked.connect(self.download)
        self.fetch.setEnabled(False)
        for button in (self.open_package, self.fetch, self.logs):
            actions.addWidget(button)
        actions.addStretch()
        sidebar_layout.addWidget(self.partial)
        sidebar_layout.addWidget(self.open_output)
        sidebar_layout.addWidget(self.execute)
        self.note = QLabel(wordWrap=True)
        self.note.setObjectName("deliveryNote")
        self.note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        product_layout.addWidget(self.note)
        self.table = ArtifactTable(selectable=True, delivery=True)
        self.delivery = ArtifactTable(selectable=True, delivery=True)
        self.tables = QStackedWidget()
        self.tables.addWidget(self.table)
        self.tables.addWidget(self.delivery)
        product_layout.addWidget(self.tables, 1)
        product_layout.addLayout(actions)
        self.table.tree.itemChanged.connect(self.schedule_preview)
        self.table.tree.currentItemChanged.connect(self.update_row_actions)
        self.table.filter.textChanged.connect(self.update_row_actions)
        self.table.tree.itemDoubleClicked.connect(lambda *_: self.open_selected_package())
        self.mode.currentItemChanged.connect(self.update_mode)
        for signal in (self.version.textChanged, self.mode.currentItemChanged, self.output.edit.editTextChanged,
                       self.verify.currentItemChanged, self.specials.textChanged):
            signal.connect(self.settings_changed)
        for field in (owner.workspace, owner.docs_workspace, owner.doc_python, owner.figures, owner.sources["toolbox"]):
            field.edit.editTextChanged.connect(self.schedule_preview)
        self.update_mode()
        self.update_sources()

    def preferences(self):
        return dict(version=self.version.text(), output=self.output.edit.currentText(), layout=self.mode.currentRouteKey(),
                    docs=self.docs_preference, verify=self.verify.currentRouteKey(), specials=self.specials.text())

    def mark_version_edited(self, *_):
        self.version_edited = True

    def settings_changed(self, *_):
        self.owner.schedule_save()
        self.schedule_preview()

    def update_docs(self, selected):
        self.docs_preference = selected
        self.update_details()
        self.settings_changed()

    def update_mode(self, *_):
        matlab = self.mode.currentRouteKey() == "matlab"
        with QSignalBlocker(self.docs):
            self.docs.setChecked(matlab or self.docs_preference)
        self.docs.setEnabled(not matlab)
        self.table.allowed_ids = {None, *(item.id for item in self.artifacts if matlab_installer(item))} if matlab else None
        self.table.apply_filter()
        self.update_row_actions()
        self.update_details()

    def update_details(self, *_):
        docs = self.docs.isChecked()
        self.docs_options.setVisible(docs)
        self.docs_settings.setVisible(bool(self.artifacts) and docs and self.docs_options.isChecked())
        self.verify_settings.setVisible(bool(self.artifacts) and self.verify_options.isChecked())

    def schedule_preview(self, *_):
        if self.delivering:
            return
        self.saved_plan = None
        self.tables.setCurrentWidget(self.table)
        self.execute.setEnabled(False)
        self.execute.setVisible(self.sidebar.isVisibleTo(self))
        self.open_output.hide()
        self.doc_scope.hide()
        self.preview_timer.start()

    def set_note(self, message):
        self.note.setText(message)
        self.note.setVisible(bool(message))

    def set_import_mode(self, enabled):
        self.import_mode = enabled
        self.update_sources()

    def update_sources(self):
        has_inputs = bool(self.artifacts or self.failures)
        self.sidebar.setVisible(has_inputs)
        self.settings.setVisible(has_inputs)
        self.tables.setVisible(has_inputs)
        self.execute.setVisible(has_inputs)
        self.add_sources.setVisible(self.import_mode)
        self.clear_sources.setVisible(self.import_mode and bool(self.sources))
        self.logs.setVisible(not self.import_mode)
        self.partial.setVisible(bool(self.failures and self.artifacts))
        self.open_package.setVisible(has_inputs)
        self.fetch.setVisible(any(item.remote and not item.source for item in self.artifacts))
        self.source_summary.setText(f"{len(self.artifacts)} 项" if self.sources else "")
        self.update_details()

    def select_sources(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "导入分发清单", "", "分发清单 (manifest.json);;JSON (*.json)")
        if paths:
            self.import_sources(paths)

    def reset_sources(self):
        self.sources.clear()
        self.artifacts.clear()
        self.failures.clear()
        self.version_edited = False
        self.partial.setChecked(False)
        self.table.clear()
        self.update_sources()
        self.schedule_preview()

    def import_sources(self, paths):
        sources = list(dict.fromkeys([*self.sources, *(Path(path).resolve() for path in paths)]))
        try:
            artifacts = load_artifacts(sources)
            versions = {version for path in sources
                        if isinstance(version := read_json(path).get("release_version"), str) and VERSION.fullmatch(version)}
        except (OSError, KeyError, TypeError, ValueError) as error:
            self.preview()
            self.set_note(str(error))
            return
        selected = self.selected()
        previous = {item.id for item in self.artifacts}
        self.sources, self.artifacts = sources, artifacts
        if versions and not self.version_edited:
            self.version.setText(versions.pop() if len(versions) == 1 else "")
        with QSignalBlocker(self.table.tree):
            self.table.clear()
            for item in artifacts:
                status = item.problem()
                name = item.source.name if item.source else PurePosixPath(item.original).name
                row = self.table.add(item.data, name, item.size,
                                     status or ("可选文档" if item.covers else "可用"), payload=item.id,
                                     selected=item.id in selected or (item.id not in previous and not (item.covers or status)))
                row.setToolTip(4, f"{item.manifest}\n{item.original}")
            for name, status in self.failures:
                self.table.add({}, name, status=status)
        self.update_mode()
        self.update_sources()
        self.update_row_actions()
        self.schedule_preview()

    def build_result(self, manifests, failures):
        self.reset_sources()
        self.failures = failures
        self.set_import_mode(False)
        self.import_sources(manifests)

    def current_artifact(self):
        row = self.table.tree.currentItem()
        if row is None or row.isHidden():
            return None
        return next((item for item in self.artifacts if item.id == row.data(0, DATA)), None)

    def update_row_actions(self, *_):
        artifact = self.current_artifact()
        self.fetch.setEnabled(bool(artifact and artifact.remote and not artifact.source))
        self.open_package.setEnabled(bool(artifact and not artifact.problem()))

    def open_selected_package(self):
        artifact = self.current_artifact()
        if artifact and not artifact.problem():
            self.owner.open_path(artifact.source)

    def download(self):
        from .local_ssh import fetch_package
        from .local_windows import fs_path

        artifact = self.current_artifact()
        if not artifact or not artifact.remote or artifact.source:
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
            self.set_note(str(error))
            return
        if self.owner.background("organize-fetch", lambda: fetch_package(plan, task, artifact.remote)):
            self.fetch.setEnabled(False)

    def selected(self):
        tree = self.table.tree
        return {item.data(0, DATA) for index in range(tree.topLevelItemCount())
                if (item := tree.topLevelItem(index)).checkState(0) == Qt.CheckState.Checked}

    def preview(self):
        self.preview_timer.stop()
        if self.delivering:
            return
        self.saved_plan = None
        self.execute.setEnabled(False)
        self.doc_scope.clear()
        self.destination.hide()
        selection = self.selected()
        if self.mode.currentRouteKey() == "matlab":
            selection &= {item.id for item in self.artifacts if matlab_installer(item)}
        self.render_rows(selection)
        self.doc_scope.setVisible(self.docs.isChecked() and bool(selection))
        if not self.artifacts:
            self.set_note("本批未生成基础包，请查看构建日志。" if self.failures else
                          "导入 Release 或模型 TUI 生成的 manifest.json。")
            return
        if not self.output.path():
            self.set_note("请选择交付输出目录。")
            return
        if not selection:
            prompt = ("请选择一个完整的 Windows Toolbox .mltbx 安装包。"
                      if self.mode.currentRouteKey() == "matlab" else "请选择要交付的基础包。")
            self.set_note(prompt)
            return
        try:
            if self.docs.isChecked():
                self.show_doc_scope(artifact_products(item.data for item in self.artifacts if item.id in selection))
            plan = plan_distribution(
                self.artifacts, selection, self.version.text().strip(), self.output.path(),
                self.mode.currentRouteKey(), workspace=self.owner.docs_workspace.path() or self.owner.workspace.path(),
                toolbox=self.owner.sources["toolbox"].path(), doc_python=self.owner.doc_python.path(),
                figures=self.owner.figures.path(), docs=self.docs.isChecked(),
                validation="" if self.verify.currentRouteKey() == "none" else self.verify.currentRouteKey(),
                specials=tuple(name.strip() for name in self.specials.text().split(",") if name.strip())
                if self.verify.currentRouteKey() != "none" else ())
        except (OSError, KeyError, TypeError, ValueError) as error:
            self.set_note(str(error))
            return
        self.render_rows(selection, plan.entries)
        output = plan.destination / plan.archive_name if plan.archive_name else plan.destination
        self.destination.setText(str(output))
        self.destination.show()
        messages = []
        if plan.validation:
            from .local_validation import preview_delivery_validation
            try:
                tasks = preview_delivery_validation(plan, plan.entries)
            except (OSError, ValueError) as error:
                self.set_note(str(error))
                return
            messages.append("验收计划\n" + "\n".join(
                f"{item['id']}  {item.get('reason') or '待运行'}" for item in tasks))
        if self.failures and not self.partial.isChecked():
            messages.insert(0, "本批有未完成项。查看日志或勾选「仅交付已完成项」。")
        if not plan.ready:
            blockers = ", ".join(dict.fromkeys(row.status for row in plan.entries
                                                if row.status not in ("就绪", "重复")))
            messages.insert(0, f"请处理清单中的问题：{blockers}。")
        self.saved_plan = plan
        self.execute.setEnabled(plan.ready and (not self.failures or self.partial.isChecked()))
        self.set_note("\n".join(messages))

    def render_rows(self, selection, entries=()):
        artifacts = {item.id: item for item in self.artifacts}
        paths = {row.item.id: row for row in entries}
        tree = self.table.tree
        with QSignalBlocker(tree):
            for index in range(tree.topLevelItemCount()):
                row = tree.topLevelItem(index)
                key = row.data(0, DATA)
                if preview := paths.get(key):
                    row.setText(4, PurePosixPath(preview.path).name)
                    row.setToolTip(4, preview.path)
                    row.setText(6, preview.status)
                elif item := artifacts.get(key):
                    row.setText(4, item.source.name if item.source else PurePosixPath(item.original).name)
                    row.setToolTip(4, f"{item.manifest}\n{item.original}")
                    row.setText(6, item.problem() or ("已选" if key in selection else "未选"))
        self.table.apply_filter()

    def show_doc_scope(self, products):
        from .desktop import LABELS

        ranges = {}
        for product in products:
            role = product["role"]
            model = "、".join(MODEL_NAMES.get(name, name) for name in product["models"] if name != "none")
            modes = set(product["bundle"].split("+"))
            name = model or PRODUCTS.get(role, role).removeprefix("OpenOcean-Field-")
            components = set(product["components"])
            if bundles := modes & {"matlab", "python"}:
                languages = "、".join(LABELS[bundle] for bundle in sorted(bundles))
                extent = f"{languages} · 全部模型 · Standalone / FieldCore"
            elif role == "core" and "runner" in components:
                extent = "命令行 · 全部模型 · FieldCore"
            else:
                route = "FieldCore" if role == "core" or {"fieldcore", "runner"} & components else "Standalone"
                if role == "toolbox" or role != "core" and "fieldcore" in components and components - {"fieldcore"}:
                    route = "Standalone / FieldCore"
                scope = "、".join(LABELS.get(name, name) for name in product["components"])
                link = " / ".join(LABELS[name] for name in product["linkage"] if name in ("static", "shared"))
                extent = " · ".join(filter(None, (scope, route, link)))
            ranges.setdefault(name, set()).add(extent)
        text = "\n\n".join("\n".join((name, *sorted(extents))) for name, extents in ranges.items())
        self.doc_scope.setPlainText(text)

    def start(self):
        if not self.execute.isEnabled():
            return
        self.preview()
        if self.saved_plan and self.execute.isEnabled():
            plan = self.saved_plan
            if self.owner.background("organize", lambda: (plan, assemble_distribution(plan))):
                self.set_delivering(True)
                self.set_note("正在生成交付包和离线文档…" if plan.generate_docs else "正在生成交付包…")
            else:
                self.set_note("当前有任务正在运行，完成后可生成交付包。")

    def set_delivering(self, active):
        self.delivering = active
        for widget in (self.settings, self.docs_settings, self.verify_settings, self.table, self.add_sources,
                       self.clear_sources, self.partial, self.open_package, self.fetch):
            widget.setEnabled(not active)
        self.owner.delivery_source.setEnabled(not active)
        self.owner.edit_build.setEnabled(not active)
        self.execute.setEnabled(False)
        if not active:
            self.update_row_actions()

    def failed(self, error):
        self.set_delivering(False)
        self.preview()
        self.set_note(error)

    def finished(self, plan, result):
        self.set_delivering(False)
        self.saved_plan = plan
        self.delivery.clear()
        root = None
        if plan.archive_name:
            file = result["delivery"][0]
            root = self.delivery.add({}, PurePosixPath(file["path"]).name, file["size"], "已交付")
            root.setToolTip(4, file["path"])
            root.setExpanded(True)
        for file in result["packages"]:
            item = self.delivery.add(file, PurePosixPath(file["path"]).name, file["size"], "已交付", parent=root)
            item.setToolTip(4, file["path"])
        self.open_output.setEnabled(True)
        self.open_output.show()
        self.execute.hide()
        self.destination.setText(str(plan.destination / "manifest.json"))
        self.destination.show()
        self.set_note("")
        self.tables.setCurrentWidget(self.delivery)
        self.delivery.apply_filter()
