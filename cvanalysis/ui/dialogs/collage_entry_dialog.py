# -*- coding: utf-8 -*-
"""Entry dialog for the multi-project collage: choose a layout and/or projects."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from cvanalysis.services.collage_layout_service import (
    COLLAGE_LAYOUT_SUFFIX,
    CollageLayoutFile,
    inspect_layout_files,
    load_collage_layout,
)
from cvanalysis.services.collage_service import duplicate_basenames
from cvanalysis.ui.layout import fit_dialog
from cvanalysis.ui.theme import apply_button_role, apply_theme_role

PROJECT_FILTER = "CVAnalysis 项目 (*.cvproj)"
LAYOUT_FILTER = (
    f"CVAnalysis 拼图排版 (*{COLLAGE_LAYOUT_SUFFIX});;JSON 文件 (*.json);;所有文件 (*)"
)
BROWSE_LAYOUT_TOKEN = "__browse_layout__"
ROLE_PATH = Qt.ItemDataRole.UserRole


class CollageEntryDialog(QDialog):
    """Pick "new layout + project files" or "open a saved layout".

    Selecting a saved layout fills the project list from the references the
    layout recorded and reports missing or edited projects before anything is
    loaded, so a broken reference can be re-pointed right here.
    """

    def __init__(self, settings_service, *, parent=None):
        super().__init__(parent)
        self._settings = settings_service
        self._layout_file: CollageLayoutFile | None = None
        self.setWindowTitle("拼图排版")
        self._build_ui()
        self._populate_layouts()
        fit_dialog(self, 760, 520, min_width=640, min_height=420)

    # -- construction ------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        hint = QLabel(
            "选择一份已保存的排版可自动读入它引用的项目、面板顺序和版面参数；"
            "默认“新建排版”从选择项目开始。缺失的项目会以醒目提示框留在拼图原位置，"
            "可在这里重新定位后继续。"
        )
        hint.setWordWrap(True)
        apply_theme_role(hint, "hint")
        layout.addWidget(hint)

        layout_group = QGroupBox("排版数据")
        layout_box = QVBoxLayout(layout_group)
        layout_box.setContentsMargins(9, 22, 9, 9)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.layout_combo = QComboBox()
        self.layout_combo.setMinimumWidth(420)
        self.layout_combo.currentIndexChanged.connect(self._on_layout_changed)
        row.addWidget(self.layout_combo, 1)
        self.browse_layout_btn = QPushButton("浏览排版…")
        apply_button_role(self.browse_layout_btn, "secondary")
        self.browse_layout_btn.clicked.connect(self._browse_layout)
        row.addWidget(self.browse_layout_btn)
        layout_box.addLayout(row)
        self.layout_hint = QLabel("新建排版：仅当前会话有效，关闭后不保留版面。")
        self.layout_hint.setWordWrap(True)
        apply_theme_role(self.layout_hint, "hint")
        layout_box.addWidget(self.layout_hint)
        layout.addWidget(layout_group)

        project_group = QGroupBox("项目文件")
        project_box = QVBoxLayout(project_group)
        project_box.setContentsMargins(9, 22, 9, 9)
        self.project_list = QListWidget()
        self.project_list.setMinimumHeight(150)
        self.project_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.project_list.currentRowChanged.connect(self._update_buttons)
        project_box.addWidget(self.project_list, 1)
        project_buttons = QHBoxLayout()
        project_buttons.setSpacing(8)
        self.choose_projects_btn = QPushButton("选择项目…")
        self.remove_project_btn = QPushButton("移除所选")
        self.relocate_btn = QPushButton("重新定位…")
        for button in (self.choose_projects_btn, self.remove_project_btn, self.relocate_btn):
            apply_button_role(button, "secondary")
        self.choose_projects_btn.clicked.connect(self._choose_projects)
        self.remove_project_btn.clicked.connect(self._remove_selected)
        self.relocate_btn.clicked.connect(self._relocate_selected)
        project_buttons.addWidget(self.choose_projects_btn)
        project_buttons.addWidget(self.remove_project_btn)
        project_buttons.addWidget(self.relocate_btn)
        project_buttons.addStretch(1)
        project_box.addLayout(project_buttons)
        layout.addWidget(project_group, 1)

        self.warning_label = QLabel()
        self.warning_label.setWordWrap(True)
        apply_theme_role(self.warning_label, "warning")
        self.warning_label.setVisible(False)
        layout.addWidget(self.warning_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok_button = buttons.button(QDialogButtonBox.Ok)
        cancel_button = buttons.button(QDialogButtonBox.Cancel)
        self.ok_button.setText("继续")
        cancel_button.setText("取消")
        apply_button_role(self.ok_button, "primary", pill=True)
        apply_button_role(cancel_button, "secondary")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._update_buttons()

    # -- layout combo ------------------------------------------------------

    def _recent_layouts(self) -> list[str]:
        app = self._settings.settings.get("app", {}) if self._settings else {}
        recent = app.get("recent_collage_layouts", [])
        if not isinstance(recent, list):
            return []
        return [
            value for value in recent
            if isinstance(value, str) and Path(value).is_file()
        ]

    def _populate_layouts(self) -> None:
        self.layout_combo.blockSignals(True)
        try:
            self.layout_combo.clear()
            self.layout_combo.addItem("新建排版", None)
            for path in self._recent_layouts():
                self.layout_combo.addItem(Path(path).name, path)
                index = self.layout_combo.count() - 1
                self.layout_combo.setItemData(index, path, Qt.ItemDataRole.ToolTipRole)
            self.layout_combo.addItem("浏览排版文件…", BROWSE_LAYOUT_TOKEN)
            self.layout_combo.setCurrentIndex(0)
        finally:
            self.layout_combo.blockSignals(False)
        self._layout_file = None
        self._clear_projects()
        self._set_layout_hint()

    def select_layout(self, path: str | Path) -> bool:
        """Select and (re)load a layout programmatically (also used by tests)."""
        text = str(path)
        index = self.layout_combo.findData(text)
        if index < 0:
            self.layout_combo.blockSignals(True)
            try:
                self.layout_combo.addItem(Path(text).name, text)
                index = self.layout_combo.count() - 1
                self.layout_combo.setItemData(index, text, Qt.ItemDataRole.ToolTipRole)
            finally:
                self.layout_combo.blockSignals(False)
        blocked = self.layout_combo.blockSignals(True)
        try:
            self.layout_combo.setCurrentIndex(index)
        finally:
            self.layout_combo.blockSignals(blocked)
        self._load_layout(Path(text))
        return self._layout_file is not None

    def _browse_layout(self) -> None:
        start = self._start_directory("last_collage_directory")
        path, _ = QFileDialog.getOpenFileName(
            self, "选择拼图排版文件", start, LAYOUT_FILTER
        )
        if not path:
            if self.layout_combo.currentData() == BROWSE_LAYOUT_TOKEN:
                self._reset_to_new_layout()
            return
        self.select_layout(path)

    def _reset_to_new_layout(self) -> None:
        self.layout_combo.blockSignals(True)
        try:
            self.layout_combo.setCurrentIndex(0)
        finally:
            self.layout_combo.blockSignals(False)
        self._layout_file = None
        self._clear_projects()
        self._set_layout_hint()

    def _on_layout_changed(self, index: int) -> None:
        data = self.layout_combo.itemData(index)
        if data == BROWSE_LAYOUT_TOKEN:
            self._browse_layout()
            return
        if not data:
            self._layout_file = None
            self._clear_projects()
            self._set_layout_hint()
            self._update_buttons()
            return
        self._load_layout(Path(str(data)))

    def _load_layout(self, path: Path) -> None:
        try:
            loaded = load_collage_layout(path)
        except ValueError as exc:
            QMessageBox.critical(self, "无法读取排版", str(exc))
            self._reset_to_new_layout()
            return
        self._layout_file = loaded
        self._clear_projects()
        self._set_project_paths([entry for entry in loaded.project_paths])
        self._set_layout_hint()
        self._refresh_issues()
        self._update_buttons()

    # -- project list ------------------------------------------------------

    def _clear_projects(self) -> None:
        self.project_list.clear()
        self._refresh_issues()

    def _set_project_paths(self, paths) -> None:
        self.project_list.clear()
        for path in paths:
            self._append_project(Path(path), select=False)
        self._update_buttons()

    def _append_project(self, path: Path, *, select: bool = True) -> bool:
        key = str(path).casefold()
        for row in range(self.project_list.count()):
            item = self.project_list.item(row)
            if str(item.data(ROLE_PATH)).casefold() == key:
                if select:
                    self.project_list.setCurrentRow(row)
                return False
        display = path.name or str(path)
        item = QListWidgetItem(display)
        item.setData(ROLE_PATH, str(path))
        item.setToolTip(str(path))
        self.project_list.addItem(item)
        if select:
            self.project_list.setCurrentRow(self.project_list.count() - 1)
        return True

    def add_project_paths(self, paths) -> None:
        for path in paths:
            self._append_project(Path(path))
        self._refresh_issues()

    def _choose_projects(self) -> None:
        start = self._start_directory("last_directory")
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择用于拼图的项目（可多选）", start, PROJECT_FILTER
        )
        if not paths:
            return
        self.add_project_paths(paths)

    def _remove_selected(self) -> None:
        rows = sorted(
            {self.project_list.row(item) for item in self.project_list.selectedItems()},
            reverse=True,
        )
        for row in rows:
            self.project_list.takeItem(row)
        self._refresh_issues()
        self._update_buttons()

    def _relocate_selected(self) -> None:
        row = self.project_list.currentRow()
        if row < 0:
            return
        item = self.project_list.item(row)
        old_path = Path(str(item.data(ROLE_PATH)))
        start = str(old_path.parent) if old_path.parent.exists() else self._start_directory(
            "last_collage_directory"
        )
        path, _ = QFileDialog.getOpenFileName(
            self, "重新定位项目文件", start, PROJECT_FILTER
        )
        if not path:
            return
        self.replace_project(old_path, Path(path))

    def replace_project(self, old_path: Path, new_path: Path) -> bool:
        """Point one listed project (and its layout references) at a new file."""
        old_text = str(old_path)
        replaced = False
        for row in range(self.project_list.count()):
            item = self.project_list.item(row)
            if str(item.data(ROLE_PATH)) != old_text:
                continue
            item.setData(ROLE_PATH, str(new_path))
            item.setText(new_path.name or str(new_path))
            item.setToolTip(str(new_path))
            replaced = True
        if self._layout_file is not None:
            for entry in self._layout_file.panels:
                if entry.project_path is None:
                    continue
                if str(entry.project_path) != old_text:
                    continue
                entry.project_path = new_path
                entry.project_raw = {
                    **entry.project_raw,
                    "file_name": new_path.name,
                    "absolute_path": str(new_path.resolve()),
                }
                entry.project_raw.pop("path", None)
                entry.project_raw.pop("size_bytes", None)
                entry.project_raw.pop("modified", None)
                entry.project_raw.pop("sha256", None)
        self._refresh_issues()
        self._update_buttons()
        return replaced

    # -- status ------------------------------------------------------------

    def project_paths(self) -> list[Path]:
        paths = []
        for row in range(self.project_list.count()):
            item = self.project_list.item(row)
            paths.append(Path(str(item.data(ROLE_PATH))))
        return paths

    def layout_file(self) -> CollageLayoutFile | None:
        return self._layout_file

    def _issue_for(self, path: Path) -> tuple[str, str]:
        if self._layout_file is None:
            return "", ""
        key = str(path).casefold()
        for issue in self._layout_file.issues:
            if issue.path and str(Path(issue.path)).casefold() == key:
                if issue.kind == "missing_file":
                    return "缺失", issue.message
                if issue.kind == "changed_file":
                    return "已修改", issue.message
        if self._layout_file.panels and all(
            entry.project_path is None
            or str(entry.project_path).casefold() != key
            for entry in self._layout_file.panels
        ):
            return "新增", "该文件不在排版记录中，不会出现在恢复的拼图里"
        return "正常", ""

    def _refresh_issues(self) -> None:
        if self._layout_file is not None:
            self._layout_file.issues = inspect_layout_files(self._layout_file)
        warnings: list[str] = []
        for row in range(self.project_list.count()):
            item = self.project_list.item(row)
            path = Path(str(item.data(ROLE_PATH)))
            status, message = self._issue_for(path)
            if status:
                item.setText(f"{path.name}　· {status}")
            else:
                item.setText(path.name or str(path))
            if message:
                item.setToolTip(f"{path}\n{message}")
            if status in {"缺失", "已修改"} and message and message not in warnings:
                warnings.append(message)
        if self._layout_file is not None:
            for message in self._layout_file.warnings:
                if message not in warnings:
                    warnings.append(message)
            listed = {str(path).casefold() for path in self.project_paths()}
            dropped = [
                entry.file_name
                for entry in self._layout_file.panels
                if not entry.blank
                and entry.project_path is not None
                and str(entry.project_path).casefold() not in listed
            ]
            if dropped:
                unique = list(dict.fromkeys(dropped))
                warnings.append(
                    f"已排除 {len(unique)} 个项目（{'、'.join(unique[:3])}），"
                    "其面板会以“项目未加载”提示框留在原位置"
                )
        self.warning_label.setText("\n".join(warnings[:6]) + ("\n……" if len(warnings) > 6 else ""))
        self.warning_label.setVisible(bool(warnings))
        self._set_layout_hint()

    def _set_layout_hint(self) -> None:
        loaded = self._layout_file
        if loaded is None:
            self.layout_hint.setText("新建排版：仅当前会话有效；需要复用请进入编辑器后“保存排版”。")
            return
        panels = len(loaded.panels)
        missing = sum(1 for issue in loaded.issues if issue.kind == "missing_file")
        changed = sum(1 for issue in loaded.issues if issue.kind == "changed_file")
        detail = [
            f"{loaded.layout.page_width_mm:.0f} mm 宽",
            f"{loaded.layout.columns} 列",
            f"{panels} 个面板",
        ]
        if missing:
            detail.append(f"{missing} 个项目缺失")
        if changed:
            detail.append(f"{changed} 个项目已修改")
        self.layout_hint.setText(
            "已读取排版：" + "，".join(detail) + "。缺失项会以提示框留在原位置。"
        )

    def _update_buttons(self) -> None:
        row = self.project_list.currentRow()
        self.relocate_btn.setEnabled(row >= 0 and self._layout_file is not None)
        self.remove_project_btn.setEnabled(self.project_list.count() > 0)
        has_layout = self._layout_file is not None and bool(self._layout_file.panels)
        self.ok_button.setEnabled(bool(self.project_paths()) or has_layout)

    # -- misc --------------------------------------------------------------

    def _start_directory(self, key: str) -> str:
        if not self._settings:
            return ""
        app = self._settings.settings.get("app", {})
        text = app.get(key, "") if isinstance(app, dict) else ""
        return text if isinstance(text, str) and Path(text).is_dir() else ""

    def accept(self) -> None:
        paths = self.project_paths()
        if not paths and not (self._layout_file is not None and self._layout_file.panels):
            return
        duplicates = duplicate_basenames(paths)
        if duplicates:
            QMessageBox.critical(
                self,
                "不能打开同名项目",
                "拼图限制不能同时打开同名文件：\n\n"
                + "\n".join(duplicates)
                + "\n\n请移除其中的同名文件后重试。",
            )
            return
        super().accept()


__all__ = ["CollageEntryDialog"]
