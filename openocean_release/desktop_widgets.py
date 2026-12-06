"""Fluent navigation and cards shared by the Release desktop pages."""

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout
from qfluentwidgets import (BodyLabel, FluentIcon, IconWidget, NavigationPushButton, PrimaryPushButton,
                            PushButton, ScrollArea, SimpleCardWidget, StrongBodyLabel, TransparentToolButton)


def action(title, *, primary=False, enabled=True):
    button = PrimaryPushButton(title) if primary else PushButton(title)
    button.setEnabled(enabled)
    return button


def scroll_area(widget=None):
    area = ScrollArea()
    area.setWidgetResizable(True)
    area.setObjectName("flatScroll")
    if widget is not None:
        area.setWidget(widget)
    return area


def card(title=None):
    widget = SimpleCardWidget()
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(18, 15, 18, 15)
    layout.setSpacing(12)
    if title:
        layout.addWidget(StrongBodyLabel(title))
    return widget, layout


class SettingsGroup(SimpleCardWidget):
    """A title with divider-separated settings rows and aligned actions."""

    def __init__(self, title=None):
        super().__init__()
        self.setBorderRadius(8)
        self.rows = QVBoxLayout(self)
        self.rows.setContentsMargins(1, 1, 1, 1)
        self.rows.setSpacing(0)
        if title:
            label = StrongBodyLabel(title)
            label.setContentsMargins(17, 13, 17, 8)
            self.rows.addWidget(label)

    def add_row(self, title, control, icon=None, *, wide=False):
        row = QFrame()
        row.setObjectName("settingRow")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(17, 7, 17, 7)
        layout.setSpacing(12)
        if icon:
            glyph = IconWidget(icon)
            glyph.setFixedSize(QSize(19, 19))
            layout.addWidget(glyph)
        if isinstance(title, str):
            title = BodyLabel(title)
            title.setWordWrap(True)
        layout.addWidget(title, 0 if wide else 1)
        if wide:
            title.setMinimumWidth(92)
        layout.addWidget(control, int(wide), Qt.AlignmentFlag.AlignVCenter)
        self.rows.addWidget(row)
        return row


class RailButton(NavigationPushButton):
    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat():
                self.click()
            event.accept()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.hasFocus() and self.isEnabled():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QColor("#146b76"))
            painter.drawRoundedRect(self.rect().adjusted(1, 1, -2, -2), 5, 5)

class NavigationRail(QFrame):
    def __init__(self, title, *, primary=False):
        super().__init__()
        self.setObjectName("mainRail" if primary else "taskRail")
        self.primary = primary
        self.expanded = not primary
        self.layout_box = QVBoxLayout(self)
        self.layout_box.setContentsMargins(12, 20, 12, 18)
        self.layout_box.setSpacing(7)
        self.title = StrongBodyLabel(title)
        if primary:
            self.toggle = TransparentToolButton(FluentIcon.MENU)
            self.toggle.setAccessibleName("展开或收起导航")
            self.toggle.clicked.connect(self.toggle_expansion)
            self.layout_box.addWidget(self.toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        else:
            self.layout_box.addWidget(self.title)
        self.layout_box.addSpacing(8)
        self.layout_box.addStretch()
        self.buttons = {}
        self.apply_width()

    def toggle_expansion(self):
        self.expanded = not self.expanded
        self.apply_width()

    def apply_width(self):
        width = (176 if self.expanded else 64) if self.primary else 235
        self.setFixedWidth(width)
        for button in self.buttons.values():
            button.setCompacted(not self.expanded)
            button.setFixedWidth(width - 24)
        if self.primary:
            self.toggle.setToolTip("收起导航" if self.expanded else "展开导航")

    def add_route(self, key, title, icon, activate):
        button = RailButton(icon, title, isSelectable=True)
        button.setCompacted(not self.expanded)
        button.setFixedWidth(self.width() - 24)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.setAccessibleName(title)
        button.setToolTip(title)
        button.setIndicatorColor(QColor("#087c83"), QColor("#087c83"))
        button.setLightTextColor(QColor("#172f3b"))
        button.clicked.connect(lambda _checked: activate())
        self.buttons[key] = button
        self.layout_box.insertWidget(self.layout_box.count() - 1, button)
        return button

    def show_routes(self, title, routes):
        self.title.setText(title)
        for key, button in self.buttons.items():
            button.setVisible(key in routes)

    def select(self, key):
        for route, button in self.buttons.items():
            button.setSelected(route == key)

    def add_details(self, widget):
        self.layout_box.insertSpacing(self.layout_box.count() - 1, 14)
        self.layout_box.insertWidget(self.layout_box.count() - 1, widget)


SHELL_STYLE = """
    QWidget#releaseShell { background: #f2f5f6; }
    QFrame#mainRail { background: #e8eff2; border-right: 1px solid #dce5e8; }
    QFrame#taskRail { background: #eaf0f2; border-left: 1px solid #dce5e8; }
    QFrame#settingRow { border-top: 1px solid #e0e7ea; }
    QScrollArea#flatScroll, QScrollArea#flatScroll > QWidget > QWidget {
        border: none; background: transparent;
    }
    QStackedWidget#pageStack, QStackedWidget#workSteps { background: transparent; }
    QLabel#notice { color: #34525f; padding: 7px 4px; }
    QLabel#hostSummary { color: #335562; }
    QLabel#buildSummary { color: #284750; padding-top: 2px; }
    QLabel#deliveryCount { color: #52717d; }
    QLabel#deliveryNote, QLabel#componentAvailability {
        color: #34525f; background: #edf4f6; border-radius: 5px; padding: 7px 10px;
    }
    QLabel#deliveryDestination { color: #526c78; padding: 4px 9px; }
    QPlainTextEdit#deliveryScope {
        background: #f1f6f7; color: #2c4955; border: none; border-radius: 5px; padding: 5px;
    }
    QFrame#distributionSummary { border-top: 1px solid #cfdde2; }
    QComboBox { background: #ffffff; color: #203943; border: 1px solid #cadbdf;
        border-radius: 5px; min-height: 28px; padding: 1px 8px; }
    QComboBox:hover, QComboBox:focus { border-color: #43898f; }
    QComboBox:disabled { background: #eff4f5; color: #647984; }
    QComboBox::drop-down { border: none; width: 22px; }
    QComboBox::down-arrow { image: url(:/qfluentwidgets/images/icons/Down_black.svg); width: 10px; height: 10px; }
    QTabWidget#targetTabs::pane { border: none; }
    QTabWidget#targetTabs QTabBar::tab {
        padding: 7px 14px; margin-right: 3px; color: #335562; border-bottom: 2px solid transparent;
    }
    QTabWidget#targetTabs QTabBar::tab:selected { color: #105961; border-bottom-color: #146b76; }
    QTabWidget#targetTabs QTabBar::tab:disabled { color: #788890; }
    QTreeWidget#modelTree, QTreeWidget#artifactTable {
        background: #ffffff; alternate-background-color: #f2f5f6; color: #203943;
        border: 1px solid #cadbdf; border-radius: 6px;
    }
    QTreeWidget#modelTree::item, QTreeWidget#artifactTable::item { min-height: 25px; }
    QTreeWidget#modelTree::item:selected, QTreeWidget#artifactTable::item:selected {
        background: #dcebee; color: #105961;
    }
    QTreeWidget#modelTree QHeaderView::section, QTreeWidget#artifactTable QHeaderView::section {
        background: #e8eff2; color: #203943; padding: 5px; border: none;
    }
    QPlainTextEdit#activityLog, QPlainTextEdit#terminalLog, QPlainTextEdit#planView {
        background: #132631; color: #e7f0f4; border: 1px solid #29424e; border-radius: 6px;
        padding: 6px; font-family: Consolas, "Microsoft YaHei UI";
        selection-background-color: #146b76;
    }
"""
