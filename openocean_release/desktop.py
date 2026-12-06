"""PySide6 frontend for the local release tools."""

from __future__ import annotations

import codecs
from datetime import datetime
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys

from PySide6.QtCore import (
    QIODevice, QProcess, QSaveFile, QSettings, QStandardPaths, Qt, QThreadPool, QTimer, QUrl, Signal,
)
from PySide6.QtGui import QColor, QDesktopServices, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QLabel, QMenu,
    QMessageBox, QPlainTextEdit, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)
from qfluentwidgets import (CheckBox, ComboBox, FluentIcon, SegmentedWidget, SpinBox, SwitchButton,
                            StrongBodyLabel, Theme, TitleLabel, TogglePushButton, setTheme, setThemeColor)

from .desktop_widgets import NavigationRail, SHELL_STYLE, SettingsGroup, action, card, scroll_area
from .desktop_distribution import ArtifactTable, OrganizePage, DATA
from .docs import ROOT
from .local_build import PRODUCTS, docs_task, profile_paths, python_candidates, read_json, save_json
from .local_cli import execute_argv, execution_command, new_run
from .local_distribution import expected_artifacts, load_artifacts, package_artifacts
from .local_environment import matching_builds, records_in
from .local_sources import find_sources, git_candidates, remote_branches, source_tasks
from .local_runner import shell_command, write_plan


LABELS = {"cpp": "C++ SDK", "c": "C 接口", "cli": "命令行 EXE", "fieldcore": "FieldCore 接入",
          "runner": "FieldCore Runner", "python": "Python", "matlab": "MATLAB", "wasm": "WASM",
          "static": "Static", "shared": "Shared"}
STATUS = {"waiting": "等待", "running": "执行中", "succeeded": "成功", "failed": "失败",
          "skipped": "跳过", "cancelled": "已取消", "disconnected": "主机连接中断"}
ACTIVITIES = {"target-inspect": "主机查询", "target-upload": "源码上传", "target-cuda-install": "CUDA 依赖",
              "target-python-plan": "Python 依赖检查", "target-python-install": "Python 环境准备",
              "target-plan": "生成构建计划", "target-fetch": "产物下载", "target-cancel": "取消远端任务",
              "organize": "生成交付包", "organize-fetch": "下载基础包"}


class PathPicker(QWidget):
    chosen = Signal()

    def __init__(self, files=False):
        super().__init__()
        self.suggestion = None
        self.edit = QComboBox()
        self.edit.setEditable(True)
        self.edit.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.edit.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        button = action("浏览")
        box = QHBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(self.edit, 1)
        box.addWidget(button)
        button.clicked.connect(lambda: self.browse(files))
        self.edit.activated.connect(lambda _: self.chosen.emit())
        self.edit.lineEdit().editingFinished.connect(self.chosen)

    def browse(self, files):
        base = str(self.path() or "")
        selection = (QFileDialog.getOpenFileName(self, "选择文件", base)[0] if files
                     else QFileDialog.getExistingDirectory(self, "选择目录", base))
        if selection:
            self.edit.setEditText(selection)
            self.chosen.emit()

    def path(self):
        text = self.edit.currentText().strip()
        return Path(text).expanduser().resolve() if text else self.suggestion

    def suggest(self, path, description=""):
        self.suggestion = path
        self.edit.lineEdit().setPlaceholderText(str(path) if path else description)

    def choose(self, value):
        self.edit.setEditText(str(value) if value else "")

    def candidates(self, values, *, choose_one=True):
        value = self.edit.currentText()
        self.edit.clear()
        self.edit.addItems(["", *map(str, values)])
        self.edit.setEditText(value or (str(values[0]) if choose_one and len(values) == 1 else ""))


class BranchPicker(QComboBox):
    requested = Signal(bool)

    def __init__(self, value):
        super().__init__()
        self.loaded = False
        self.loading = False
        self.default_label = "远端默认分支"
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(16)
        self.setMaximumWidth(240)
        self.addItem(self.default_label)
        if isinstance(value, str) and value:
            self.setEditText(value)
        self.setToolTip("展开读取远端分支，也可输入标签或完整提交 ID。")

    def reference(self):
        text = self.currentText().strip()
        return "" if text == self.default_label else text

    def showPopup(self):
        if self.loaded:
            super().showPopup()
        else:
            self.requested.emit(True)

    def set_branches(self, default, branches, open_menu):
        selected = self.reference()
        self.default_label = f"远端默认分支（{default}）" if default else "远端默认分支"
        blocked = self.blockSignals(True)
        self.clear()
        self.addItems([self.default_label, *branches])
        self.setCurrentIndex(max(0, self.findText(selected)))
        if selected and self.currentText() != selected:
            self.setEditText(selected)
        self.blockSignals(blocked)
        self.loaded = True
        self.setToolTip("选择分支，或输入标签或完整提交 ID。")
        if open_menu and (self.hasFocus() or self.lineEdit().hasFocus()):
            super().showPopup()


def buttons_row(values, checked=(), *, control=CheckBox):
    widget = QWidget()
    layout = QHBoxLayout(widget)
    layout.setContentsMargins(0, 0, 0, 0)
    buttons = {}
    for value in values:
        box = control(LABELS.get(value, value))
        box.setChecked(value in checked)
        layout.addWidget(box)
        buttons[value] = box
    layout.addStretch()
    return widget, buttons


def checked(buttons):
    return tuple(value for value, box in buttons.items() if box.isChecked())


class ProductOptions(QWidget):
    def __init__(self, role, cap):
        super().__init__()
        self.role = role
        self.cap = cap
        self.environment = {}
        self.records = {}
        self.display_settings = None
        self.remote_paths = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        options = SettingsGroup("Toolbox 集成打包" if role == "toolbox" else "原生产物")
        layout.addWidget(options)
        self.include = CheckBox("加入本次分发")
        self.include.setParent(options)
        self.include.hide()
        models = tuple(cap["models"]) or ("none",)
        row, self.models = buttons_row(models, models)
        row.setParent(options)
        row.hide()
        row, self.components = buttons_row(key for key in cap["components"] if key not in {"python", "matlab", "wasm"})
        if self.components:
            options.add_row("原生组件", row, FluentIcon.CODE, wide=True)
        row, bindings = buttons_row(key for key in ("python", "matlab", "wasm") if key in cap["components"])
        self.components.update(bindings)
        if bindings:
            if role == "toolbox":
                for key, label in (("matlab", "MATLAB 接口 ZIP"), ("python", "Toolbox Python wheel")):
                    if key in bindings:
                        bindings[key].setText(label)
            options.add_row("接口包" if role == "toolbox" else "语言包", row, FluentIcon.LANGUAGE, wide=True)
        kinds = tuple(cap["linkages"]) or ("none",)
        row, self.linkage = buttons_row(kinds, ("shared",) if "shared" in kinds else kinds[:1], control=TogglePushButton)
        if kinds != ("none",):
            options.add_row("链接类型", row, FluentIcon.LINK, wide=True)
        else:
            row.setParent(options)
            row.hide()
        self.cuda = SwitchButton()
        self.cuda.setOnText("CUDA")
        self.cuda.setOffText("CPU")
        self.cuda.setAccessibleName("CUDA 后端")
        self.cuda.setProperty("optionLabel", "CUDA")
        self.cuda.checkedChanged.connect(self.refresh_options)
        if cap["backends"]["gpu"]:
            options.add_row("CUDA 后端", self.cuda, FluentIcon.SPEED_HIGH)
        else:
            self.cuda.setParent(options)
            self.cuda.hide()
            if cap["backends"]["cpu"]:
                options.add_row("计算后端", QLabel("CPU"), FluentIcon.SPEED_HIGH)
        self.matlab_bundle = CheckBox("完整 .mltbx")
        self.python_bundle = CheckBox("七库 Python 离线包")
        if role == "toolbox":
            options.add_row("MATLAB 集成包", self.matlab_bundle, FluentIcon.APPLICATION)
            options.add_row("Python 集成包", self.python_bundle, FluentIcon.APPLICATION)
        self.build_dir = PathPicker()
        self.prefix = PathPicker()
        self.build_dir.edit.lineEdit().setPlaceholderText("留空使用独立的配置目录")
        self.prefix.edit.lineEdit().setPlaceholderText("留空使用默认安装目录")
        self.directory_settings = storage = SettingsGroup("目录覆盖")
        layout.addWidget(storage)
        storage.add_row("构建目录", self.build_dir, FluentIcon.FOLDER, wide=True)
        storage.add_row("安装目录", self.prefix, FluentIcon.FOLDER, wide=True)
        self.availability = QLabel()
        self.availability.setWordWrap(True)
        self.availability.setObjectName("componentAvailability")
        options.rows.addWidget(self.availability)
        self.availability.hide()
        layout.addStretch()
        self.build_dir.chosen.connect(self.refresh_options)
        boxes = (*self.components.values(), *self.models.values(), *self.linkage.values(),
                 self.matlab_bundle, self.python_bundle)
        for box in boxes:
            box.setProperty("optionLabel", box.text())
            box.toggled.connect(self.refresh_options)

    def option_errors(self, only):
        env = self.environment
        components, models, linkages = (set(checked(buttons)) for buttons in
                                         (self.components, self.models, self.linkage))
        errors = {}
        for name, info in self.cap["components"].items():
            reason = env.get("common") or env.get("unsupported", {}).get(name) or env.get(name if name == "runner" else "")
            if not reason and name == "wasm" and not only:
                supported = set(self.cap["wasmModels"])
                if models - supported:
                    reason = "当前模型没有 WASM 产物：" + "、".join(sorted(models - supported))
                else:
                    reason = next((env.get("wasm", {}).get(model) for model in models
                                   if env.get("wasm", {}).get(model)), "")
            if not reason and not only and name != "wasm":
                reason = env.get("native")
            if not reason and name == "python":
                python_key = ("package_python" if only else "provider_python" if "fieldcore" in components
                              else "python")
                reason = env.get(python_key)
            if not reason and name in {"fieldcore", "runner"} and not only:
                reason = env.get("core")
                if name == "fieldcore" and "python" in components and not reason:
                    reason = env.get("provider_python")
            if not reason and info["linkages"] and linkages and not set(info["linkages"]) & linkages:
                reason = "需要链接类型：" + " / ".join(LABELS[kind] for kind in info["linkages"])
            if reason:
                errors[self.components[name]] = reason
        if self.cap["backends"]["gpu"]:
            cuda = env.get("common") or (env.get("native") or env.get("cuda") if not only else "")
            if not models.intersection(self.cap["backends"]["gpu"]):
                cuda = "CUDA 支持：" + "、".join(self.cap["backends"]["gpu"])
            if cuda:
                errors[self.cuda] = cuda
        if self.role == "toolbox":
            matlab = (env.get("bundles") or errors.get(self.components.get("matlab")) or env.get("matlab_bundle")
                      or (env.get("suite") if not only else ""))
            python = (env.get("bundles") or errors.get(self.components.get("python"))
                      or (env.get("python_suite") if not only else ""))
            if matlab:
                errors[self.matlab_bundle] = matlab
            if python:
                errors[self.python_bundle] = python
        return errors

    def refresh_options(self):
        if self.display_settings is None:
            return
        only, work, config = self.display_settings
        errors = self.option_errors(only)
        controls = (*self.components.values(), self.cuda, self.matlab_bundle, self.python_bundle)
        for box in controls:
            reason = errors.get(box, "")
            label = box.property("optionLabel")
            box.setEnabled(not reason or box.isChecked())
            if box is not self.cuda:
                box.setText(label + ("（不可用）" if reason and box.isChecked() else ""))
            box.setToolTip(reason)
        reasons = [f"{box.property('optionLabel')}：{reason}" for box, reason in errors.items() if box.isVisibleTo(self)]
        self.availability.setText("\n".join(dict.fromkeys(reasons)))
        self.availability.setVisible(bool(reasons))
        components, models, linkage = (checked(group) for group in (self.components, self.models, self.linkage))
        if only:
            matches = matching_builds(self.records, components, models, linkage, config, self.cuda.isChecked())
            selected = self.build_dir.edit.currentText().strip()
            if selected and not self.remote_paths:
                folder = Path(selected).expanduser().resolve()
                direct = {kind: record for kind, record in
                          records_in(folder, getattr(self, "record_host", HOST)).items() if record["role"] == self.role}
                matches.update(matching_builds({folder: direct}, components, models, linkage, config, self.cuda.isChecked()))
            self.build_dir.candidates(list(matches), choose_one=False)
            self.build_dir.suggest(next(iter(matches)) if len(matches) == 1 else None,
                                  "从下拉列表选择已有构建" if matches else "请选择匹配的已登记构建目录")
            if self.remote_paths:
                build = PurePosixPath(selected) if selected else self.build_dir.suggestion
            else:
                build = self.build_dir.path()
            prefix = matches.get(build)
            if prefix and self.remote_paths:
                prefix = PurePosixPath(prefix.as_posix())
            self.prefix.suggest(prefix, "从构建登记自动读取")
        else:
            self.build_dir.candidates([], choose_one=False)
            if os.name == "nt" and not self.remote_paths:
                self.build_dir.suggest(None, "留空使用自动短路径")
                self.prefix.suggest(None, "留空使用自动短路径")
            else:
                build, prefix = self.default_paths(work, config)
                self.build_dir.suggest(build, "选择组件后显示")
                self.prefix.suggest(prefix, "选择组件后显示")

    def default_paths(self, work, config):
        components, models = checked(self.components), checked(self.models)
        if not components or not models or not work:
            return None, None
        return profile_paths(work, self.role, components, models, self.cuda.isChecked(), config)

    def preferences(self):
        components = list(checked(self.components))
        matlab, python = self.matlab_bundle.isChecked(), self.python_bundle.isChecked()
        toolbox = self.role == "toolbox"
        return {
            "include": bool(components or matlab or python) if toolbox else self.include.isChecked(),
            "components": components, **({"integration_selection": True} if toolbox else {}),
            "models": list(checked(self.models)), "linkage": list(checked(self.linkage)),
            "cuda": self.cuda.isChecked(),
            "matlab_bundle": matlab, "python_bundle": python,
            "build_dir": self.build_dir.edit.currentText(), "prefix": self.prefix.edit.currentText(),
        }

    def restore_preferences(self, values, on_change):
        if self.role == "toolbox" and not values.get("integration_selection"):
            values = values.copy() if values.get("include") else {}
            values["components"] = [key for key in values.get("components", ()) if not values.get(key + "_bundle")]
        for name, buttons in (("components", self.components), ("models", self.models), ("linkage", self.linkage)):
            if isinstance(values.get(name), list):
                for key, box in buttons.items():
                    box.setChecked(key in values[name])
            for box in buttons.values():
                box.toggled.connect(on_change)
        switches = [self.include, self.cuda, self.matlab_bundle, self.python_bundle]
        for key, box in zip(("include", "cuda", "matlab_bundle", "python_bundle"), switches):
            applicable = key not in {"matlab_bundle", "python_bundle"} or self.role == "toolbox"
            applicable &= key != "cuda" or bool(self.cap["backends"]["gpu"])
            box.setChecked(applicable and values.get(key) is True)
            signal = box.checkedChanged if box is self.cuda else box.toggled
            signal.connect(on_change)
        for key, field in (("build_dir", self.build_dir), ("prefix", self.prefix)):
            if isinstance(values.get(key), str):
                field.choose(values[key])
            field.edit.editTextChanged.connect(on_change)

class ReleaseWindow(QWidget):
    completed = Signal(str, object, str)
    branches_completed = Signal(str, object, str, bool)
    activity_event = Signal(str, str)

    def __init__(self, workspace=None, figures=None, output=None, doc_python=None, doxygen=None, *, config_path=None):
        super().__init__()
        setTheme(Theme.LIGHT)
        setThemeColor(QColor("#087c83"))
        application_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT
        self.config_path = config_path or application_dir / "config.json"
        self.legacy_settings = QSettings("OpenOcean", "Release")
        self.config_error = ""
        previous_config = None
        if config_path is None:
            config_root = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
            previous_config = Path(config_root) / "OpenOcean/Release/config.json"
        self.preferences = self.load_preferences(previous_config)
        self.path_fields = {}
        self.product_preferences = {
            role: values for role, values in self.preferences.get("products", {}).items()
            if role in PRODUCTS and isinstance(values, dict)
        }
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(350)
        self.save_timer.timeout.connect(self.save_preferences)
        self.setWindowTitle("OpenOcean Release")
        self.setObjectName("releaseShell")
        self.resize(1440, 860)
        self.setMinimumSize(970, 620)
        self.plan = None
        self.run_root = None
        self.log_offset = 0
        self.cancelled = False
        self.build_for_delivery = False
        self.workflow_log = None
        shell = QHBoxLayout(self)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        self.main_nav = NavigationRail("OpenOcean Release", primary=True)
        shell.addWidget(self.main_nav)
        region = QHBoxLayout()
        region.setContentsMargins(0, 0, 0, 0)
        region.setSpacing(0)
        shell.addLayout(region, 1)
        region.addStretch(0)
        self.center_panel = QWidget()
        region.addWidget(self.center_panel, 1)
        region.addStretch(0)
        center = QVBoxLayout(self.center_panel)
        center.setContentsMargins(24, 20, 24, 12)
        center.setSpacing(14)
        self.heading = TitleLabel()
        center.addWidget(self.heading)
        self.pages = QStackedWidget()
        self.pages.setObjectName("pageStack")
        center.addWidget(self.pages, 1)
        self.message = QLabel()
        self.message.setObjectName("notice")
        self.message.setWordWrap(True)
        center.addWidget(self.message)
        self.section_nav = NavigationRail("构建流程")
        shell.addWidget(self.section_nav)
        self.sources = {}
        self.source_refs = {}
        self.source_labels = {}
        self.clone_sources = {}
        self.make_sources(workspace)
        self.output = self.field(None, "output", "分发目录",
                                 output or Path.home() / "Documents/OpenOcean-Releases")
        default_work = Path(QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppLocalDataLocation)) / "work"
        self.default_work = Path(self.stored("work", default_work) or default_work).expanduser().resolve()
        self.make_build_settings()
        self.make_docs(workspace, figures, output, doc_python, doxygen)
        self.make_results()
        self.organize_page = OrganizePage(self)
        from .desktop_targets import TargetsPage
        self.targets_page = TargetsPage(self, self.preferences.get("targets", {}))
        self.make_delivery()
        self.configure_navigation()
        self.pages.setCurrentWidget(self.delivery_page)
        self.update_navigation()
        self.completed.connect(self.background_done)
        self.branches_completed.connect(self.update_remote_branches)
        self.activity_event.connect(self.append_activity)
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(self.process_error)
        self.process.readyReadStandardOutput.connect(self.process_output)
        for field in (self.workspace, *self.sources.values()):
            field.edit.editTextChanged.connect(self.targets_page.local_sources_changed)
        self.timer = QTimer(self, interval=300)
        self.timer.timeout.connect(self.refresh_results)
        self.setStyleSheet(SHELL_STYLE)
        if workspace is not None:
            self.pages.setCurrentWidget(self.docs_page)
        if not self.config_path.exists():
            self.schedule_save()
        if self.config_error:
            self.message.setText(self.config_error)

    def make_delivery(self):
        self.delivery_page = QWidget()
        layout = QVBoxLayout(self.delivery_page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        toolbar = QHBoxLayout()
        layout.addLayout(toolbar)
        self.delivery_source = SegmentedWidget()
        self.delivery_source.setFixedWidth(332)
        self.delivery_source.addItem("source", "从源码构建")
        self.delivery_source.addItem("reuse", "复用已有基础包")
        toolbar.addWidget(self.delivery_source)
        self.edit_build = action("调整构建选择")
        self.edit_build.clicked.connect(self.show_source_setup)
        self.edit_build.hide()
        toolbar.addWidget(self.edit_build)
        toolbar.addStretch()
        tools = action("工具")
        tools.setMenu(QMenu(tools))
        tools.menu().addAction("独立生成离线文档", lambda: self.pages.setCurrentWidget(self.docs_page))
        toolbar.addWidget(tools)
        self.delivery_steps = QStackedWidget()
        choose_source = QLabel("选择产物来源。", alignment=Qt.AlignmentFlag.AlignTop)
        self.delivery_steps.addWidget(choose_source)
        self.delivery_steps.addWidget(self.targets_page)
        self.delivery_steps.addWidget(self.organize_page)
        layout.addWidget(self.delivery_steps, 1)
        self.delivery_source.currentItemChanged.connect(self.change_delivery_source)
        self.pages.addWidget(self.delivery_page)

    def show_source_setup(self):
        self.delivery_steps.setCurrentWidget(self.targets_page)
        self.edit_build.hide()
        self.targets_page.queue_query()

    def set_build_controls_enabled(self, enabled):
        self.delivery_source.setEnabled(enabled)
        self.targets_page.setEnabled(enabled)

    def change_delivery_source(self, route):
        self.organize_page.reset_sources()
        self.organize_page.set_import_mode(route == "reuse")
        if route == "source":
            self.show_source_setup()
        else:
            self.edit_build.hide()
            self.delivery_steps.setCurrentWidget(self.organize_page)

    def configure_navigation(self):
        self.destinations = {
            "delivery": ("创建交付", FluentIcon.FOLDER, self.delivery_page),
            "results": ("任务与日志", FluentIcon.COMMAND_PROMPT, self.results_page),
        }
        for key, (label, icon, widget) in self.destinations.items():
            self.main_nav.add_route(key, label, icon, lambda page=widget: self.pages.setCurrentWidget(page))
        self.section_nav.add_route("docs-input", "文档配置", FluentIcon.SETTING, lambda: self.pages.setCurrentWidget(self.docs_page))
        self.section_nav.add_route("preview", "命令与计划", FluentIcon.VIEW, lambda: self.show_results(0))
        self.section_nav.add_route("terminal", "终端日志", FluentIcon.COMMAND_PROMPT, lambda: self.show_results(1))
        self.section_nav.add_route("artifacts", "分发产物", FluentIcon.FOLDER, lambda: self.show_results(2))
        self.section_nav.add_route("activity", "过程日志", FluentIcon.HISTORY, lambda: self.show_results(3))
        self.summary_card = QFrame()
        self.summary_card.setObjectName("distributionSummary")
        self.summary_card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        summary_layout = QVBoxLayout(self.summary_card)
        summary_layout.setContentsMargins(5, 15, 5, 0)
        summary_layout.setSpacing(8)
        self.summary_title = StrongBodyLabel("构建选择")
        summary_layout.addWidget(self.summary_title)
        self.summary_content = scroll_area()
        summary_layout.addWidget(self.summary_content)
        self.summary_text = QLabel(wordWrap=True)
        self.summary_text.setObjectName("buildSummary")
        self.summary_text.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.summary_content.setWidget(self.summary_text)
        self.section_nav.add_details(self.summary_card)
        self.pages.currentChanged.connect(self.update_navigation)
        self.delivery_steps.currentChanged.connect(self.update_navigation)
        self.result_sections.currentChanged.connect(self.update_navigation)

    def update_navigation(self, _index=None):
        current = self.pages.currentWidget()
        key, label = next(((key, label) for key, (label, _, widget) in self.destinations.items() if widget is current),
                          ("docs", "独立生成离线文档"))
        self.main_nav.select(key)
        self.heading.setText(label)
        self.center_panel.setMaximumWidth(1740 if key == "delivery" else 16777215)
        self.summary_title.setVisible(key != "delivery")
        if key == "delivery":
            building = self.delivery_steps.currentWidget() is self.targets_page
            if building:
                self.section_nav.show_routes("本次构建", ())
                self.summary_card.show()
                self.refresh_build_summary()
            self.section_nav.setVisible(building and self.width() >= 1210)
        elif key == "docs":
            self.summary_card.hide()
            self.section_nav.show_routes("文档流程", ("docs-input", "preview", "activity"))
            self.section_nav.select("docs-input")
        else:
            self.summary_card.setVisible(self.result_sections.currentIndex() == 0 and bool(self.plan)
                                         and any(task["kind"] == "batch-publish" for task in self.plan[1]))
            self.refresh_build_summary()
            routes = ("preview", "terminal", "artifacts", "activity")
            self.section_nav.show_routes("任务视图", routes)
            self.section_nav.select(routes[self.result_sections.currentIndex()])
        if key != "delivery":
            self.section_nav.show()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if (hasattr(self, "delivery_steps") and self.pages.currentWidget() is self.delivery_page
                and self.delivery_steps.currentWidget() is self.targets_page):
            self.section_nav.setVisible(event.size().width() >= 1210)

    def refresh_build_summary(self):
        self.summary_text.setText(self.targets_page.distribution_summary())
        height = self.summary_text.heightForWidth(186)
        self.summary_text.setMinimumHeight(max(0, height))
        self.summary_content.setFixedHeight(min(240, max(50, height + 14)))

    def show_results(self, index):
        self.result_sections.setCurrentIndex(index)
        self.pages.setCurrentWidget(self.results_page)

    def activity(self, stage, message):
        self.activity_event.emit(stage, message)

    def append_activity(self, stage, message):
        now = datetime.now().strftime("%H:%M:%S")
        line = f"[{now}] [{stage}] {message}"
        self.activity_log.appendPlainText(line)
        if self.workflow_log:
            try:
                with self.workflow_log.open("a", encoding="utf-8") as file:
                    file.write(line + "\n")
            except OSError as error:
                self.workflow_log = None
                self.activity_log.appendPlainText(f"[{now}] [日志] 写入失败  {error}")

    def process_output(self):
        output = bytes(self.process.readAllStandardOutput()).decode("utf-8", errors="replace").strip()
        if output:
            self.log.appendPlainText(output)
            self.activity("执行入口", output)

    def load_preferences(self, previous_config=None):
        for path in (self.config_path, previous_config):
            if path is None:
                continue
            try:
                saved = read_json(path)
                if not isinstance(saved, dict) or saved.get("version") != 1:
                    raise ValueError("不支持的配置格式。")
                return {key: saved[key] for key in ("paths", "build", "products", "refs", "targets", "organize")
                        if isinstance(saved.get(key), dict)}
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as error:
                self.config_error = f"无法读取配置文件，已加载默认值：{path}（{error}）"
                break
        return {}

    def schedule_save(self):
        self.save_timer.start()

    def save_preferences(self):
        self.save_timer.stop()
        paths = {key: field.edit.currentText() for key, field in self.path_fields.items()}
        paths["work"] = str(self.default_work)
        data = {
            "version": 1, "paths": paths,
            "build": {"mode": self.kind.currentRouteKey(), "configuration": self.config.currentText(),
                      "jobs": self.jobs.value()},
            "products": self.product_preferences,
            "refs": {role: field.reference() for role, field in self.source_refs.items()},
            "targets": self.targets_page.preferences(),
            "organize": self.organize_page.preferences(),
        }
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            target = QSaveFile(str(self.config_path))
            payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            if not target.open(QIODevice.OpenModeFlag.WriteOnly):
                raise OSError(target.errorString())
            if target.write(payload) != len(payload) or not target.commit():
                raise OSError(target.errorString())
        except OSError as error:
            self.message.setText(f"无法保存配置：{self.config_path}（{error}）")

    def stored(self, key, default=None):
        value = self.preferences.get("paths", {}).get(key)
        if isinstance(value, str):
            return value
        fallback = str(default) if default else ""
        if not self.config_path.exists():
            return self.legacy_settings.value(key, fallback, type=str)
        return fallback

    def field(self, form, key, label, default=None, files=False):
        field = PathPicker(files)
        field.choose(self.stored(key, default))
        field.edit.editTextChanged.connect(self.schedule_save)
        self.path_fields[key] = field
        if form is not None:
            form.addRow(label, field)
        return field

    def make_sources(self, workspace):
        self.source_dialog = QDialog(self, windowTitle="本机源码与分支")
        self.source_dialog.resize(900, 610)
        dialog_layout = QVBoxLayout(self.source_dialog)
        panel = QWidget()
        outer = QVBoxLayout(panel)
        basics, basic_layout = card("工作区")
        outer.addWidget(basics)
        form = QFormLayout()
        basic_layout.addLayout(form)
        app_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT
        candidates = (Path.cwd(), *app_dir.parents[:3])
        default_workspace = workspace or max(candidates, key=lambda path: sum(
            (path / name / "build.sh").is_file() for name in PRODUCTS.values()))
        self.workspace = self.field(form, "workspace", "源码工作区", default_workspace)
        self.git = self.field(form, "git", "Git EXE", files=True)
        group, source_layout = card("源码目录与远端分支")
        outer.addWidget(group)
        source_form = QFormLayout()
        source_layout.addLayout(source_form)
        for role, name in PRODUCTS.items():
            picker = PathPicker()
            picker.choose(self.stored(f"source/{role}"))
            picker.edit.lineEdit().setPlaceholderText("留空使用工作区下的同名目录")
            picker.edit.editTextChanged.connect(self.schedule_save)
            ref = BranchPicker(self.preferences.get("refs", {}).get(role))
            ref.editTextChanged.connect(self.source_ref_changed)
            ref.requested.connect(lambda open_menu, key=role: self.fetch_remote_branches(key, open_menu))
            refresh = action("刷新分支")
            refresh.setToolTip("重新读取此仓库的远端分支")
            refresh.clicked.connect(lambda _checked=False, key=role: self.fetch_remote_branches(key, False))
            row = QWidget()
            controls = QHBoxLayout(row)
            controls.setContentsMargins(0, 0, 0, 0)
            controls.addWidget(picker, 1)
            controls.addWidget(ref)
            controls.addWidget(refresh)
            clone = CheckBox("克隆")
            clone.toggled.connect(self.update_clone_button)
            controls.addWidget(clone)
            status = QLabel()
            status.setWordWrap(True)
            self.sources[role] = self.path_fields[f"source/{role}"] = picker
            self.source_refs[role] = ref
            self.source_labels[role] = status
            self.clone_sources[role] = clone
            source_form.addRow(name, row)
            source_form.addRow("", status)
        outer.addStretch()
        scroll = scroll_area(panel)
        dialog_layout.addWidget(scroll)
        self.source_message = QLabel(wordWrap=True)
        self.source_message.hide()
        dialog_layout.addWidget(self.source_message)
        buttons = QHBoxLayout()
        dialog_layout.addLayout(buttons)
        self.clone_button = action("预览克隆", primary=True, enabled=False)
        self.clone_button.clicked.connect(self.preview_sources)
        buttons.addWidget(self.clone_button)
        buttons.addStretch()
        close = action("完成")
        close.clicked.connect(self.source_dialog.accept)
        buttons.addWidget(close)

    def make_build_settings(self):
        self.kind = SegmentedWidget()
        self.kind.addItem("build", "构建并打包")
        self.kind.addItem("package-only", "仅重打基础包")
        self.kind.setCurrentItem("build")
        self.config = ComboBox()
        self.config.addItems(["Release", "RelWithDebInfo", "Debug", "MinSizeRel"])
        self.jobs = SpinBox()
        self.jobs.setRange(1, 256)
        self.jobs.setValue(4)
        saved = self.preferences.get("build", {})
        mode = saved.get("mode")
        if mode in ("build", "package-only"):
            self.kind.setCurrentItem(mode)
        config = saved.get("configuration")
        if isinstance(config, str) and self.config.findText(config) >= 0:
            self.config.setCurrentText(config)
        jobs = saved.get("jobs")
        if type(jobs) is int and self.jobs.minimum() <= jobs <= self.jobs.maximum():
            self.jobs.setValue(jobs)
        for signal in (self.kind.currentItemChanged, self.config.currentTextChanged, self.jobs.valueChanged):
            signal.connect(self.schedule_save)

    def make_docs(self, workspace, figures, output, doc_python, doxygen):
        panel = QWidget()
        self.docs_page = scroll_area(panel)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        source = SettingsGroup("文档来源")
        tooling = SettingsGroup("工具与输出")
        layout.addWidget(source)
        layout.addWidget(tooling)
        self.docs_workspace = self.field(None, "docs/workspace", "七库工作区", workspace)
        self.figures = self.field(None, "docs/figures", "图件目录（可选）", figures)
        self.doc_python = self.field(None, "docs/python", "文档 Python", doc_python, True)
        self.doxygen = self.field(None, "docs/doxygen", "Doxygen", shutil.which("doxygen"), True)
        self.docs_output = self.field(None, "docs/output", "文档输出目录", output)
        source.add_row("七库工作区", self.docs_workspace, FluentIcon.FOLDER, wide=True)
        source.add_row("图件目录（可选）", self.figures, FluentIcon.ALBUM, wide=True)
        tooling.add_row("文档 Python", self.doc_python, FluentIcon.CODE, wide=True)
        tooling.add_row("Doxygen（完整站点）", self.doxygen, FluentIcon.DOCUMENT, wide=True)
        tooling.add_row("文档输出目录", self.docs_output, FluentIcon.FOLDER, wide=True)
        for field, value in ((self.docs_workspace, workspace), (self.figures, figures),
                             (self.doc_python, doc_python), (self.docs_output, output), (self.doxygen, doxygen)):
            if value:
                field.choose(value)
        msys = self.preferences.get("targets", {}).get("ucrt64", {}).get("msys", self.stored("msys"))
        options = python_candidates(Path(msys) if msys else None, docs=True)
        self.doc_python.candidates(options)
        if not self.doc_python.path() and options:
            self.doc_python.choose(options[0])
        note = QLabel("留空生成无图版。带图版请选择 MATLAB 打印的 figures 目录，其中应有 manifest.json。")
        note.setWordWrap(True)
        layout.addWidget(note)
        button = action("预览文档计划", primary=True)
        button.clicked.connect(self.preview_docs)
        layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignRight)
        layout.addStretch()
        self.pages.addWidget(self.docs_page)

    def make_results(self):
        page = QWidget()
        self.results_page = page
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.result_sections = QStackedWidget()
        layout.addWidget(self.result_sections, 1)
        preview, preview_layout = card("执行预览")
        self.result_sections.addWidget(preview)
        self.expected_table = ArtifactTable()
        preview_layout.addWidget(self.expected_table, 2)
        self.plan_view = QPlainTextEdit()
        self.plan_view.setObjectName("planView")
        self.plan_view.setReadOnly(True)
        self.plan_view.setPlaceholderText("从构建页或文档页生成执行预览。")
        preview_layout.addWidget(self.plan_view, 1)
        preview_actions = QHBoxLayout()
        self.start = action("开始执行", primary=True, enabled=False)
        self.start.clicked.connect(self.start_plan)
        self.copy_command = action("复制终端命令", enabled=False)
        self.copy_command.clicked.connect(self.copy_plan_command)
        self.saved_batch = action("打开已有批次")
        self.saved_batch.clicked.connect(self.open_saved_batch)
        for button in (self.start, self.copy_command, self.saved_batch):
            preview_actions.addWidget(button)
        preview_actions.addStretch()
        preview_layout.addLayout(preview_actions)

        terminal, terminal_layout = card("终端日志")
        self.result_sections.addWidget(terminal)
        self.cancel = action("取消执行", enabled=False)
        self.cancel.clicked.connect(self.stop)
        self.reconnect = action("重连主机", enabled=False)
        self.reconnect.clicked.connect(self.resume_ssh)
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setObjectName("terminalLog")
        self.log.setMaximumBlockCount(5000)
        self.log.setPlaceholderText("开始执行后显示编译、安装和打包的终端输出。")
        terminal_layout.addWidget(self.log, 1)
        terminal_actions = QHBoxLayout()
        terminal_actions.addWidget(self.cancel)
        terminal_actions.addWidget(self.reconnect)
        terminal_actions.addStretch()
        terminal_layout.addLayout(terminal_actions)

        artifacts, artifacts_layout = card("分发产物")
        self.result_sections.addWidget(artifacts)
        self.artifacts = ArtifactTable()
        self.artifacts.tree.itemActivated.connect(lambda *_: self.open_selected_artifact())
        artifacts_layout.addWidget(self.artifacts, 1)
        artifacts_actions = QHBoxLayout()
        self.fetch = action("下载所选 Linux 包", enabled=False)
        self.fetch.clicked.connect(self.download_selected)
        self.open_folder = action("打开输出目录", enabled=False)
        self.open_folder.clicked.connect(lambda: self.open_path(self.run_root))
        self.open_artifact = action("打开所选产物", enabled=False)
        self.open_artifact.clicked.connect(self.open_selected_artifact)
        self.review_artifacts = action("审阅本批基础包", enabled=False)
        self.review_artifacts.clicked.connect(self.review_batch)
        artifacts_actions.addWidget(self.open_folder)
        artifacts_actions.addWidget(self.open_artifact)
        artifacts_actions.addWidget(self.fetch)
        artifacts_actions.addWidget(self.review_artifacts)
        artifacts_actions.addStretch()
        artifacts_layout.addLayout(artifacts_actions)
        self.artifacts.tree.currentItemChanged.connect(self.fetch_selection)
        self.artifact_manifests = []

        activity, activity_layout = card("过程日志")
        self.result_sections.addWidget(activity)
        self.activity_log = QPlainTextEdit(readOnly=True)
        self.activity_log.setObjectName("activityLog")
        self.activity_log.setMaximumBlockCount(1200)
        self.activity_log.setPlaceholderText("查询主机后显示连接、工具和依赖检查。")
        activity_layout.addWidget(self.activity_log, 1)
        self.pages.addWidget(page)

    def open_path(self, value):
        if value:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(value)))

    def background(self, action, operation):
        if getattr(self, "querying", False) or self.process.state() != QProcess.ProcessState.NotRunning:
            return False
        self.querying = True
        self.activity(ACTIVITIES.get(action, "操作"), "开始")
        self.message.setText("正在检查所选配置…")
        self.start.setEnabled(False)
        self.copy_command.setEnabled(False)
        def work():
            try:
                self.completed.emit(action, operation(), "")
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                self.completed.emit(action, None, str(error))
        QThreadPool.globalInstance().start(work)
        return True

    def background_done(self, action, data, error):
        self.querying = False
        self.activity(ACTIVITIES.get(action, "操作"), error or "完成")
        if action == "organize":
            if error:
                self.organize_page.failed(error)
                self.message.setText(error)
            else:
                self.organize_page.finished(*data)
                self.message.setText("交付包已生成。")
            self.start.setEnabled(self.plan is not None)
            self.copy_command.setEnabled(self.plan is not None)
        elif action == "organize-fetch":
            if error:
                self.organize_page.update_row_actions()
                self.organize_page.set_note(error)
            else:
                self.organize_page.import_sources(self.organize_page.sources)
        elif error:
            if action in ("target-plan", "target-python-plan", "target-python-install"):
                self.targets_page.start_when_ready = False
                self.set_build_controls_enabled(True)
            self.alert(error)
            self.start.setEnabled(self.plan is not None)
            self.copy_command.setEnabled(self.plan is not None)
        elif action == "target-inspect":
            self.targets_page.update_reports(data)
        elif action == "target-upload":
            self.targets_page.upload_done(data)
        elif action == "target-cuda-install":
            self.activity("CUDA 依赖", data["root"])
            self.targets_page.query()
        elif action == "target-python-plan":
            self.targets_page.python_plan_done(*data)
        elif action == "target-python-install":
            self.targets_page.preview_with_python(data)
        elif action == "target-plan":
            start = self.targets_page.start_when_ready
            self.targets_page.start_when_ready = False
            self.set_plan(data[0].parent, data[1], show_preview=not start)
            if start:
                self.start_plan()
        elif action == "target-fetch":
            self.refresh_results()
            self.message.setText(f"已下载 {data}")
            if self.organize_page.sources == self.artifact_manifests:
                self.organize_page.import_sources(self.artifact_manifests)
        elif action == "target-cancel":
            self.message.setText("已发送远端取消请求。")

    def current_sources(self):
        return find_sources(self.workspace.path(), {role: field.path() for role, field in self.sources.items()},
                            {role: field.reference() for role, field in self.source_refs.items()})

    def show_sources(self):
        self.source_message.hide()
        self.git.candidates(git_candidates())
        self.refresh_sources()
        self.source_dialog.exec()
        self.targets_page.queue_query()

    def refresh_sources(self):
        statuses = {"ready": "已有源码", "missing": "缺少源码", "conflict": "路径有冲突"}
        for role, item in self.current_sources().items():
            self.source_labels[role].setText(f"{statuses[item.status]} · {item.path or '请选择工作区'}")
            clone = self.clone_sources[role]
            available = bool(item.path and item.status == "missing" and self.kind.currentRouteKey() != "package-only")
            clone.setEnabled(available)
            if not available:
                clone.setChecked(False)
        self.update_clone_button()

    def update_clone_button(self):
        self.clone_button.setEnabled(any(box.isChecked() and box.isEnabled() for box in self.clone_sources.values()))

    def preview_sources(self):
        if not self.clear_preview():
            return
        roles = [role for role, box in self.clone_sources.items() if box.isChecked() and box.isEnabled()]
        if not roles:
            return
        try:
            run = self.next_run(self.output.path())
            tasks = source_tasks(self.current_sources(), roles, self.git.path(), run,
                                 package_only=self.kind.currentRouteKey() == "package-only")
        except (OSError, ValueError) as error:
            QMessageBox.warning(self.source_dialog, "OpenOcean Release", str(error))
            return
        if tasks:
            self.source_dialog.accept()
            self.set_plan(run, tasks)

    def source_ref_changed(self):
        self.schedule_save()
        if self.plan and any(task["kind"] == "clone" for task in self.plan[1]):
            self.clear_preview()

    def fetch_remote_branches(self, role, open_menu):
        ref = self.source_refs[role]
        if ref.loading:
            return
        git = self.git.path()
        if git is None:
            candidates = git_candidates()
            if len(candidates) == 1:
                git = candidates[0]
        if not git or not git.is_file():
            self.source_message.setText("请选择本机 Git，再读取远端分支。")
            self.source_message.show()
            if open_menu:
                QComboBox.showPopup(ref)
            return
        ref.loading = True
        url = self.current_sources()[role].url
        self.source_message.setText(f"正在读取 {PRODUCTS[role]} 的远端分支…")
        self.source_message.show()

        def query():
            result, error = None, ""
            try:
                result = remote_branches(git, url)
            except subprocess.TimeoutExpired:
                error = "远端查询超时，可刷新重试。"
            except (OSError, ValueError) as failure:
                error = str(failure)
            self.branches_completed.emit(role, result, error, open_menu)

        QThreadPool.globalInstance().start(query)

    def update_remote_branches(self, role, result, error, open_menu):
        ref = self.source_refs[role]
        ref.loading = False
        if error:
            self.source_message.setText(f"{PRODUCTS[role]} 读取分支失败\n{error}")
            self.source_message.show()
            if open_menu and (ref.hasFocus() or ref.lineEdit().hasFocus()):
                QComboBox.showPopup(ref)
            return
        default, branches = result
        ref.set_branches(default, branches, open_menu)
        self.source_message.setText(f"{PRODUCTS[role]} · {len(branches)} 个远端分支")
        self.source_message.show()

    def alert(self, error):
        self.message.setText(error)
        self.activity("错误", error)
        QMessageBox.warning(self, "OpenOcean Release", error)

    def next_run(self, output):
        if output is None:
            raise ValueError("请选择分发目录。")
        return new_run(output)

    def preview_docs(self):
        if not self.clear_preview():
            return
        try:
            run = self.next_run(self.docs_output.path() or self.output.path())
            workspace = self.docs_workspace.path() or self.workspace.path()
            python = self.doc_python.path()
            if not workspace or not python:
                raise ValueError("请选择文档工作区与真实 Python 解释器。")
            self.set_plan(run, [docs_task(workspace, self.figures.path(), python, run, self.doxygen.path())])
        except (OSError, ValueError) as error:
            self.alert(str(error))

    def clear_preview(self):
        if self.process.state() != QProcess.ProcessState.NotRunning or getattr(self, "querying", False):
            return False
        self.plan = None
        self.start.setEnabled(False)
        self.copy_command.setEnabled(False)
        self.plan_view.clear()
        self.expected_table.clear()
        return True

    def set_plan(self, run, tasks, *, show_preview=True):
        if self.process.state() != QProcess.ProcessState.NotRunning or getattr(self, "querying", False):
            return
        self.plan = run, tasks
        self.expected_table.clear()
        for task in tasks:
            products = task["previews"] if task["kind"] == "ssh" else (task,)
            for product in products:
                if product["kind"] == "package":
                    for entry in expected_artifacts(product):
                        self.expected_table.add(entry, "待构建确认", status="预计")
                elif product["kind"] in ("docs", "release-docs"):
                    self.expected_table.add({"kind": "docs"}, "离线站点与 ZIP", status="预计")
        self.expected_table.apply_filter()
        self.expected_table.setVisible(self.expected_table.tree.topLevelItemCount() > 0)
        version = next((task.get("release_version") for task in tasks if task["kind"] == "batch-publish"), None)
        overview = f"输出目录  {run}\n终端命令  {execution_command(run / 'plan.json')}"
        summaries = [f"分发版本号  {version}\n{overview}" if version else overview]
        for task in tasks:
            label = {"sdk": "只准备依赖", "sdk-stage": "复用已安装的配套构件",
                     "docs": "离线站点和 ZIP", "release-docs": "附带 API 文档", "package": "分发包",
                     "clone": "克隆源码", "ssh": "Linux 主机", "batch-publish": "汇总产物与文档"}[task["kind"]]
            lines = [f"{task['name']}  ·  {label}"]
            if task["kind"] == "sdk-stage":
                summaries.append("\n".join((*lines, *task["records"])))
                continue
            if task["kind"] == "clone":
                lines += [PRODUCTS[task["role"]], task["url"], task["ref"] or "远端默认分支", task["destination"]]
                summaries.append("\n".join(lines))
                continue
            if task["kind"] == "ssh":
                from .local_ssh import LinuxTarget
                server = LinuxTarget(task["connection"])
                lines.append("终端入口  " + shell_command(server.argv([server.python, "-B", server.release / "main.py",
                             "local", "execute", task["remote_plan"]])))
                for step in task["previews"]:
                    lines.append(f"{step['name']}  ·  {', '.join(step['selection']['components'])}  ·  "
                                 f"{', '.join(step['selection']['models'])}")
                summaries.append("\n".join(lines))
                continue
            if task["kind"] == "batch-publish":
                summaries.append("\n".join(lines))
                continue
            if task["kind"] == "release-docs":
                for product in tasks:
                    if product["name"] in task["products"]:
                        selected = product["selection"]
                        route = ("FieldCore" if product["role"] == "core" or
                                 {"fieldcore", "runner"} & set(selected["components"]) else "Standalone")
                        if "fieldcore" in selected["components"] and set(selected["components"]) - {"fieldcore"}:
                            route = "Standalone / FieldCore"
                        if selected["bundle"]:
                            route = "Standalone / FieldCore · " + selected["bundle"]
                        lines.append(" · ".join((PRODUCTS[product["role"]], ", ".join(selected["models"]),
                            ", ".join(LABELS.get(key, key) for key in selected["components"]), route)))
                lines.append("图件  " + (task["figures"] or "无图版"))
            if "selection" in task:
                selected = task["selection"]
                lines.append(" / ".join(LABELS.get(key, key) for key in selected["components"]))
                lines.append("  ·  ".join(", ".join(selected[key]) for key in ("models", "linkage")
                                           if selected[key] != ("none",)))
                if task.get("integration"):
                    lines.append("组装已有构件")
                elif task.get("package_only"):
                    lines.append("复用已登记构件")
            if task.get("requires"):
                lines.append("依赖  " + ", ".join(task["requires"]))
            lines.append("源码  " + task["cwd"])
            if task.get("build_lock"):
                lines.extend(("构建目录  " + task["build"], "安装目录  " + task["prefix"]))
            if task.get("sdk"):
                lines.append("FieldCore SDK  " + task["sdk"])
            if task.get("path_prepend"):
                lines.append("工具目录  " + " / ".join(task["path_prepend"]))
            if task.get("host") == "windows-x86_64-msvc":
                lines.append("工具链  Visual Studio x64 · CMake / Ninja")
            else:
                lines.append(shell_command(task["command"]))
            summaries.append("\n".join(filter(None, lines)))
        self.plan_view.setPlainText("\n\n".join(summaries))
        self.start.setEnabled(True)
        self.copy_command.setEnabled(True)
        cloning = tasks[0]["kind"] == "clone"
        self.start.setText("确认克隆" if cloning else
                           "构建基础包" if any(task["kind"] == "batch-publish" for task in tasks) else "生成离线文档")
        self.message.setText("请核对下载的库、版本和目标目录。" if cloning else "核对命令与输出，确认后开始执行。")
        if show_preview:
            self.show_results(0)

    def copy_plan_command(self):
        if not self.plan:
            return
        run, tasks = self.plan
        try:
            request = self.save_preview(run, tasks)
        except (OSError, ValueError) as error:
            self.alert(str(error))
            return
        QApplication.clipboard().setText(execution_command(request))
        self.message.setText("已保存计划并复制终端命令。")

    def start_plan(self):
        if not self.plan or self.process.state() != QProcess.ProcessState.NotRunning or getattr(self, "querying", False):
            return
        run, tasks = self.plan
        self.cloning = tasks[0]["kind"] == "clone"
        try:
            request = self.save_preview(run, tasks)
        except (OSError, ValueError) as error:
            self.set_build_controls_enabled(True)
            self.alert(str(error))
            return
        self.plan = None
        self.build_for_delivery = any(task["kind"] == "batch-publish" for task in tasks)
        if self.build_for_delivery:
            self.set_build_controls_enabled(False)
        self.run_root = run
        self.workflow_log = run / "workflow.log"
        try:
            self.workflow_log.write_text(self.activity_log.toPlainText() + "\n", encoding="utf-8")
        except OSError:
            self.workflow_log = None
        self.log_offset = 0
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.cancelled = False
        self.last_summary = None
        self.artifact_manifests = []
        self.log.clear()
        self.artifacts.clear()
        self.review_artifacts.setEnabled(False)
        self.start.setEnabled(False)
        self.copy_command.setEnabled(False)
        self.cancel.setEnabled(True)
        self.reconnect.setEnabled(False)
        self.open_folder.setEnabled(True)
        self.saved_batch.setEnabled(False)
        self.message.setText("执行中")
        self.activity("执行", f"开始批次 {run.name}  {run}")
        program, *args = execute_argv(request, quiet=True)
        self.process.start(program, args)
        self.show_results(1)
        self.timer.start()

    def save_preview(self, run, tasks):
        path = run / "plan.json"
        git = read_json(path).get("git") if path.is_file() else self.git.path()
        return write_plan(run, tasks, git)

    def refresh_results(self):
        if not self.run_root:
            return
        log = self.run_root / "build.log"
        if log.is_file():
            with log.open("rb") as handle:
                handle.seek(self.log_offset)
                chunk = handle.read(256 * 1024)
            self.log_offset += len(chunk)
            if chunk:
                self.log.moveCursor(QTextCursor.MoveOperation.End)
                self.log.insertPlainText(self.decoder.decode(chunk))
                self.log.ensureCursorVisible()
        summary = self.run_root / "run.json"
        if not summary.is_file():
            return
        try:
            result = read_json(summary)
        except (OSError, ValueError):
            return
        if result == self.last_summary:
            return
        old = {task["name"]: task for task in (self.last_summary or {}).get("tasks", ())}
        self.last_summary = result
        self.artifacts.clear()
        self.artifact_manifests = []
        tasks = read_json(self.run_root / "plan.json")["tasks"]
        requested = {task["name"]: task for task in tasks}
        for task in result["tasks"]:
            previous = old.get(task["name"], {})
            status = STATUS[task["status"]]
            if task["status"] != previous.get("status") and task["status"] != "waiting":
                self.activity("任务", f"{task['name']}  {status}")
            definition = requested[task["name"]]
            kind = definition["kind"]
            if kind == "package":
                folder = Path(definition["output"])
                manifests = list(folder.glob(f"{definition['host']}/*/manifest.json"))
                if task["status"] == "succeeded" and len(manifests) == 1:
                    try:
                        files = load_artifacts(manifests)
                        self.artifact_manifests.extend(manifests)
                        for file in files:
                            problem = file.problem()
                            self.artifacts.add(file.data, file.original, file.size, problem or "完成",
                                               payload={} if problem else {"path": str(file.source)})
                    except (OSError, KeyError, TypeError, ValueError) as error:
                        self.artifacts.add({}, task["name"], status=str(error))
                else:
                    for entry in expected_artifacts(definition):
                        self.artifacts.add(entry, "未生成文件", status=status)
            elif kind == "ssh":
                for package in task.get("packages", ()):
                    try:
                        files = package_artifacts(self.run_root / "manifest.json", package, package["packages"], 1)
                        for file in files:
                            problem = file.problem()
                            payload = ({"fetch": (task["name"], file.remote)} if not file.source else
                                       {} if problem else {"path": str(file.source)})
                            self.artifacts.add(file.data, file.original, file.size,
                                               problem or "完成", payload=payload)
                    except (OSError, KeyError, TypeError, ValueError) as error:
                        self.artifacts.add({}, task["name"], status=str(error))
                remote_statuses = {row["name"]: row["status"] for row in task.get("remote_tasks", ())}
                actual = {row["task"] for row in task.get("packages", ())}
                for step in definition["previews"]:
                    if step["kind"] == "package" and step["name"] not in actual:
                        for entry in expected_artifacts(step):
                            self.artifacts.add(entry, "未生成文件",
                                               status=STATUS.get(remote_statuses.get(step["name"]), status))
            else:
                for relative in task["artifacts"]:
                    path = self.run_root / relative
                    self.artifacts.add({"kind": "docs"} if kind in ("docs", "release-docs") else {},
                                       relative, path.stat().st_size if path.is_file() else None, status,
                                       payload={"path": str(path)} if path.is_file() else {})
                if not task["artifacts"] and task["status"] in ("failed", "cancelled"):
                    self.artifacts.add({}, task["name"], status=status)
        batch = self.run_root / "manifest.json"
        if batch.is_file():
            self.artifact_manifests = [batch]
        self.review_artifacts.setEnabled(bool(self.artifact_manifests) and
                                         self.process.state() == QProcess.ProcessState.NotRunning)
        self.artifacts.apply_filter()

    def review_batch(self):
        summary = self.last_summary or {}
        failures = []
        for task in summary.get("tasks", ()):
            remote = task.get("remote_tasks", ())
            for entry in (task, *remote):
                status = entry["status"]
                if status != "succeeded":
                    name = f"{task['name']} / {entry['name']}" if entry is not task else task["name"]
                    failures.append((name, STATUS.get(status, status)))
        if not self.artifact_manifests and not failures:
            failures.append(("基础包清单缺失", "未生成"))
        self.delivery_source.setCurrentItem("source")
        self.organize_page.build_result(self.artifact_manifests, failures)
        self.delivery_steps.setCurrentWidget(self.organize_page)
        self.edit_build.show()
        self.pages.setCurrentWidget(self.delivery_page)
        self.message.clear()

    def fetch_selection(self, current, _previous=None):
        payload = (current.data(0, DATA) or {}) if current else {}
        self.open_artifact.setEnabled(bool(payload.get("path")))
        self.fetch.setEnabled(bool(payload.get("fetch")) and self.process.state() == QProcess.ProcessState.NotRunning)

    def open_selected_artifact(self):
        item = self.artifacts.tree.currentItem()
        if item:
            self.open_path((item.data(0, DATA) or {}).get("path"))

    def download_selected(self):
        from .local_ssh import fetch_package

        item = self.artifacts.tree.currentItem()
        request = (item.data(0, DATA) or {}).get("fetch") if item else None
        if request:
            plan = self.run_root / "plan.json"
            self.background("target-fetch", lambda: fetch_package(plan, *request))

    def open_saved_batch(self):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        filename, _ = QFileDialog.getOpenFileName(self, "打开已有批次", str(self.output.path() or ""),
                                                  "Release 执行计划 (plan.json)")
        if not filename:
            return
        plan = Path(filename)
        try:
            document = read_json(plan)
            summary = read_json(plan.parent / "run.json")
        except (OSError, ValueError) as error:
            self.alert(str(error))
            return
        self.clear_preview()
        self.run_root = plan.parent
        self.workflow_log = None
        self.log_offset, self.last_summary = 0, None
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.log.clear()
        self.refresh_results()
        remotes = {task["name"] for task in document["tasks"] if task["kind"] == "ssh"}
        resumable = any(item["name"] in remotes and item["status"] in ("running", "disconnected")
                        for item in summary["tasks"])
        self.reconnect.setEnabled(resumable)
        self.open_folder.setEnabled(True)
        version = next((task.get("release_version") for task in document["tasks"]
                        if task["kind"] == "batch-publish"), None)
        self.message.setText(f"分发版本号 {version} · {plan}" if version else str(plan))
        self.show_results(1 if resumable else 2)

    def resume_ssh(self):
        if not self.run_root or self.process.state() != QProcess.ProcessState.NotRunning:
            return
        command, *args = execute_argv(self.run_root / "plan.json", quiet=True)
        self.reconnect.setEnabled(False)
        self.cancel.setEnabled(True)
        self.cancelled = False
        self.cloning = False
        self.build_for_delivery = any(task["kind"] == "batch-publish"
                                      for task in read_json(self.run_root / "plan.json")["tasks"])
        if self.build_for_delivery:
            self.set_build_controls_enabled(False)
        self.workflow_log = self.run_root / "workflow.log"
        self.activity("主机连接", f"重连批次 {self.run_root.name}")
        self.process.start(command, [*args, "--resume"])
        self.saved_batch.setEnabled(False)
        self.timer.start()

    def stop(self):
        if QMessageBox.question(self, "取消执行", "结束当前批次及其子进程？") == QMessageBox.StandardButton.Yes:
            running = {entry["name"] for entry in (getattr(self, "last_summary", None) or {}).get("tasks", ())
                       if entry["status"] == "running"}
            plan = read_json(self.run_root / "plan.json") if self.run_root else {"tasks": []}
            remote = next((task for task in plan["tasks"] if task["kind"] == "ssh" and task["name"] in running), None)
            if remote:
                from .local_ssh import LinuxTarget

                def cancel_remote():
                    try:
                        LinuxTarget(remote["connection"]).call("cancel", remote["remote_plan"], timeout=15)
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        self.completed.emit("target-cancel", None, str(error))

                (self.run_root / ".cancel").touch()
                self.message.setText("已请求取消远端执行，正在等待服务器状态。")
                QThreadPool.globalInstance().start(cancel_remote)
                return
            self.cancelled = True
            self.process.kill()

    def finished(self, code, _status):
        self.timer.stop()
        if self.run_root and self.cancelled:
            summary = self.run_root / "run.json"
            result = read_json(summary) if summary.is_file() else {
                "tasks": [dict(name=task["name"], status="waiting", artifacts=[])
                          for task in read_json(self.run_root / "plan.json")["tasks"]]}
            result["status"] = "cancelled"
            for entry in result["tasks"]:
                if entry["status"] in {"waiting", "running"}:
                    entry["status"] = "cancelled" if entry["status"] == "running" else "skipped"
            save_json(summary, result)
        if self.run_root and (self.run_root / "build.log").is_file():
            size = (self.run_root / "build.log").stat().st_size
            while self.log_offset < size:
                self.refresh_results()
        self.refresh_results()
        self.cancel.setEnabled(False)
        self.saved_batch.setEnabled(True)
        self.fetch_selection(self.artifacts.tree.currentItem())
        disconnected = (self.last_summary or {}).get("status") == "disconnected"
        self.reconnect.setEnabled(disconnected)
        self.message.setText("主机连接中断，可通过原批次重新连接。" if disconnected else
                             "已取消" if self.cancelled else f"批次结束 · 退出代码 {code}")
        self.activity("执行", self.message.text())
        self.workflow_log = None
        review = self.build_for_delivery
        self.build_for_delivery = False
        if review:
            self.set_build_controls_enabled(True)
        if self.cloning and code == 0 and not self.cancelled:
            self.targets_page.local_sources_changed()
            self.delivery_source.setCurrentItem("source")
            self.show_source_setup()
            self.pages.setCurrentWidget(self.delivery_page)
        elif review and not disconnected:
            self.review_artifacts.setEnabled(bool(self.artifact_manifests))
            self.review_batch()
        elif not disconnected and self.pages.currentWidget() is self.results_page:
            self.show_results(2)

    def process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.timer.stop()
            self.cancel.setEnabled(False)
            self.saved_batch.setEnabled(True)
            if self.build_for_delivery:
                self.build_for_delivery = False
                self.set_build_controls_enabled(True)
            self.alert(self.process.errorString())

    def closeEvent(self, event):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            event.ignore()
            self.stop()
            return
        if getattr(self, "querying", False):
            self.message.setText("正在完成环境查询，请稍候。")
            event.ignore()
            return
        if self.save_timer.isActive():
            self.save_preferences()
        super().closeEvent(event)


def show(workspace=None, figures=None, output=None, python=None, doxygen=None):
    app = QApplication(sys.argv[:1])
    app.setApplicationName("OpenOcean Release")
    app.setOrganizationName("OpenOcean")
    window = ReleaseWindow(workspace, figures, output, python, doxygen)
    window.show()
    return app.exec()
