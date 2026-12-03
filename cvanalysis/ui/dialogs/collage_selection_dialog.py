# -*- coding: utf-8 -*-
"""Choose project plot tabs for a multi-project collage."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QSizePolicy,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from cvanalysis.plotting.collage import (
    CollagePanel,
    PanelSource,
    aspect_ratio_warnings,
    baseline_aspect_ratio,
)
from cvanalysis.services.collage_service import CollageProject, panel_source_from_plot
from cvanalysis.ui.layout import fit_dialog
from cvanalysis.ui.theme import apply_button_role, apply_theme_role


class CollageSelectionDialog(QDialog):
    """Select one or more tabs from independently loaded projects."""

    def __init__(
        self,
        projects: list[CollageProject],
        *,
        user_presets: dict | None = None,
        color_config: dict | None = None,
        text_values: dict | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.projects = projects
        self.user_presets = user_presets or {}
        self.color_config = color_config or {}
        self.text_values = text_values or {}
        self._checked_order: list[tuple[int, int]] = []
        self._sources: dict[tuple[int, int], PanelSource] = {}
        self._sources_list: list[PanelSource] = []
        self._preview_pixmaps: dict[tuple[int, int], QPixmap] = {}
        self._syncing = False
        self.setWindowTitle("选择拼图标签页")
        self._build_ui()
        self._populate()
        fit_dialog(self, 1040, 600, min_width=780, min_height=440)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        hint = QLabel(
            "展开项目并勾选要拼图的标签页。第一个勾选的图作为基准；"
            "其余图坐标区宽高比不同时会提示，但可以强制忽略警告继续。"
            "带有右侧 Y 轴的图建议放在最右列。"
        )
        hint.setWordWrap(True)
        apply_theme_role(hint, "hint")
        layout.addWidget(hint)

        tree_row = QHBoxLayout()
        tree_row.setSpacing(8)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["项目 / 标签页", "信息"])
        self.tree.setColumnWidth(0, 360)
        self.tree.setIconSize(QSize(64, 42))
        self.tree.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.tree.currentItemChanged.connect(self._update_selected_preview)
        tree_row.addWidget(self.tree, 1)

        preview_group = QGroupBox("预览")
        preview_layout = QVBoxLayout(preview_group)
        preview_layout.setContentsMargins(8, 22, 8, 8)
        self.preview_label = QLabel("选择一张图查看普通清晰度预览")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setMinimumSize(360, 250)
        self.preview_label.setMaximumWidth(480)
        self.preview_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        apply_theme_role(self.preview_label, "hint")
        preview_layout.addWidget(self.preview_label, 1)
        tree_row.addWidget(preview_group, 0)
        layout.addLayout(tree_row, 1)

        self.baseline_label = QLabel("尚未选择图")
        apply_theme_role(self.baseline_label, "muted")
        self.baseline_label.setWordWrap(True)
        layout.addWidget(self.baseline_label)

        self.warning_label = QLabel()
        self.warning_label.setWordWrap(True)
        apply_theme_role(self.warning_label, "warning")
        layout.addWidget(self.warning_label)

        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        apply_theme_role(self.error_label, "error")
        layout.addWidget(self.error_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok_button = buttons.button(QDialogButtonBox.Ok)
        cancel_button = buttons.button(QDialogButtonBox.Cancel)
        self.ok_button.setText("进入拼图")
        cancel_button.setText("取消")
        apply_button_role(self.ok_button, "primary", pill=True)
        apply_button_role(cancel_button, "secondary")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.ok_button.setEnabled(False)

    def _populate(self) -> None:
        self._syncing = True
        try:
            for project_index, project in enumerate(self.projects):
                root = QTreeWidgetItem(self.tree)
                root.setText(0, project.name)
                root.setToolTip(0, str(project.path))
                if project.state is not None:
                    root.setText(1, f"{len(project.state.plots)} 个图")
                elif project.error:
                    root.setText(1, "加载失败")
                    root.setToolTip(1, project.error)
                else:
                    root.setText(1, "无可用图")
                if not project.available:
                    root.setDisabled(True)
                    continue
                for plot_index, spec in enumerate(project.state.plots):
                    child = QTreeWidgetItem(root)
                    tab_name = (spec.tab_name.strip() if isinstance(spec.tab_name, str) else "") or spec.label
                    child.setText(0, tab_name)
                    child.setToolTip(0, f"{project.name} — {spec.label}")
                    has_data = bool(spec.run_ids)
                    child.setText(1, spec.label if has_data else f"{spec.label}（无数据）")
                    if project.right_axes.get(plot_index):
                        child.setText(1, child.text(1) + " · 右侧轴")
                    flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                    if has_data:
                        flags |= Qt.ItemFlag.ItemIsUserCheckable
                    child.setFlags(flags)
                    child.setCheckState(0, Qt.CheckState.Unchecked)
                    child.setData(0, Qt.ItemDataRole.UserRole, (project_index, plot_index, has_data))
                    preview = project.previews.get(plot_index)
                    if preview:
                        image = QImage.fromData(preview)
                        if not image.isNull():
                            pixmap = QPixmap.fromImage(image)
                            self._preview_pixmaps[(project_index, plot_index)] = pixmap
                            child.setIcon(
                                0,
                                QIcon(
                                    pixmap.scaled(
                                        64,
                                        42,
                                        Qt.AspectRatioMode.KeepAspectRatio,
                                        Qt.TransformationMode.SmoothTransformation,
                                    )
                                ),
                            )
                    if not has_data:
                        child.setDisabled(True)
            self.tree.expandAll()
        finally:
            self._syncing = False
        self._update_summary()

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._syncing:
            return
        key = item.data(0, Qt.ItemDataRole.UserRole)
        if not key:
            return
        project_index, plot_index, has_data = key
        if not has_data:
            return
        key_pair = (project_index, plot_index)
        checked = item.checkState(0) == Qt.CheckState.Checked
        self._syncing = True
        try:
            if checked and key_pair not in self._checked_order:
                self._checked_order.append(key_pair)
            elif not checked and key_pair in self._checked_order:
                self._checked_order.remove(key_pair)
        finally:
            self._syncing = False
        self._sources = {}
        if checked:
            self._update_selected_preview(item)
        self._update_summary()

    def _selected_items(self) -> list[tuple[int, int]]:
        return list(self._checked_order)

    def _update_selected_preview(self, current, previous=None) -> None:
        if current is None:
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText("选择一张图查看普通清晰度预览")
            return
        key = current.data(0, Qt.ItemDataRole.UserRole)
        if not key:
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText("项目文件")
            return
        project_index, plot_index, has_data = key
        pixmap = self._preview_pixmaps.get((project_index, plot_index))
        if pixmap is None or pixmap.isNull():
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText("无可用预览")
            return
        target = self.preview_label.size()
        self.preview_label.setPixmap(
            pixmap.scaled(
                max(1, target.width() - 4),
                max(1, target.height() - 4),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _update_summary(self) -> None:
        sources: list[PanelSource] = []
        errors: list[str] = []
        for project_index, plot_index in self._checked_order:
            project = self.projects[project_index]
            try:
                source = panel_source_from_plot(
                    project,
                    plot_index,
                    user_presets=self.user_presets,
                    color_config=self.color_config,
                    text_values=self.text_values,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{project.name}：{exc}")
                continue
            sources.append(source)
            self._sources[(project_index, plot_index)] = source
        self._sources_list = sources
        if sources:
            baseline = sources[0]
            ratio = baseline_aspect_ratio([CollagePanel(source) for source in sources])
            self.baseline_label.setText(
                f"基准：{baseline.display_name}（坐标区宽高比 {ratio:.4f}）；"
                f"已选 {len(sources)} 张图"
            )
        else:
            self.baseline_label.setText("尚未选择图")
        warnings = aspect_ratio_warnings([CollagePanel(source) for source in sources])
        for project in self.projects:
            if project.error:
                warnings.append(f"{project.name} 加载失败：{project.error}")
            elif project.warnings:
                warnings.extend(f"{project.name}：{message}" for message in project.warnings[:3])
        self.warning_label.setText("\n".join(warnings[:8]) + ("\n……" if len(warnings) > 8 else ""))
        self.error_label.setText("\n".join(errors))
        self.ok_button.setEnabled(bool(sources))

    def selected_sources(self) -> list[PanelSource]:
        return list(self._sources_list)

    def accept(self) -> None:
        sources = self.selected_sources()
        if not sources:
            return
        warnings = aspect_ratio_warnings([CollagePanel(source) for source in sources])
        project_errors = [
            f"{project.name}：{project.error}"
            for project in self.projects
            if project.error
        ]
        if warnings or project_errors:
            text = "\n".join([*warnings[:8], *project_errors[:5]])
            if len(warnings) + len(project_errors) > 13:
                text += "\n……"
            answer = QMessageBox.warning(
                self,
                "拼图前的警告",
                "以下项目或图的加载/比例存在警告：\n\n"
                + text
                + "\n\n仍要忽略警告并进入拼图吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        super().accept()


__all__ = ["CollageSelectionDialog"]
