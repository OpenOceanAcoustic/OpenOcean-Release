"""Target controls for the existing Release desktop frontend."""

import os
import shutil
import subprocess
from pathlib import Path, PurePosixPath

from PySide6.QtCore import QProcess, QTimer, Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
                               QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QSplitter,
                               QSizePolicy, QStackedWidget, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)
from qfluentwidgets import CaptionLabel, CheckBox, ComboBox, IndeterminateProgressBar, SpinBox, StrongBodyLabel, TogglePushButton

from .desktop_distribution import MODEL_NAMES
from .desktop_widgets import SettingsGroup, action, card, scroll_area
from .local_batch import apply_python_plans, prepare_batch, python_plans, upload_sources
from .local_build import PRODUCTS, detect_msys
from .local_cuda import CUDA_INSTALL_TIMEOUT, CUDA_VERSION
from .local_environment import matching_builds
from .local_msvc import installations
from .local_ssh import LinuxTarget, aliases, endpoint, wsl_distributions
from .local_targets import inspect_target, prepare_target_cuda


TARGETS = {"ucrt64": "本机 UCRT64", "msvc": "本机 MSVC", "linux": "Linux 主机"}
TARGET_NAMES = {"ucrt64": "UCRT64", "msvc": "MSVC", "linux": "Linux"}
PATHS = {"python": "Python", "cuda": "CUDA 开发目录",
         "deps": "第三方 CMake 搜索目录", "node": "Node 构建依赖"}
UCRT_PATHS = {"matlab": "MATLAB EXE", "offline": "Python 离线依赖"}


def combo(form, label, value, choices=()):
    box = QComboBox(editable=True)
    box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    box.setMinimumContentsLength(12)
    box.addItems([str(option) for option in choices])
    box.setEditText(str(value or ""))
    box.lineEdit().setPlaceholderText("自动检测")
    form.addRow(label, box)
    return box


class TargetPane(QWidget):
    def __init__(self, page, target, settings):
        super().__init__()
        self.page, self.target = page, target
        self.report = None
        self.query_status = "未查询"
        self.query_error = ""
        self.revision = 0
        self.products = {}
        self.saved = settings.get("products", {})
        self.overrides = settings.get("sources", {})
        self.options = {}
        self.host = QWidget()
        host_layout = QHBoxLayout(self.host)
        host_layout.setContentsMargins(0, 0, 0, 0)
        host_layout.setSpacing(12)
        host_summary = QWidget()
        host_summary_layout = QVBoxLayout(host_summary)
        host_summary_layout.setContentsMargins(0, 0, 0, 0)
        host_summary_layout.setSpacing(10)
        host_layout.addWidget(host_summary, 1)
        connection, connection_layout = card("连接设置" if target == "linux" else "源码与工作区")
        host_summary_layout.addWidget(connection)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        connection_layout.addLayout(form)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        self.shared_bar, toolbar_content = card()
        toolbar = QHBoxLayout()
        toolbar_content.addLayout(toolbar)
        layout.addWidget(self.shared_bar)
        self.shared = CheckBox("共用产品选择")
        self.shared.setChecked(settings.get("shared", True))
        self.shared.toggled.connect(lambda checked: page.apply_common(self) if checked else page.owner.schedule_save())
        toolbar.addWidget(self.shared)
        if target == "linux":
            hosts = aliases()
            distributions = wsl_distributions()
            self.mode = ComboBox()
            self.mode.addItem("SSH 配置别名", userData="alias")
            self.mode.addItem("IP 地址或主机名", userData="direct")
            if distributions:
                self.mode.addItem("本机 WSL", userData="wsl")
            default_mode = settings.get("mode") or ("alias" if hosts else "direct")
            index = {"alias": 0, "direct": 1, "wsl": 2}.get(default_mode, 1)
            self.mode.setCurrentIndex(index if index < self.mode.count() else 1)
            form.addRow("连接方式", self.mode)
            self.options["alias"] = combo(form, "SSH 别名", settings.get("alias", hosts[0] if hosts else ""), hosts)
            self.options["distribution"] = combo(form, "WSL 发行版",
                                                 settings.get("distribution", distributions[0] if distributions else ""),
                                                 distributions)
            self.options["address"] = combo(form, "地址", settings.get("address"))
            self.options["address"].lineEdit().setPlaceholderText("服务器 IP 或主机名")
            self.options["user"] = combo(form, "用户名", settings.get("user"))
            self.options["user"].lineEdit().setPlaceholderText("服务器账户")
            self.port = SpinBox()
            self.port.setRange(1, 65535)
            self.port.setValue(settings.get("port", 22))
            self.port.setMaximumWidth(116)
            form.addRow("端口", self.port)
        else:
            directory = QLabel(str(page.owner.workspace.path() or ""))
            directory.setWordWrap(True)
            directory.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
            directory.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            page.owner.workspace.edit.editTextChanged.connect(directory.setText)
            row = QWidget()
            path_layout = QHBoxLayout(row)
            path_layout.setContentsMargins(0, 0, 0, 0)
            path_layout.addWidget(directory, 1)
            browse = action("更改")

            def browse_workspace():
                selected = QFileDialog.getExistingDirectory(self, "选择本机源码工作区", directory.text())
                if selected:
                    page.owner.workspace.choose(selected)
                    page.owner.schedule_save()

            browse.clicked.connect(browse_workspace)
            path_layout.addWidget(browse)
            form.addRow("源码工作区", row)

        paths_card, paths_layout = card()
        host_layout.addWidget(paths_card, 1, Qt.AlignmentFlag.AlignTop)
        paths_toggle = CheckBox("显示路径与依赖")
        paths_layout.addWidget(paths_toggle)
        fields = QWidget()
        paths_layout.addWidget(fields)
        details = QFormLayout(fields)
        details.setContentsMargins(0, 0, 0, 0)
        details.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        paths_toggle.toggled.connect(fields.setVisible)
        paths_toggle.setChecked(True)
        if target == "linux":
            self.options["identity"] = combo(details, "SSH 私钥路径（可选）", settings.get("identity"))
            self.options["identity"].lineEdit().setPlaceholderText("使用 OpenSSH 已配置的密钥")
            for key, label in (("release", "Linux Release 源码"), ("workspace", "Linux 源码工作区"),
                               ("work", "Linux 构建目录")):
                self.options[key] = combo(details, label, settings.get(key, ""))
            self.download = CheckBox("下载成功的 Linux 包")
            self.download.setChecked(settings.get("download", True))
            layout.addWidget(self.download)
            self.download.toggled.connect(page.owner.schedule_save)

            def show_connection_fields():
                mode = self.mode.currentData()
                direct = mode == "direct"
                for field, visible in ((self.options["alias"], mode == "alias"), (self.options["address"], direct),
                                       (self.options["user"], direct), (self.port, direct),
                                       (self.options["distribution"], mode == "wsl")):
                    field.setVisible(visible)
                    form.labelForField(field).setVisible(visible)
                identity = self.options["identity"]
                identity.setVisible(mode != "wsl")
                details.labelForField(identity).setVisible(mode != "wsl")

            show_connection_fields()
            self.mode.currentIndexChanged.connect(show_connection_fields)
            self.mode.currentIndexChanged.connect(self.connection_changed)
            self.port.valueChanged.connect(self.connection_changed)
            for key in ("alias", "address", "user", "identity", "distribution"):
                self.options[key].editTextChanged.connect(self.connection_changed)
        else:
            work = combo(details, "工作目录", settings.get("work"))
            work.lineEdit().setPlaceholderText(str(page.owner.default_work))
            self.options["work"] = work
        if target == "msvc":
            values = installations()
            self.options["visual_studio"] = combo(details, "Visual Studio", settings.get("visual_studio"), values)
        elif target == "ucrt64":
            values = detect_msys()
            self.options["msys"] = combo(details, "MSYS2 根目录", settings.get("msys", page.owner.stored("msys")), values)
        environment = {**PATHS, **UCRT_PATHS} if target == "ucrt64" else PATHS
        defaults = {"matlab": os.getenv("OPENOCEAN_MATLAB") or shutil.which("matlab.exe"),
                    "deps": os.getenv("OPENOCEAN_DEPENDENCY_PREFIX"),
                    "node": os.getenv("OPENOCEAN_NODE_DEPS_ROOT"), "offline": os.getenv("OPENOCEAN_OFFLINE_DEPS")}
        for key, label in environment.items():
            value = settings.get(key, "")
            if key == "cuda":
                # Older configurations did not distinguish discoveries from overrides.
                value = settings.get("cuda_override", "")
            elif key not in settings and (target == "ucrt64" or target == "msvc" and key in defaults):
                value = page.owner.stored(key, defaults.get(key))
            self.options[key] = combo(details, label, value)
        self.cuda_prepare = action(f"准备 CUDA {CUDA_VERSION} 开发组件", enabled=False)
        self.cuda_prepare.clicked.connect(lambda: self.page.prepare_cuda(self))
        details.addRow("", self.cuda_prepare)
        for control in self.options.values():
            control.editTextChanged.connect(self.invalidate)
            control.lineEdit().editingFinished.connect(page.queue_query)
            control.activated.connect(page.queue_query)
        if target == "linux":
            self.mode.activated.connect(page.queue_query)
            self.port.editingFinished.connect(page.queue_query)
        self.summary = QLabel(wordWrap=True)
        self.summary.setObjectName("hostSummary")
        self.summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        self.show_summary("查询后显示实际环境。")
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        environment_card, environment_layout = card("环境检测")
        host_summary_layout.addWidget(environment_card)
        environment_layout.addWidget(self.summary)
        host_summary_layout.addStretch()
        self.models = QTreeWidget()
        self.models.setObjectName("modelTree")
        self.models.setHeaderHidden(True)
        self.models.setAccessibleName("库与模型")
        self.models.setMinimumWidth(156)
        self.models.currentItemChanged.connect(self.focus_model)
        self.models.itemChanged.connect(self.select_model)
        model_panel = QWidget()
        model_layout = QVBoxLayout(model_panel)
        model_layout.setContentsMargins(0, 0, 0, 0)
        model_layout.setSpacing(6)
        model_actions = QHBoxLayout()
        model_actions.addWidget(StrongBodyLabel("库与模型"))
        model_actions.addStretch()
        self.select_all = action("取消全选", enabled=False)
        self.select_all.setMinimumWidth(self.select_all.sizeHint().width())
        self.select_all.setText("全选")
        self.select_all.setToolTip("批量勾选当前主机的库与模型")
        self.select_all.clicked.connect(lambda: self.set_model_selection(not self.all_models_selected()))
        model_actions.addWidget(self.select_all)
        model_layout.addLayout(model_actions)
        model_layout.addWidget(self.models, 1)
        self.editors = QStackedWidget()
        self.model_context = QLabel()
        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.addWidget(self.model_context)
        detail_layout.addWidget(self.editors, 1)
        self.native_split = QSplitter()
        self.native_split.setChildrenCollapsible(False)
        self.native_split.addWidget(model_panel)
        self.native_split.addWidget(detail)
        self.native_split.setStretchFactor(1, 1)
        self.native_split.setSizes((170, 590))
        layout.addWidget(self.native_split, 1)
        self.toolbox_panel = QWidget()
        self.toolbox_layout = QVBoxLayout(self.toolbox_panel)
        self.toolbox_layout.setContentsMargins(0, 4, 0, 0)
        layout.addWidget(self.toolbox_panel)
        self.toolbox_panel.hide()
        if target == "linux":
            self.upload_review, review_layout = card("确认上传范围")
            review_selection = QHBoxLayout()
            review_layout.addLayout(review_selection)
            self.upload_choices = QTreeWidget()
            self.upload_choices.setHeaderLabel("本机源码")
            self.upload_choices.setMaximumHeight(190)
            review_selection.addWidget(self.upload_choices, 1)
            upload_actions = QVBoxLayout()
            review_selection.addLayout(upload_actions)
            self.upload_release = CheckBox("上传配套的 Release")
            self.upload_location = QLabel(wordWrap=True)
            upload_actions.addWidget(self.upload_location)
            upload_actions.addWidget(self.upload_release)
            self.upload_confirm = action("上传所选源码", primary=True)
            self.upload_confirm.clicked.connect(page.confirm_upload)
            upload_actions.addWidget(self.upload_confirm)
            cancel_upload = action("取消")
            cancel_upload.clicked.connect(self.upload_review.hide)
            upload_actions.addWidget(cancel_upload)
            self.upload_review.hide()
            host_summary_layout.insertWidget(host_summary_layout.count() - 1, self.upload_review)

    def focus_model(self, current, _previous):
        if current:
            role, model = current.data(0, Qt.ItemDataRole.UserRole)
            self.editors.setCurrentWidget(self.products[role])
            self.model_context.setText(f"{PRODUCTS[role]} / {model}" if model else PRODUCTS[role])

    def select_model(self, item, _column):
        role, model = item.data(0, Qt.ItemDataRole.UserRole)
        self.set_model_selection(item.checkState(0) == Qt.CheckState.Checked, role=role, model=model)

    def set_model_selection(self, enabled, *, role=None, model=""):
        roles = tuple(key for key in self.products if key != "toolbox") if role is None else (role,)
        for key in roles:
            product = self.products[key]
            controls = {product.models[model]: enabled} if model else dict.fromkeys(product.models.values(), enabled)
            if model and enabled and not product.include.isChecked():
                controls = {box: name == model for name, box in product.models.items()}
            for control, checked in controls.items():
                control.blockSignals(True)
                control.setChecked(checked)
                control.blockSignals(False)
            product.include.blockSignals(True)
            product.include.setChecked(any(box.isChecked() for box in product.models.values()))
            product.include.blockSignals(False)
            product.refresh_options()
        self.page.selection_changed(self, *roles)

    def all_models_selected(self):
        return self.models.topLevelItemCount() > 0 and all(
            self.models.topLevelItem(index).checkState(0) == Qt.CheckState.Checked
            for index in range(self.models.topLevelItemCount())
        )

    def update_select_all(self):
        self.select_all.setEnabled(self.models.topLevelItemCount() > 0)
        self.select_all.setText("取消全选" if self.all_models_selected() else "全选")

    def sync_model_checks(self):
        self.models.blockSignals(True)
        for index in range(self.models.topLevelItemCount()):
            parent = self.models.topLevelItem(index)
            role, _ = parent.data(0, Qt.ItemDataRole.UserRole)
            product = self.products[role]
            included = product.include.isChecked()
            complete = all(box.isChecked() for box in product.models.values())
            parent.setCheckState(0, Qt.CheckState.Unchecked if not included else
                                 Qt.CheckState.Checked if complete else Qt.CheckState.PartiallyChecked)
            for child_index in range(parent.childCount()):
                child = parent.child(child_index)
                _, model = child.data(0, Qt.ItemDataRole.UserRole)
                selected = included and product.models[model].isChecked()
                child.setCheckState(0, Qt.CheckState.Checked if selected else Qt.CheckState.Unchecked)
        self.models.blockSignals(False)
        self.update_select_all()

    def update_model_tree(self):
        previous = self.models.currentItem()
        focused = previous.data(0, Qt.ItemDataRole.UserRole) if previous else None
        self.models.blockSignals(True)
        self.models.clear()
        active = None
        for role, product in self.products.items():
            if role == "toolbox":
                continue
            parent = QTreeWidgetItem((PRODUCTS[role].removeprefix("OpenOcean-Field-"),))
            parent.setData(0, Qt.ItemDataRole.UserRole, (role, ""))
            self.models.addTopLevelItem(parent)
            included = product.include.isChecked()
            selected = [box.isChecked() for box in product.models.values()]
            state = (Qt.CheckState.Unchecked if not included else
                     Qt.CheckState.Checked if all(selected) else Qt.CheckState.PartiallyChecked)
            parent.setCheckState(0, state)
            if focused == (role, ""):
                active = parent
            for model, box in product.models.items():
                if model == "none":
                    continue
                child = QTreeWidgetItem((MODEL_NAMES.get(model, box.text()),))
                child.setData(0, Qt.ItemDataRole.UserRole, (role, model))
                parent.addChild(child)
                child.setCheckState(0, Qt.CheckState.Checked if included and box.isChecked() else Qt.CheckState.Unchecked)
                if focused == (role, model):
                    active = child
            parent.setExpanded(True)
        if active is None and self.models.topLevelItemCount():
            active = self.models.topLevelItem(0)
        if active:
            self.models.setCurrentItem(active)
            self.focus_model(active, None)
        self.native_split.setVisible(self.models.topLevelItemCount() > 0)
        self.models.blockSignals(False)
        self.update_select_all()

    def show_summary(self, text):
        self.summary.setText(text)
        self.summary.setMinimumHeight(self.summary.sizeHint().height())

    def connection_changed(self, *_):
        for key in ("release", "workspace", "work", *PATHS):
            field = self.options.get(key)
            if field:
                field.blockSignals(True)
                field.clear()
                field.blockSignals(False)
        self.overrides = {}
        for saved in self.saved.values():
            for key in ("build_dir", "prefix"):
                saved.pop(key, None)
        for product in self.products.values():
            product.build_dir.choose("")
            product.prefix.choose("")
        self.invalidate()

    def invalidate(self):
        self.revision += 1
        if self.report:
            self.show_summary("配置已变更，请重新查询目标。")
        self.report = None
        self.query_status = "待查询"
        if self.page.owner.plan and any(task["kind"] == "batch-publish" for task in self.page.owner.plan[1]):
            self.page.owner.clear_preview()
        self.page.owner.schedule_save()
        self.page.refresh_steps()

    def values(self):
        self.saved.update({key: widget.preferences() for key, widget in self.products.items()})
        data = {key: widget.currentText().strip() for key, widget in self.options.items()}
        data["cuda_override"] = data.pop("cuda")
        data.update(products=self.saved, sources=self.overrides)
        data["shared"] = self.shared.isChecked()
        if self.target == "linux":
            data["download"] = self.download.isChecked()
            data.update(mode=self.mode.currentData(), port=self.port.value())
        return data

    def inspect(self, build, connection):
        if connection:
            return LinuxTarget(connection).call("inspect", document=build)
        return inspect_target(build)

    def display(self, report, preserve=True):
        from .desktop import ProductOptions

        if self.products and preserve:
            self.saved.update({key: widget.preferences() for key, widget in self.products.items()})
        self.report = report
        self.query_status = "环境已查询"
        self.models.blockSignals(True)
        while self.editors.count():
            previous = self.editors.widget(0)
            self.editors.removeWidget(previous)
            previous.deleteLater()
        while self.toolbox_layout.count():
            self.toolbox_layout.takeAt(0).widget().deleteLater()
        self.products = {}
        for key in (*PATHS, *UCRT_PATHS, "msys", "visual_studio"):
            if key not in self.options:
                continue
            box = self.options[key]
            current = box.currentText().strip()
            options = report.get("candidates", {}).get(key, ())
            box.blockSignals(True)
            box.clear()
            box.addItems([str(value) for value in options])
            box.setEditText(current or (str(options[0]) if len(options) == 1 and key != "cuda" else ""))
            if key == "cuda":
                selected = report.get("cuda_selected") or {}
                box.lineEdit().setPlaceholderText(selected.get("root", "自动检测 NVIDIA CUDA 开发目录"))
            box.blockSignals(False)
        for role, info in report["roles"].items():
            if "asset" not in info:
                continue
            picker = ProductOptions(role, info["asset"])
            picker.environment = info.get("errors", {}).copy()
            for key in ("python", "provider_python", "package_python"):
                picker.environment.pop(key, None)
            if self.target == "msvc":
                picker.environment["unsupported"] = {"wasm": "WASM 使用现有 Emscripten 构建入口。"}
            picker.directory_settings.setVisible(self.page.options_toggle.isChecked())
            self.page.options_toggle.toggled.connect(picker.directory_settings.setVisible)
            picker.remote_paths = self.target == "linux"
            build_path = PurePosixPath if picker.remote_paths else Path
            picker.records = {build_path(path): records for path, records in report["records"].get(role, {}).items()}
            picker.record_host = report["host"]
            presets = self.saved.get(role, {})
            if self.shared.isChecked():
                presets = {**presets, **self.page.common_products.get(role, {})}
            picker.restore_preferences(presets, lambda *_args, key=role: self.page.selection_changed(self, key))
            self.products[role] = picker
            if role == "toolbox":
                self.toolbox_layout.addWidget(picker)
            else:
                self.editors.addWidget(picker)
        self.toolbox_panel.setVisible("toolbox" in self.products)
        self.update_model_tree()
        self.refresh_modes()
        tools = report["tools"]
        workspace = report.get("workspace", "")
        missing = [PRODUCTS[role] for role, row in report["roles"].items() if row["status"] != "ready"]
        label = "  /  ".join(str(tools[key]["version"]) for key in ("cmake", "ninja") if key in tools)
        gpu = report.get("cuda_runtime") or "未检测到设备"
        cuda = ("\n".join(f"CUDA Toolkit · {sdk['version']} · {sdk['root']}" for sdk in report.get("cuda", ()))
                or report.get("cuda_error") or "读取声明 CUDA 能力的源码后可检查 Toolkit")
        machine = report.get("machine", {})
        message = ["  ".join(filter(None, (machine.get("hostname"), report.get("host")))),
                   "源码工作区  " + str(workspace), "构建目录  " + str(report.get("work", "")),
                   label, cuda, "CUDA 设备 · " + gpu]
        if missing:
            remedy = "上传源码或调整 Linux 工作区" if self.target == "linux" else "打开「本机源码与分支」"
            message.append("缺少源码 · " + "、".join(missing) + "。可" + remedy + "。")
        self.show_summary("\n".join(line for line in message if line))

    def refresh_modes(self):
        for picker in self.products.values():
            only = self.page.owner.kind.currentRouteKey() == "package-only"
            picker.display_settings = (only, None, self.page.owner.config.currentText())
            picker.refresh_options()

    def selections(self, only, configuration):
        if self.report is None:
            raise ValueError(f"请先查询 {TARGETS[self.target]}。")
        selected = []
        for role, widget in self.products.items():
            if role == "toolbox":
                continue
            row = widget.preferences()
            if not row["include"]:
                continue
            errors = [reason for control, reason in widget.option_errors(only).items() if control.isChecked()]
            if errors:
                raise ValueError(PRODUCTS[role] + "\n" + "\n".join(errors))
            if not all(row[key] for key in ("components", "models", "linkage")):
                raise ValueError(f"{PRODUCTS[role]} 需要选择组件、模型和链接类型。")
            build, prefix = row["build_dir"], row["prefix"]
            if only and not build:
                matches = matching_builds(widget.records, row["components"], row["models"], row["linkage"],
                                          configuration, row["cuda"])
                if len(matches) == 1:
                    selected_path, selected_prefix = next(iter(matches.items()))
                    build, prefix = selected_path.as_posix(), selected_prefix.as_posix()
                elif len(matches) > 1:
                    raise ValueError("存在多个匹配的构建目录，请指定其中一个。\n" + "\n".join(map(str, matches)))
            selected.append(dict(role=role, components=row["components"], models=row["models"], linkage=row["linkage"],
                                 device="cuda" if row["cuda"] else "cpu", docs=False, build=build, prefix=prefix,
                                 bundle="+".join(name for name in ("matlab", "python") if row.get(name + "_bundle"))))
        return selected

    def integrations(self, only):
        picker = self.products.get("toolbox")
        if picker is None:
            return []
        preferences = picker.preferences()
        if not preferences["include"]:
            return []
        errors = [reason for control, reason in picker.option_errors(only).items() if control.isChecked()]
        if errors:
            raise ValueError(PRODUCTS["toolbox"] + "\n" + "\n".join(errors))
        return [choice for choice, selected in (
            ("matlab-interface", "matlab" in preferences["components"]),
            ("matlab", preferences["matlab_bundle"]),
            ("python-wheel", "python" in preferences["components"]),
            ("python", preferences["python_bundle"]),
        ) if selected]


class TargetsPage(QWidget):
    def __init__(self, owner, settings):
        super().__init__()
        self.owner = owner
        self.common_products = settings.get("common", owner.product_preferences).copy()
        self.panes, self.enable = {}, {}
        self.host_status = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        content = QWidget()
        self.content_scroll = scroll_area(content)
        self.content_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.content_scroll, 1)
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 6, 0)
        body.setSpacing(12)
        host_settings = SettingsGroup()
        body.addWidget(host_settings)
        host_choices = QWidget()
        choices = QHBoxLayout(host_choices)
        choices.setContentsMargins(0, 0, 0, 0)
        host_details = QVBoxLayout()
        host_details.setContentsMargins(0, 0, 0, 0)
        self.settings_host = ComboBox()
        self.tabs = QTabWidget()
        self.tabs.setObjectName("targetTabs")
        approved = settings.get("enabled", ["ucrt64"])
        for index, (target, label) in enumerate(TARGETS.items()):
            row = QWidget()
            controls = QHBoxLayout(row)
            controls.setContentsMargins(0, 0, 0, 0)
            controls.setSpacing(12)
            check = CheckBox(label)
            check.setAccessibleName(f"加入本次构建 {TARGET_NAMES[target]}")
            check.setToolTip(check.accessibleName())
            check.setChecked(target in approved)
            controls.addWidget(check)
            self.enable[target] = check
            status = CaptionLabel("未查询")
            self.host_status[target] = status
            status.setMinimumWidth(58)
            controls.addWidget(status)
            choices.addWidget(row)
            self.settings_host.addItem(label)
            check.toggled.connect(lambda on, key=index: self.target_selected(key, on))
            pane = TargetPane(self, target, settings.get(target, {}))
            self.panes[target] = pane
            host_details.addWidget(pane.host)
            self.tabs.addTab(pane, label)
        choices.addStretch()
        query = action("重新查询")
        query.clicked.connect(self.query)
        choices.addWidget(query)
        self.options_toggle = TogglePushButton("构建选项")
        self.options_toggle.setToolTip("源码路径、工具链和构建命令")
        choices.addWidget(self.options_toggle)
        host_settings.add_row("构建主机", host_choices, wide=True)

        self.options_panel = QWidget()
        advanced_layout = QVBoxLayout(self.options_panel)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(10)
        body.addWidget(self.options_panel)
        self.options_panel.hide()
        self.options_toggle.toggled.connect(self.options_panel.setVisible)
        advanced = SettingsGroup()
        advanced_layout.addWidget(advanced)
        source_controls = QWidget()
        source_actions = QHBoxLayout(source_controls)
        source_actions.setContentsMargins(0, 0, 0, 0)
        source_actions.addWidget(self.settings_host)
        sources = action("本机源码与分支")
        sources.clicked.connect(owner.show_sources)
        source_actions.addWidget(sources)
        self.upload_button = action("上传到 Linux")
        self.upload_button.clicked.connect(self.upload)
        source_actions.addWidget(self.upload_button)
        self.command_button = action("查看终端命令")
        self.command_button.clicked.connect(lambda: self.preview(plan_only=True))
        source_actions.addWidget(self.command_button)
        source_actions.addStretch()
        advanced.add_row("主机配置", source_controls, wide=True)

        config_control = QWidget()
        build_form = QHBoxLayout(config_control)
        build_form.setContentsMargins(0, 0, 0, 0)
        build_form.addWidget(owner.kind)
        build_form.addWidget(owner.config)
        build_form.addWidget(owner.jobs)
        build_form.addWidget(QLabel("线程"))
        self.sync_button = action("同步当前产品选择")
        self.sync_button.clicked.connect(self.copy_selection)
        build_form.addWidget(self.sync_button)
        build_form.addStretch()
        advanced.add_row("构建配置", config_control, wide=True)
        advanced.add_row("基础包目录", owner.output, wide=True)
        advanced_layout.addLayout(host_details)
        self.settings_host.setCurrentIndex(next((i for i, key in enumerate(TARGETS) if key in approved), 0))
        self.settings_host.currentIndexChanged.connect(self.show_host_settings)
        self.show_host_settings(self.settings_host.currentIndex())

        self.host_note = QLabel(wordWrap=True)
        self.host_note.setObjectName("componentAvailability")
        body.addWidget(self.host_note)
        self.model_view = QStackedWidget()
        self.model_view.setMinimumHeight(260)
        self.model_view.addWidget(self.tabs)
        self.waiting_for_models = QWidget()
        empty_layout = QVBoxLayout(self.waiting_for_models)
        empty_layout.setContentsMargins(0, 0, 0, 0)
        waiting, waiting_layout = card("模型与组件")
        empty_layout.addWidget(waiting)
        empty_layout.addStretch()
        self.empty_models = QLabel(wordWrap=True)
        waiting_layout.addWidget(self.empty_models)
        self.query_progress = IndeterminateProgressBar(start=False)
        self.query_progress.setMaximumWidth(320)
        self.query_progress.setAccessibleName("查询构建主机")
        waiting_layout.addWidget(self.query_progress)
        self.model_view.addWidget(self.waiting_for_models)
        body.addWidget(self.model_view, 1)
        self.build_button = action("构建基础包", primary=True)
        self.build_button.clicked.connect(lambda: self.preview())
        layout.addWidget(self.build_button, alignment=Qt.AlignmentFlag.AlignRight)
        self.start_when_ready = False
        self.query_timer = QTimer(self, singleShot=True, interval=220)
        self.query_timer.timeout.connect(lambda: self.query(missing_only=True))
        self.owner.kind.currentItemChanged.connect(self.refresh_modes)
        self.owner.config.currentIndexChanged.connect(self.refresh_modes)
        self.refresh_modes()

    def show_host_settings(self, index):
        for offset, pane in enumerate(self.panes.values()):
            pane.host.setVisible(index == offset)

    def target_selected(self, index, checked):
        if checked:
            self.settings_host.setCurrentIndex(index)
            self.queue_query()
        elif self.settings_host.currentIndex() == index:
            active = next((offset for offset, key in enumerate(TARGETS) if self.enable[key].isChecked()), index)
            self.settings_host.setCurrentIndex(active)
        self.refresh_steps()
        self.owner.schedule_save()

    def refresh_steps(self):
        enabled = self.enabled()
        available = bool(enabled) and all(self.panes[key].report and self.panes[key].products for key in enabled)
        self.build_button.setEnabled(available)
        self.command_button.setEnabled(available)
        self.sync_button.setVisible(len(enabled) > 1)
        self.upload_button.setEnabled("linux" in enabled and self.owner.kind.currentRouteKey() != "package-only")
        for key, pane in self.panes.items():
            report = pane.report or {}
            pane.shared_bar.setVisible(len(enabled) > 1)
            pane.cuda_prepare.setEnabled(key in enabled and self.owner.kind.currentRouteKey() != "package-only"
                                         and report.get("cuda_can_prepare", False)
                                         and not pane.options["cuda"].currentText().strip())
        for index, key in enumerate(TARGETS):
            pane = self.panes[key]
            self.tabs.setTabVisible(index, key in enabled)
            self.tabs.setTabEnabled(index, key in enabled and bool(pane.report and pane.products))
        first = next((index for index in range(self.tabs.count()) if self.tabs.isTabEnabled(index)), None)
        if first is not None and not self.tabs.isTabEnabled(self.tabs.currentIndex()):
            self.tabs.setCurrentIndex(first)
        self.model_view.setCurrentWidget(self.tabs if first is not None else self.waiting_for_models)
        for key, pane in self.panes.items():
            self.host_status[key].setText(pane.query_status)
        issues = [f"{TARGET_NAMES[key]}　{pane.query_error}"
                  for key in enabled if (pane := self.panes[key]).query_status == "查询失败"]
        issues.extend(f"{TARGET_NAMES[key]}　工作区内没有可构建的模型库，请检查构建选项中的源码路径。"
                      for key in enabled if self.panes[key].report and not self.panes[key].products)
        querying = any(self.panes[key].query_status == "查询中" for key in enabled)
        pending = "正在确认主机和构建工具。" if querying else "等待查询主机。"
        message = "\n".join(issues) or (pending if enabled else "请选择构建主机。")
        self.empty_models.setText(message)
        self.host_note.setText(message)
        self.host_note.setVisible(first is not None and not available)
        show_progress = querying and first is None
        self.query_progress.setVisible(show_progress)
        if show_progress and not self.query_progress.isStarted():
            self.query_progress.start()
        elif not show_progress and self.query_progress.isStarted():
            self.query_progress.stop()
        self.refresh_summary()

    def queue_query(self, *_):
        if self.enabled():
            self.query_timer.start()

    def refresh_modes(self):
        self.owner.jobs.setEnabled(self.owner.kind.currentRouteKey() != "package-only")
        for pane in self.panes.values():
            pane.refresh_modes()
        self.refresh_steps()

    def preferences(self):
        return {**{key: pane.values() for key, pane in self.panes.items()}, "common": self.common_products,
                "enabled": self.enabled()}

    def local_sources(self):
        return {role: str(row.path) for role, row in self.owner.current_sources().items() if row.status == "ready"}

    def local_sources_changed(self, *_):
        for key in ("ucrt64", "msvc"):
            self.panes[key].invalidate()
        self.owner.docs_workspace.suggest(self.owner.workspace.path())
        if self.owner.source_dialog.isVisible():
            self.owner.refresh_sources()

    def configuration(self, key):
        pane = self.panes[key]
        saved = pane.values()
        if key == "linux":
            fields = {"direct": ("identity", "address", "user", "port"), "alias": ("identity", "alias"),
                      "wsl": ("distribution",)}[saved["mode"]]
            connection = {name: saved[name] for name in ("mode", "release", *fields)}
            build = dict(workspace=saved["workspace"], work=saved["work"], sources=saved["sources"])
        else:
            connection = None
            work = saved["work"] or str(self.owner.default_work)
            overrides = {role: str(path) for role, field in self.owner.sources.items() if (path := field.path())}
            build = dict(workspace=str(self.owner.workspace.path() or Path.cwd()), work=work, sources=overrides,
                         msys=saved.get("msys", ""),
                         visual_studio=saved.get("visual_studio", ""))
        paths = {name: saved[name] for name in (*PATHS, *UCRT_PATHS) if saved.get(name)}
        if saved["cuda_override"]:
            paths["cuda"] = saved["cuda_override"]
        build.update(toolchain=key, paths=paths, configuration=self.owner.config.currentText(), jobs=self.owner.jobs.value(),
                     package_only=self.owner.kind.currentRouteKey() == "package-only")
        return build, connection

    def enabled(self):
        return [key for key, item in self.enable.items() if item.isChecked()]

    def distribution_summary(self):
        from .desktop import LABELS

        enabled = self.enabled()
        if not enabled:
            return "请先选择构建主机。"
        configurations = {}
        for key in enabled:
            pane = self.panes[key]
            picks = {role: widget.preferences() for role, widget in pane.products.items()}
            for role, pick in picks.items():
                if not pick["include"]:
                    continue
                chosen_models = ", ".join(MODEL_NAMES.get(model, model) for model in pick["models"] if model != "none")
                linkages = " + ".join(LABELS[kind] for kind in pick["linkage"] if kind in LABELS)
                product = chosen_models or PRODUCTS[role]
                if linkages:
                    product += "  " + linkages
                options = " / ".join(LABELS.get(name, name) for name in pick["components"])
                if pick["components"]:
                    options += " · " + ("CUDA" if pick["cuda"] else "CPU")
                configurations.setdefault((product, options), []).append(TARGET_NAMES[key])
        hosts = " / ".join(TARGET_NAMES[key] for key in enabled)
        lines = ["\n".join(filter(None, (product, options, " / ".join(keys) if len(keys) < len(enabled) else "")))
                 for (product, options), keys in configurations.items()]
        return hosts + "\n\n" + ("\n\n".join(lines) if lines else "尚未选择产物。")

    def refresh_summary(self):
        if hasattr(self, "build_button"):
            only = self.owner.kind.currentRouteKey() == "package-only"
            integrates = any(picker.preferences()["include"]
                             for key in self.enabled() if (picker := self.panes[key].products.get("toolbox")))
            self.build_button.setText(("组装已登记产物" if only else "执行构建与打包") if integrates
                                      else ("重打基础包" if only else "构建基础包"))
        if hasattr(self.owner, "summary_text"):
            self.owner.refresh_build_summary()

    def query(self, *, missing_only=False):
        keys = [key for key in self.enabled() if not missing_only or self.panes[key].report is None]
        if not keys:
            if not missing_only:
                self.owner.alert("请选择构建目标。")
            return
        if getattr(self.owner, "querying", False) or self.owner.process.state() != QProcess.ProcessState.NotRunning:
            return
        configurations = {key: self.configuration(key) for key in keys}
        revisions = {key: self.panes[key].revision for key in keys}
        for key in keys:
            self.panes[key].report = None
            self.panes[key].query_status = "查询中"
            self.panes[key].show_summary("正在查询…")
        self.refresh_steps()

        def inspect_all():
            result = {}
            for key, (build, connection) in configurations.items():
                label = TARGETS[key]
                machine = None
                try:
                    if connection:
                        label = endpoint(connection)[2]
                    self.owner.activity("主机查询", f"{label}  开始读取构建环境")
                    if connection:
                        bootstrap = LinuxTarget({**connection, "release": "/"})
                        machine = bootstrap.discover({**build, "release": connection["release"]})
                        transport = "WSL" if connection["mode"] == "wsl" else "SSH"
                        self.owner.activity(transport, f"{label}  已连接 {machine['hostname']} ({machine['system']} {machine['architecture']})")
                        if machine["system"] != "Linux":
                            raise ValueError("当前构建入口需要 Linux。")
                        connection["release"] = machine["release"]
                        build.update(workspace=machine["workspace"], work=machine["work"])
                        if not machine["release_ready"]:
                            raise ValueError("已连接主机，未发现 Release 入口。请指定远端源码或上传 Release。")
                    info = self.panes[key].inspect(build, connection)
                    if machine:
                        info["machine"] = machine
                    ready = [PRODUCTS[role] for role, row in info["roles"].items() if "asset" in row]
                    self.owner.activity("环境", f"{label}  已识别 {len(ready)} 个源码库"
                                        + (f"  {', '.join(ready)}" if ready else ""))
                    for name, tool in info["tools"].items():
                        if name != "nvidia-smi":
                            self.owner.activity("工具", f"{label}  {name}  {tool['version']}  {tool['path']}")
                    for name in ("python", "cuda"):
                        candidates = info.get("candidates", {}).get(name, [])
                        if build["paths"].get(name):
                            self.owner.activity("依赖", f"{label}  {PATHS[name]}  {build['paths'][name]}")
                        elif len(candidates) == 1:
                            self.owner.activity("自动填充", f"{label}  {PATHS[name]}  {candidates[0]}")
                        elif candidates:
                            self.owner.activity("依赖", f"{label}  {PATHS[name]} 有 {len(candidates)} 个候选")
                    for note in info.get("notes", ()):
                        self.owner.activity("环境", f"{label}  {note}")
                    for role, row in info["roles"].items():
                        if not row.get("asset"):
                            continue
                        errors = row.get("errors", {})
                        for name in ("common", "native", "cuda", "core"):
                            reason = errors.get(name)
                            if reason:
                                self.owner.activity("选项受限", f"{label} · {PRODUCTS[role]}  {reason}")
                    result[key] = build, connection, info, machine, "", revisions[key]
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                    self.owner.activity("查询失败", f"{label}  {error}")
                    details = str(error) or type(error).__name__
                    result[key] = build, connection, None, machine, details, revisions[key]
            return result

        self.owner.background("target-inspect", inspect_all)

    def prepare_cuda(self, pane):
        build, connection = self.configuration(pane.target)
        label = endpoint(connection)[2] if connection else TARGETS[pane.target]
        answer = QMessageBox.question(
            self, "准备 CUDA 开发依赖",
            f"在 {label} 的 Release 隔离目录安装 NVIDIA CUDA {CUDA_VERSION} 头文件和 NVRTC？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.owner.activity("CUDA 依赖", f"{label} · 准备 NVIDIA CUDA {CUDA_VERSION}")
        self.owner.background("target-cuda-install", lambda: (
            LinuxTarget(connection).call("cuda-install", document=build, timeout=CUDA_INSTALL_TIMEOUT + 120)
            if connection else prepare_target_cuda(build)))

    def update_reports(self, reports):
        for key, (build, connection, info, machine, error, revision) in reports.items():
            pane = self.panes[key]
            if pane.revision != revision:
                continue
            if key == "linux":
                for name, value in (("workspace", build["workspace"]), ("work", build["work"]),
                                    ("release", connection["release"])):
                    field = pane.options[name]
                    field.blockSignals(True)
                    field.clear()
                    if machine and name in ("workspace", "release"):
                        field.addItems(machine["workspaces" if name == "workspace" else "releases"])
                    field.setEditText(value)
                    field.blockSignals(False)
            if error:
                pane.report = None
                pane.query_status = "查询失败"
                pane.query_error = error
                details = [error]
                if machine:
                    details.insert(0, f"{machine['hostname']}  {machine['system']} {machine['architecture']}")
                    details.extend(f"{tool}  {path}" for tool, path in machine["tools"].items() if path)
                pane.show_summary("\n".join(details))
            else:
                pane.display(info)
        self.refresh_steps()
        self.owner.schedule_save()
        self.owner.message.clear()
        if any(self.panes[key].query_status in ("待查询", "未查询") for key in self.enabled()):
            self.queue_query()

    def copy_selection(self):
        pane = self.panes[list(TARGETS)[self.tabs.currentIndex()]]
        if not pane.products:
            self.owner.alert("请先查询并配置任一构建目标。")
            return
        self.common_products = {role: {key: value for key, value in box.preferences().items()
                                       if key not in ("build_dir", "prefix")}
                                for role, box in pane.products.items()}
        for other in self.panes.values():
            if other is not pane:
                for role, values in self.common_products.items():
                    other.saved[role] = values.copy()
                if other.report:
                    other.display(other.report, preserve=False)
        self.owner.schedule_save()
        self.refresh_summary()

    def apply_common(self, pane, roles=None):
        linked_roles = self.common_products if roles is None else roles
        for role in linked_roles:
            picker = pane.products.get(role)
            if not picker:
                continue
            values = self.common_products[role]
            controls = {picker.include: values.get("include", False), picker.cuda: values.get("cuda", False),
                        picker.matlab_bundle: values.get("matlab_bundle", False),
                        picker.python_bundle: values.get("python_bundle", False)}
            for name in ("components", "models", "linkage"):
                if name in values:
                    controls.update({box: choice in values[name] for choice, box in getattr(picker, name).items()})
            for box, selected in controls.items():
                box.blockSignals(True)
                box.setChecked(selected and (not box.isHidden() or box is picker.include))
                box.blockSignals(False)
            picker.refresh_options()
        pane.sync_model_checks()
        self.owner.schedule_save()
        self.refresh_summary()

    def selection_changed(self, pane, *roles):
        pane.sync_model_checks()
        if self.owner.plan and any(task["kind"] == "batch-publish" for task in self.owner.plan[1]):
            self.owner.clear_preview()
        if pane.shared.isChecked():
            for role in roles:
                self.common_products[role] = {key: value for key, value in pane.products[role].preferences().items()
                                              if key not in ("build_dir", "prefix")}
            for other in self.panes.values():
                if other is not pane and other.shared.isChecked():
                    self.apply_common(other, roles)
        self.owner.schedule_save()
        self.refresh_summary()

    def upload(self):
        pane = self.panes["linux"]
        pane.values()
        build, connection = self.configuration("linux")
        if build["package_only"]:
            self.owner.alert("仅打包使用服务器现有源码。")
            return
        if not all((connection["release"], build["work"], build["workspace"])):
            self.owner.alert("先查询 Linux 目标以确定服务器路径。")
            return
        try:
            label = endpoint(connection)[2]
        except ValueError as error:
            self.owner.alert(str(error))
            return
        local = self.local_sources()
        roles = [role for role in local if pane.saved.get(role, self.common_products.get(role, {})).get("include")]
        required = list(roles)
        for role in required:
            preferences = pane.saved.get(role, self.common_products.get(role, {}))
            if "fieldcore" in preferences.get("components", ()) and "core" in local and "core" not in roles:
                roles.append("core")
        pane.upload_choices.clear()
        for role, path in local.items():
            item = QTreeWidgetItem((PRODUCTS[role],))
            item.setData(0, Qt.ItemDataRole.UserRole, role)
            item.setToolTip(0, str(path))
            pane.upload_choices.addTopLevelItem(item)
            item.setCheckState(0, Qt.CheckState.Checked if role in roles else Qt.CheckState.Unchecked)
        pane.upload_release.setChecked(pane.report is None)
        pane.upload_location.setText(f"{label}\n{build['work']}/snapshots/")
        pane.upload_review.show()
        self.options_toggle.setChecked(True)
        self.settings_host.setCurrentIndex(2)
        QTimer.singleShot(0, lambda: self.content_scroll.ensureWidgetVisible(pane.upload_review))

    def confirm_upload(self):
        pane = self.panes["linux"]
        build, connection = self.configuration("linux")
        if build["package_only"] or not all((connection["release"], build["work"], build["workspace"])):
            pane.upload_location.setText("请核对当前构建模式和 Linux 源码路径。")
            return
        local = self.local_sources()
        roles = [item.data(0, Qt.ItemDataRole.UserRole) for index in range(pane.upload_choices.topLevelItemCount())
                 if (item := pane.upload_choices.topLevelItem(index)).checkState(0) == Qt.CheckState.Checked]
        upload_release = pane.upload_release.isChecked()
        if set(roles) - local.keys():
            pane.upload_location.setText("本机源码路径已变更，请重新选择上传范围。")
            return
        if not roles and not upload_release:
            pane.upload_location.setText("请选择要上传的源码。")
            return
        try:
            label = endpoint(connection)[2]
        except ValueError as error:
            pane.upload_location.setText(str(error))
            return
        labels = [PRODUCTS[role] for role in roles]
        if upload_release:
            labels.insert(0, "Release")
        self.owner.activity("源码上传", f"{label}  " + ", ".join(labels))
        self.owner.background("target-upload", lambda: upload_sources(connection, build, local, roles,
                                                                     upload_release=upload_release))

    def upload_done(self, result):
        connection, build = result
        pane = self.panes["linux"]
        pane.upload_review.hide()
        pane.overrides = build["sources"]
        pane.options["release"].setEditText(connection["release"])
        self.enable["linux"].setChecked(True)
        self.query()

    def preview(self, *, plan_only=False):
        from .local_python import python_selected

        if not self.owner.clear_preview():
            return
        try:
            targets = {}
            for key in self.enabled():
                build, connection = self.configuration(key)
                pane = self.panes[key]
                build["products"] = pane.selections(build["package_only"], build["configuration"])
                build["integrations"] = pane.integrations(build["package_only"])
                if build["integrations"]:
                    preferences = pane.products["toolbox"].preferences()
                    build["integration_paths"] = {key: preferences[key] for key in ("build_dir", "prefix")
                                                  if preferences[key]}
                if build["products"] or build["integrations"]:
                    targets[key] = dict(build=build, connection=connection,
                                        download=key != "linux" or self.panes[key].download.isChecked())
            output = self.owner.output.path()
            if not output:
                raise ValueError("请选择分发目录。")
            if not targets:
                raise ValueError("请勾选需要构建的模型和组件。")
        except (OSError, ValueError) as error:
            self.owner.alert(str(error))
            return
        self.start_when_ready = not plan_only
        document = dict(output=str(output), targets=targets)
        if any(python_selected(target["build"]) and not target["build"]["package_only"] for target in targets.values()):
            started = self.owner.background("target-python-plan", lambda: (document, python_plans(document)))
        else:
            started = self.owner.background("target-plan", lambda: prepare_batch(document))
        if started and self.start_when_ready:
            self.owner.set_build_controls_enabled(False)

    def python_plan_done(self, document, plans):
        pending = {key: plan for key, plan in plans.items() if plan["status"] == "install"}
        if pending:
            dialog = QDialog(self)
            dialog.setWindowTitle("准备 Python 构建环境")
            dialog.resize(680, 380)
            layout = QVBoxLayout(dialog)
            layout.addWidget(QLabel("以下依赖用于本批选中的 Python 产物。"))
            details = QPlainTextEdit(readOnly=True)
            for key, plan in pending.items():
                connection = document["targets"][key].get("connection")
                label = endpoint(connection)[2] if connection else TARGETS[key]
                rows = [f"{label} · {plan['destination']}", plan["reason"], plan["installer"],
                        "MSYS2 包  " + "、".join(plan["native"]) if plan["native"] else "",
                        f"pip 安装来源  {plan['pip_index']}" if plan["requirements"] else "",
                        *plan["requirements"]]
                details.appendPlainText("\n".join(filter(None, rows)) + "\n")
            layout.addWidget(details)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
            start = buttons.button(QDialogButtonBox.StandardButton.Ok)
            start.setText("创建环境并安装")
            cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
            cancel.setText("返回")
            cancel.setDefault(True)
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout.addWidget(buttons)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                self.start_when_ready = False
                self.owner.set_build_controls_enabled(True)
                self.owner.message.clear()
                return
            self.owner.background("target-python-install", lambda: apply_python_plans(
                document, plans, install=True, activity=self.owner.activity))
        else:
            self.preview_with_python(apply_python_plans(document, plans, activity=self.owner.activity))

    def preview_with_python(self, document):
        for key, target in document["targets"].items():
            python = target["build"].get("paths", {}).get("python")
            if python:
                field = self.panes[key].options["python"]
                field.blockSignals(True)
                field.setEditText(python)
                field.blockSignals(False)
        self.owner.schedule_save()
        self.owner.background("target-plan", lambda: prepare_batch(document))
