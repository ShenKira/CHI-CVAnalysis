# -*- coding: utf-8 -*-
"""Non-modal editor for arranging multiple project plots into one figure."""

from __future__ import annotations

import math
import os
from pathlib import Path

from PySide6.QtCore import QSize, QTimer, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QIcon, QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from cvanalysis.plotting.collage import (
    DEFAULT_LABEL_OFFSET_PT,
    DEFAULT_PAGE_WIDTH_MM,
    MAX_ASPECT_RATIO,
    MAX_LABEL_SIZE_PT,
    MAX_USER_TYPOGRAPHY_SCALE,
    MIN_ASPECT_RATIO,
    MIN_GUTTER_MM,
    MIN_LABEL_SIZE_PT,
    MIN_USER_TYPOGRAPHY_SCALE,
    NUMBER_STYLES,
    CollageConflict,
    CollageLayout,
    CollagePanel,
    CollageRenderResult,
    aspect_ratio_warnings,
    build_collage_figure,
    right_axis_placement_warnings,
)
from cvanalysis.plotting.export import export_figure
from cvanalysis.plotting.style import PlotStyle
from cvanalysis.services.collage_layout_service import (
    COLLAGE_LAYOUT_SUFFIX,
    save_collage_layout,
)
from cvanalysis.ui.layout import fit_dialog
from cvanalysis.ui.theme import apply_button_role, apply_theme_role
from cvanalysis.ui.widgets.plot_tab import AutoResizeCanvas
from cvanalysis.ui.workers import TaskThread

LAYOUT_FILTER = (
    f"CVAnalysis 拼图排版 (*{COLLAGE_LAYOUT_SUFFIX});;JSON 文件 (*.json);;所有文件 (*)"
)
SAVE_PROMPT_ENV = "CVANALYSIS_DISABLE_SAVE_PROMPTS"
# Test/automation bypass for the first-preview "auto correct?" question.
AUTO_CORRECT_PROMPT_ENV = "CVANALYSIS_DISABLE_COLLAGE_PROMPTS"


class CollageOrderTable(QTableWidget):
    """Ordered panel table with row drag support."""

    move_requested = Signal(int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._drag_source_row = -1

    def startDrag(self, supported_actions):
        self._drag_source_row = self.currentRow()
        super().startDrag(supported_actions)

    def dropEvent(self, event):
        source = self._drag_source_row
        if source < 0:
            source = self.currentRow()
        position = event.position().toPoint()
        target = self.rowAt(position.y())
        if target < 0:
            target = self.rowCount() - 1
        self._drag_source_row = -1
        if source >= 0 and target >= 0 and source != target:
            self.move_requested.emit(source, target)
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()


class CollagePreviewHost(QWidget):
    """Fit a fixed-aspect Matplotlib canvas inside the available preview area."""

    def __init__(self, canvas, logical_size, parent=None):
        super().__init__(parent)
        self.canvas = canvas
        self.logical_size = tuple(float(value) for value in logical_size)
        canvas.setParent(self)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        area = self.contentsRect()
        if area.width() < 20 or area.height() < 20:
            return
        ratio = self.logical_size[0] / max(self.logical_size[1], 1e-9)
        if area.width() / max(area.height(), 1) > ratio:
            height = area.height()
            width = int(height * ratio)
        else:
            width = area.width()
            height = int(width / ratio)
        width = max(1, width)
        height = max(1, height)
        self.canvas.setGeometry(
            area.x() + max(0, (area.width() - width) // 2),
            area.y() + max(0, (area.height() - height) // 2),
            width,
            height,
        )
        self.canvas.set_logical_size(self.logical_size)


class CollageEditorDialog(QDialog):
    message = Signal(str)
    warning_reported = Signal(object)
    layout_saved = Signal(str)

    def __init__(
        self,
        panels: list[CollagePanel],
        *,
        layout: CollageLayout | None = None,
        layout_path: str | Path | None = None,
        baseline_index: int | None = None,
        initial_warnings: list[str] | None = None,
        export_settings: dict | None = None,
        parent=None,
    ):
        super().__init__(parent)
        if not panels:
            raise ValueError("拼图至少需要一个面板")
        if (
            baseline_index is not None
            and 0 <= baseline_index < len(panels)
            and panels[baseline_index].source is not None
        ):
            self._baseline_source = panels[baseline_index].source
        else:
            self._baseline_source = next(
                (panel.source for panel in panels if panel.source is not None),
                None,
            )
        self._panels = [panel.copy() for panel in panels]
        self._layout_path = Path(layout_path) if layout_path else None
        self._dirty = False
        self._initial_warnings = list(initial_warnings or [])
        # Renderer diagnostics surfaced once when the projects were imported;
        # they do not affect the drawing and must not repeat on every edit.
        self._import_diagnostics = self._collect_import_diagnostics()
        if self._import_diagnostics:
            self._initial_warnings.extend(self._import_diagnostics)
        self._export_settings = dict(export_settings or {})
        self._syncing_label = False
        self._syncing_table = False
        self._result: CollageRenderResult | None = None
        self._canvas: AutoResizeCanvas | None = None
        self._preview_host: CollagePreviewHost | None = None
        self._preview_thread: TaskThread | None = None
        self._preview_pending = False
        self._preview_generation = 0
        self._closing_preview = False
        self._last_preview_signature = None
        # None until the first preview reports whether the saved settings still
        # fit; True/False afterwards is the user's session-wide decision.
        self._auto_correct: bool | None = None
        # A warning is shown once per editor session unless its text changes.
        self._reported_warnings: set[str] = set()
        self.setWindowTitle("多项目拼图")
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self._build_ui()
        fit_dialog(self, 1220, 820, min_width=900, min_height=620)
        if layout is not None:
            self._apply_layout(layout)
        self._rebuild_table(0)
        self._update_layout_label()
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(150)
        self._preview_timer.timeout.connect(self._refresh_preview)
        self._refresh_preview()

    def _collect_import_diagnostics(self) -> list[str]:
        messages: list[str] = []
        for panel in self._panels:
            source = panel.source
            if source is None:
                continue
            for message in getattr(source, "diagnostics", ()):
                text = f"{source.display_name}：{message}"
                if text not in messages:
                    messages.append(text)
        return messages

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)
        splitter = QHBoxLayout()
        splitter.setSpacing(8)
        root.addLayout(splitter, 1)

        left = QScrollArea()
        left.setWidgetResizable(True)
        left.setFrameShape(QFrame.NoFrame)
        left.setMinimumWidth(380)
        content = QWidget()
        left_layout = QVBoxLayout(content)
        left_layout.setContentsMargins(2, 2, 2, 2)
        left_layout.setSpacing(10)
        left.setWidget(content)
        splitter.addWidget(left, 0)

        order_group = QGroupBox("图片顺序")
        order_layout = QVBoxLayout(order_group)
        order_layout.setContentsMargins(8, 22, 8, 8)
        self.table = CollageOrderTable()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["#", "文件", "标签页", "比例"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setDragEnabled(True)
        self.table.setAcceptDrops(True)
        self.table.setDropIndicatorShown(True)
        self.table.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.table.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.table.setDragDropOverwriteMode(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.setIconSize(QSize(48, 32))
        self.table.setMinimumHeight(220)
        self.table.itemSelectionChanged.connect(self._on_table_selection_changed)
        self.table.move_requested.connect(
            self._move_panel, Qt.ConnectionType.QueuedConnection
        )
        order_layout.addWidget(self.table, 1)
        self.baseline_label = QLabel("基准：—")
        self.baseline_label.setWordWrap(True)
        apply_theme_role(self.baseline_label, "hint")
        order_layout.addWidget(self.baseline_label)
        self.layout_label = QLabel("排版：未保存（仅本次会话）")
        self.layout_label.setWordWrap(True)
        apply_theme_role(self.layout_label, "hint")
        self.layout_label.setToolTip(
            "保存排版会把引用的项目文件、面板顺序、空白占位、编号和版面参数写入 "
            f"{COLLAGE_LAYOUT_SUFFIX} 文件；不会写入各 .cvproj 项目。"
        )
        order_layout.addWidget(self.layout_label)
        order_buttons = QHBoxLayout()
        self.add_blank_btn = QPushButton("添加空白占位")
        self.remove_btn = QPushButton("删除所选")
        self.up_btn = QPushButton("上移")
        self.down_btn = QPushButton("下移")
        for button in (self.add_blank_btn, self.remove_btn, self.up_btn, self.down_btn):
            apply_button_role(button, "secondary")
        self.add_blank_btn.clicked.connect(self._add_blank)
        self.remove_btn.clicked.connect(self._remove_current)
        self.up_btn.clicked.connect(lambda: self._move_current(-1))
        self.down_btn.clicked.connect(lambda: self._move_current(1))
        order_buttons.addWidget(self.add_blank_btn)
        order_buttons.addWidget(self.remove_btn)
        order_buttons.addStretch(1)
        order_buttons.addWidget(self.up_btn)
        order_buttons.addWidget(self.down_btn)
        order_layout.addLayout(order_buttons)
        left_layout.addWidget(order_group)

        layout_group = QGroupBox("版面")
        layout_form = QFormLayout(layout_group)
        layout_form.setContentsMargins(9, 22, 9, 9)
        layout_form.setHorizontalSpacing(8)
        layout_form.setVerticalSpacing(7)
        self.page_width_spin = self._double_spin(50.0, 400.0, DEFAULT_PAGE_WIDTH_MM, 1, " mm")
        self.fraction_spin = self._double_spin(2.0, 100.0, 100.0, 1, " %")
        self.gap_spin = self._double_spin(0.0, 10.0, MIN_GUTTER_MM, 1, " mm")
        self.gap_spin.setSingleStep(0.1)
        self.gap_spin.setToolTip("坐标框之间的额外间距；文字/刻度的实际占位会在此基础上保留")
        self.sync_typography_cb = QCheckBox("统一字体与线宽为基准图的目标尺寸")
        self.sync_typography_cb.setChecked(True)
        self.sync_typography_cb.setToolTip(
            "开启后所有面板使用基准图的字号阶梯和线宽；关闭时保留各图原样式。"
            "字号与线宽按论文目标尺寸（页面上的实际 pt）绘制，不随页面宽度、总宽占比或列数缩小："
            "把总宽调小只是让图形占版面更少，文字相对更大、更清楚；边距和坐标框会自动重算。"
        )
        self.typography_scale_spin = self._double_spin(
            MIN_USER_TYPOGRAPHY_SCALE * 100.0,
            MAX_USER_TYPOGRAPHY_SCALE * 100.0,
            100.0,
            0,
            " %",
        )
        self.typography_scale_spin.setSingleStep(5.0)
        self.typography_scale_spin.setToolTip(
            "整体放大/缩小字号、刻度、图例和线宽；100% 使用论文目标字号。"
            "它与页面宽度无关，调小总宽不会再压小文字。"
        )
        self.force_aspect_cb = QCheckBox("强制所有图坐标区使用同一宽高比")
        self.force_aspect_cb.setToolTip("控制坐标轴框线区域，而不是整张子图或页面单元格的宽高比")
        self.ratio_spin = self._double_spin(0.1, 10.0, 4.0 / 3.0, 4, "")
        self.ratio_spin.setSingleStep(0.001)
        self.ratio_spin.setToolTip("坐标轴框线区域的宽 ÷ 高，例如 4:3 输入 1.3333")
        self.ratio_spin.setEnabled(False)
        self.columns_spin = QSpinBox()
        self.columns_spin.setRange(1, 6)
        self.columns_spin.setValue(2)
        self.flow_combo = QComboBox()
        self.flow_combo.addItem("先行后列（左→右，上→下）", "row")
        self.flow_combo.addItem("先列后行（上→下，左→右）", "column")
        self.number_style_combo = QComboBox()
        for label, key in (
            ("1, 2, 3", "1"),
            ("1., 2., 3.", "1."),
            ("(1), (2), (3)", "(1)"),
            ("a, b, c", "a"),
            ("a., b., c.", "a."),
            ("(a), (b), (c)", "(a)"),
            ("A, B, C", "A"),
            ("A., B., C.", "A."),
            ("(A), (B), (C)", "(A)"),
        ):
            self.number_style_combo.addItem(label, key)
        layout_form.addRow("页面宽度:", self.page_width_spin)
        layout_form.addRow("总宽占页面:", self.fraction_spin)
        layout_form.addRow("面板间距(行/列):", self.gap_spin)
        layout_form.addRow("字号/线宽缩放:", self.typography_scale_spin)
        layout_form.addRow(self.sync_typography_cb)
        layout_form.addRow(self.force_aspect_cb)
        layout_form.addRow("指定坐标区宽高比:", self.ratio_spin)
        layout_form.addRow("列数:", self.columns_spin)
        layout_form.addRow("排列顺序:", self.flow_combo)
        layout_form.addRow("编号样式:", self.number_style_combo)
        left_layout.addWidget(layout_group)

        self.label_group = QGroupBox("所选子图编号")
        label_group = self.label_group
        label_form = QFormLayout(label_group)
        label_form.setContentsMargins(9, 22, 9, 9)
        label_form.setHorizontalSpacing(8)
        label_form.setVerticalSpacing(7)
        self.label_visible_cb = QCheckBox("显示编号")
        self.label_visible_cb.setChecked(True)
        self.label_text_edit = QLineEdit()
        self.label_text_edit.setPlaceholderText("留空使用自动编号")
        self.label_anchor_combo = QComboBox()
        for label, key in (
            ("左上", "top-left"),
            ("上中", "top-center"),
            ("右上", "top-right"),
            ("左中", "center-left"),
            ("居中", "center"),
            ("右中", "center-right"),
            ("左下", "bottom-left"),
            ("下中", "bottom-center"),
            ("右下", "bottom-right"),
        ):
            self.label_anchor_combo.addItem(label, key)
        self.label_dx_spin = self._double_spin(-100.0, 100.0, DEFAULT_LABEL_OFFSET_PT, 1, " pt")
        self.label_dy_spin = self._double_spin(-100.0, 100.0, DEFAULT_LABEL_OFFSET_PT, 1, " pt")
        self.label_dx_spin.setSingleStep(0.5)
        self.label_dy_spin.setSingleStep(0.5)
        self.label_size_cb = QCheckBox("自定义编号字号")
        self.label_size_cb.setToolTip("不勾选时编号字号跟随面板注释字号（已含字号/线宽缩放）")
        self.label_size_spin = self._double_spin(MIN_LABEL_SIZE_PT, MAX_LABEL_SIZE_PT, 10.0, 1, " pt")
        self.label_size_spin.setSingleStep(0.5)
        self.label_size_spin.setEnabled(False)
        label_form.addRow(self.label_visible_cb)
        label_form.addRow("自定义文字:", self.label_text_edit)
        label_form.addRow("基准位置:", self.label_anchor_combo)
        label_form.addRow("水平偏移:", self.label_dx_spin)
        label_form.addRow("垂直偏移:", self.label_dy_spin)
        label_size_row = QHBoxLayout()
        label_size_row.setSpacing(8)
        label_size_row.addWidget(self.label_size_cb)
        label_size_row.addWidget(self.label_size_spin, 1)
        label_form.addRow("编号字号:", label_size_row)
        label_buttons = QHBoxLayout()
        self.reset_label_btn = QPushButton("恢复左上角")
        self.apply_label_all_btn = QPushButton("应用到全部")
        for button in (self.reset_label_btn, self.apply_label_all_btn):
            apply_button_role(button, "secondary")
        self.reset_label_btn.clicked.connect(self._reset_label)
        self.apply_label_all_btn.clicked.connect(self._apply_label_to_all)
        label_buttons.addWidget(self.reset_label_btn)
        label_buttons.addWidget(self.apply_label_all_btn)
        label_form.addRow(label_buttons)
        left_layout.addWidget(label_group)
        hint = QLabel("数值和文字输入在按回车或移开焦点后刷新预览；选择项立即刷新。")
        hint.setWordWrap(True)
        apply_theme_role(hint, "hint")
        left_layout.addWidget(hint)
        left_layout.addStretch(1)

        preview_panel = QWidget()
        preview_panel.setProperty("themeRole", "canvas-host")
        preview_layout = QVBoxLayout(preview_panel)
        preview_layout.setContentsMargins(6, 6, 6, 6)
        preview_layout.setSpacing(4)
        self.preview_layout = QVBoxLayout()
        self.preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.addLayout(self.preview_layout, 1)
        self.preview_status = QLabel("正在生成预览...")
        self.preview_status.setWordWrap(True)
        apply_theme_role(self.preview_status, "hint")
        preview_layout.addWidget(self.preview_status)
        self.diagnostic_label = QLabel()
        self.diagnostic_label.setWordWrap(True)
        apply_theme_role(self.diagnostic_label, "warning")
        self.diagnostic_label.setVisible(False)
        preview_layout.addWidget(self.diagnostic_label)
        splitter.addWidget(preview_panel, 1)

        self.info_label = QLabel()
        self.info_label.setWordWrap(True)
        apply_theme_role(self.info_label, "hint")
        root.addWidget(self.info_label)
        footer = QHBoxLayout()
        self.message_label = QLabel()
        self.message_label.setWordWrap(True)
        apply_theme_role(self.message_label, "hint")
        footer.addWidget(self.message_label, 1)
        self.save_layout_btn = QPushButton("保存排版")
        self.save_layout_as_btn = QPushButton("另存排版…")
        self.export_btn = QPushButton("导出拼图...")
        self.close_btn = QPushButton("关闭")
        apply_button_role(self.save_layout_btn, "secondary")
        apply_button_role(self.save_layout_as_btn, "secondary")
        apply_button_role(self.export_btn, "primary", pill=True)
        apply_button_role(self.close_btn, "secondary")
        self.save_layout_btn.clicked.connect(self.save_layout)
        self.save_layout_as_btn.clicked.connect(self.save_layout_as)
        self.export_btn.clicked.connect(self.export_collage)
        self.close_btn.clicked.connect(self._request_close)
        footer.addWidget(self.save_layout_btn)
        footer.addWidget(self.save_layout_as_btn)
        footer.addWidget(self.export_btn)
        footer.addWidget(self.close_btn)
        root.addLayout(footer)
        self._save_shortcut = QShortcut(QKeySequence.StandardKey.Save, self)
        self._save_shortcut.activated.connect(self.save_layout)

        for widget in (
            self.page_width_spin,
            self.fraction_spin,
            self.gap_spin,
            self.typography_scale_spin,
            self.columns_spin,
        ):
            widget.editingFinished.connect(self._schedule_preview)
        self.sync_typography_cb.toggled.connect(self._schedule_preview)
        self.force_aspect_cb.toggled.connect(self._force_aspect_changed)
        self.ratio_spin.editingFinished.connect(self._schedule_preview)
        self.flow_combo.currentIndexChanged.connect(self._schedule_preview)
        self.number_style_combo.currentIndexChanged.connect(self._on_number_style_changed)
        self.label_visible_cb.toggled.connect(self._on_label_control_changed)
        self.label_text_edit.editingFinished.connect(self._on_label_control_changed)
        self.label_anchor_combo.currentIndexChanged.connect(self._on_label_control_changed)
        self.label_dx_spin.editingFinished.connect(self._on_label_control_changed)
        self.label_dy_spin.editingFinished.connect(self._on_label_control_changed)
        self.label_size_cb.toggled.connect(self._on_label_size_toggled)
        self.label_size_spin.editingFinished.connect(self._on_label_control_changed)

    def _on_number_style_changed(self, *_args) -> None:
        self._update_label_group_title()
        self._schedule_preview()

    def _on_label_size_toggled(self, checked: bool) -> None:
        self.label_size_spin.setEnabled(bool(checked))
        self._on_label_control_changed()

    def _update_label_group_title(self) -> None:
        """Show which panel the number controls currently edit."""
        index = self._current_index()
        if not (0 <= index < len(self._panels)):
            self.label_group.setTitle("所选子图编号")
            return
        panel = self._panels[index]
        if panel.is_blank:
            self.label_group.setTitle(f"所选子图编号（第 {index + 1} 个：空白占位，不编号）")
            return
        style_key = str(self.number_style_combo.currentData() or "1")
        text = panel.label.text.strip()
        if text:
            shown = text
        else:
            sequence = sum(
                1 for item in self._panels[: index + 1] if not item.is_blank
            )
            shown = NUMBER_STYLES[style_key](sequence)
        state = "" if panel.label.visible else "，已隐藏"
        self.label_group.setTitle(
            f"所选子图编号（第 {index + 1} 个 → “{shown}”{state}）"
        )

    @staticmethod
    def _double_spin(minimum: float, maximum: float, value: float, decimals: int, suffix: str) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(minimum, maximum)
        spin.setDecimals(decimals)
        spin.setValue(value)
        if suffix:
            spin.setSuffix(suffix)
        return spin

    def _current_index(self) -> int:
        row = self.table.currentRow()
        return row if 0 <= row < len(self._panels) else -1

    def _rebuild_table(self, select_index: int | None = None) -> None:
        current = self._current_index() if select_index is None else select_index
        self._syncing_table = True
        try:
            self.table.setRowCount(len(self._panels))
            for row, panel in enumerate(self._panels):
                number = str(row + 1)
                if panel.source is not None:
                    file_text = panel.source.file_name
                    tab_text = panel.source.tab_name
                    if panel.source.has_right_axis:
                        tab_text += " · 右轴"
                    ratio_text = f"{panel.source.aspect_ratio:.3f}"
                    tooltip = panel.source.display_name
                elif panel.missing is not None:
                    file_text = "缺失"
                    tab_text = "缺失占位"
                    ratio_text = "—"
                    tooltip = panel.missing.text.replace("\n", " ")
                else:
                    file_text = "—"
                    tab_text = "空白占位"
                    ratio_text = "—"
                    tooltip = "空白占位"
                values = (number, file_text, tab_text, ratio_text)
                for column, text in enumerate(values):
                    item = QTableWidgetItem(text)
                    item.setFlags(
                        item.flags()
                        | Qt.ItemFlag.ItemIsDragEnabled
                        | Qt.ItemFlag.ItemIsDropEnabled
                    )
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, row)
                    if column == 1 and panel.source is not None and panel.source.preview_png:
                        image = QImage.fromData(panel.source.preview_png)
                        if not image.isNull():
                            item.setIcon(
                                QIcon(
                                    QPixmap.fromImage(image).scaled(
                                        48,
                                        32,
                                        Qt.AspectRatioMode.KeepAspectRatio,
                                        Qt.TransformationMode.SmoothTransformation,
                                    )
                                )
                            )
                    if panel.source is not None:
                        item.setToolTip(tooltip)
                    elif panel.missing is not None:
                        item.setToolTip(tooltip)
                        item.setForeground(QBrush(QColor("#b3261e")))
                    self.table.setItem(row, column, item)
            self.table.resizeColumnsToContents()
            self.table.horizontalHeader().setStretchLastSection(True)
            if self._panels:
                row = min(max(0, current), len(self._panels) - 1)
                self.table.selectRow(row)
        finally:
            self._syncing_table = False
        self.remove_btn.setEnabled(bool(self._panels))
        self.up_btn.setEnabled(self._current_index() > 0)
        self.down_btn.setEnabled(0 <= self._current_index() < len(self._panels) - 1)
        self._load_label_controls()

    def _on_table_selection_changed(self) -> None:
        self._load_label_controls()
        self.up_btn.setEnabled(self._current_index() > 0)
        self.down_btn.setEnabled(0 <= self._current_index() < len(self._panels) - 1)

    def _load_label_controls(self) -> None:
        index = self._current_index()
        enabled = (
            0 <= index < len(self._panels) and not self._panels[index].is_blank
        )
        for widget in (
            self.label_visible_cb,
            self.label_text_edit,
            self.label_anchor_combo,
            self.label_dx_spin,
            self.label_dy_spin,
            self.label_size_cb,
            self.reset_label_btn,
            self.apply_label_all_btn,
        ):
            widget.setEnabled(enabled)
        if not enabled:
            self.label_size_spin.setEnabled(False)
            self._update_label_group_title()
            return
        label = self._panels[index].label
        self._syncing_label = True
        try:
            self.label_visible_cb.setChecked(label.visible)
            self.label_text_edit.setText(label.text)
            anchor_index = self.label_anchor_combo.findData(label.anchor)
            self.label_anchor_combo.setCurrentIndex(max(0, anchor_index))
            self.label_dx_spin.setValue(label.dx_pt)
            self.label_dy_spin.setValue(label.dy_pt)
            automatic = label.size_pt is None
            self.label_size_cb.setChecked(not automatic)
            self.label_size_spin.setEnabled(not automatic)
            self.label_size_spin.setValue(
                float(label.size_pt) if not automatic else self._effective_label_size()
            )
        finally:
            self._syncing_label = False
        self._update_label_group_title()

    def _effective_label_size(self) -> float:
        """Current drawn number size, used as the starting point when enabling."""
        if self._result is not None and getattr(self._result.figure, "texts", None):
            for text in self._result.figure.texts:
                try:
                    return float(text.get_fontsize())
                except Exception:
                    break
        return 10.0

    def _on_label_control_changed(self, *args) -> None:
        if self._syncing_label:
            return
        index = self._current_index()
        if not (0 <= index < len(self._panels)):
            return
        panel = self._panels[index]
        if panel.is_blank:
            return
        panel.label.visible = self.label_visible_cb.isChecked()
        panel.label.text = self.label_text_edit.text()
        panel.label.anchor = str(self.label_anchor_combo.currentData() or "top-left")
        panel.label.dx_pt = self.label_dx_spin.value()
        panel.label.dy_pt = self.label_dy_spin.value()
        panel.label.size_pt = (
            float(self.label_size_spin.value()) if self.label_size_cb.isChecked() else None
        )
        self._update_label_group_title()
        self._schedule_preview()

    def _reset_label(self) -> None:
        index = self._current_index()
        if not (0 <= index < len(self._panels)) or self._panels[index].is_blank:
            return
        self._syncing_label = True
        try:
            self.label_anchor_combo.setCurrentIndex(0)
            self.label_dx_spin.setValue(DEFAULT_LABEL_OFFSET_PT)
            self.label_dy_spin.setValue(DEFAULT_LABEL_OFFSET_PT)
        finally:
            self._syncing_label = False
        self._on_label_control_changed()

    def _apply_label_to_all(self) -> None:
        index = self._current_index()
        if not (0 <= index < len(self._panels)) or self._panels[index].is_blank:
            return
        label = self._panels[index].label
        for panel in self._panels:
            if not panel.is_blank:
                panel.label = label.copy()
        self._schedule_preview()

    def _add_blank(self) -> None:
        self._panels.append(CollagePanel())
        self._rebuild_table(len(self._panels) - 1)
        self._schedule_preview()

    def _remove_current(self) -> None:
        index = self._current_index()
        if not (0 <= index < len(self._panels)) or len(self._panels) <= 1:
            return
        self._panels.pop(index)
        if self._baseline_source is not None and not any(
            panel.source is self._baseline_source for panel in self._panels
        ):
            self._baseline_source = next(
                (panel.source for panel in self._panels if panel.source is not None),
                None,
            )
        self._rebuild_table(min(index, len(self._panels) - 1))
        self._schedule_preview()

    def _move_current(self, delta: int) -> None:
        index = self._current_index()
        target = index + delta
        if 0 <= index < len(self._panels) and 0 <= target < len(self._panels):
            self._move_panel(index, target)

    def _move_panel(self, source: int, target: int) -> None:
        if not (0 <= source < len(self._panels) and 0 <= target < len(self._panels)):
            return
        panel = self._panels.pop(source)
        self._panels.insert(target, panel)
        self._rebuild_table(target)
        self._schedule_preview()

    def _force_aspect_changed(self, checked: bool) -> None:
        self.ratio_spin.setEnabled(bool(checked))
        if checked:
            baseline = self._baseline_source
            if baseline is not None and not self.ratio_spin.hasFocus():
                self.ratio_spin.setValue(
                    min(MAX_ASPECT_RATIO, max(MIN_ASPECT_RATIO, baseline.aspect_ratio))
                )
        self._schedule_preview()

    def _layout_from_controls(self) -> CollageLayout:
        return CollageLayout(
            page_width_mm=float(self.page_width_spin.value()),
            width_fraction=float(self.fraction_spin.value()) / 100.0,
            panel_gap_mm=float(self.gap_spin.value()),
            sync_typography=self.sync_typography_cb.isChecked(),
            force_aspect=self.force_aspect_cb.isChecked(),
            aspect_ratio=float(self.ratio_spin.value()) if self.force_aspect_cb.isChecked() else None,
            columns=int(self.columns_spin.value()),
            flow=str(self.flow_combo.currentData() or "row"),
            number_style=str(self.number_style_combo.currentData() or "1"),
            typography_scale=float(self.typography_scale_spin.value()) / 100.0,
        )

    def _apply_layout(self, layout: CollageLayout) -> None:
        """Fill the controls from a saved layout without triggering a preview."""
        widgets = (
            self.page_width_spin,
            self.fraction_spin,
            self.gap_spin,
            self.typography_scale_spin,
            self.columns_spin,
            self.ratio_spin,
            self.sync_typography_cb,
            self.force_aspect_cb,
            self.flow_combo,
            self.number_style_combo,
        )
        for widget in widgets:
            widget.blockSignals(True)
        try:
            self.page_width_spin.setValue(float(layout.page_width_mm))
            self.fraction_spin.setValue(float(layout.width_fraction) * 100.0)
            self.gap_spin.setValue(float(layout.panel_gap_mm))
            self.typography_scale_spin.setValue(float(layout.typography_scale) * 100.0)
            self.columns_spin.setValue(int(layout.columns))
            self.sync_typography_cb.setChecked(bool(layout.sync_typography))
            self.force_aspect_cb.setChecked(bool(layout.force_aspect))
            if layout.aspect_ratio is not None:
                self.ratio_spin.setValue(float(layout.aspect_ratio))
            flow_index = self.flow_combo.findData(layout.flow)
            if flow_index >= 0:
                self.flow_combo.setCurrentIndex(flow_index)
            number_index = self.number_style_combo.findData(layout.number_style)
            if number_index >= 0:
                self.number_style_combo.setCurrentIndex(number_index)
            self.ratio_spin.setEnabled(bool(layout.force_aspect))
        finally:
            for widget in widgets:
                widget.blockSignals(False)

    def _baseline_panel_index(self) -> int | None:
        for index, panel in enumerate(self._panels):
            if panel.source is not None and panel.source is self._baseline_source:
                return index
        return None

    def _export_payload(self) -> dict:
        payload: dict = {}
        dpi = self._export_settings.get("dpi")
        if isinstance(dpi, int) and dpi > 0:
            payload["dpi"] = int(dpi)
        export_format = self._export_settings.get("format")
        if isinstance(export_format, str) and export_format:
            payload["format"] = export_format
        return payload

    def _default_layout_dir(self) -> str:
        for panel in self._panels:
            if panel.source is not None and panel.source.source_path:
                return str(Path(panel.source.source_path).parent)
        return str(Path.home())

    def _layout_file_name(self) -> str:
        stem = ""
        for panel in self._panels:
            if panel.source is not None:
                stem = Path(panel.source.file_name).stem
                break
        return f"{stem or '拼图'}-排版{COLLAGE_LAYOUT_SUFFIX}"

    def _update_layout_label(self) -> None:
        if self._layout_path is None:
            self.layout_label.setText("排版：未保存（仅本次会话）")
            self.layout_label.setToolTip(
                "点击“保存排版”可把当前版面写入 "
                f"{COLLAGE_LAYOUT_SUFFIX} 文件，下次从这里打开时自动恢复。"
            )
            return
        state = " · 已修改" if self._dirty else ""
        self.layout_label.setText(f"排版：{self._layout_path.name}{state}")
        self.layout_label.setToolTip(str(self._layout_path))

    def _mark_dirty(self) -> None:
        if self._dirty:
            return
        self._dirty = True
        self._update_layout_label()

    def save_layout(self, *_args) -> bool:
        """Save to the current layout file, or ask for a path when new."""
        if self._layout_path is None:
            return self.save_layout_as()
        return self._write_layout(self._layout_path)

    def save_layout_as(self, *_args) -> bool:
        start = Path(self._default_layout_dir()) / self._layout_file_name()
        path, _ = QFileDialog.getSaveFileName(
            self, "保存拼图排版", str(start), LAYOUT_FILTER
        )
        if not path:
            return False
        target = Path(path)
        if not target.suffix:
            target = target.with_suffix(COLLAGE_LAYOUT_SUFFIX)
        return self._write_layout(target)

    def _write_layout(self, target: Path) -> bool:
        try:
            written = save_collage_layout(
                target,
                self._layout_from_controls(),
                self._panels,
                baseline_index=self._baseline_panel_index(),
                export=self._export_payload(),
            )
        except Exception as exc:  # noqa: BLE001 - surface any write problem to the user
            QMessageBox.critical(self, "保存排版失败", str(exc))
            self._emit_warnings([f"保存排版失败：{exc}"])
            return False
        self._layout_path = Path(written)
        self._dirty = False
        self._update_layout_label()
        self.layout_saved.emit(str(written))
        self.message.emit(f"排版已保存: {written}")
        self.message_label.setText(f"已保存排版：{written.name}")
        return True

    def _confirm_discard(self) -> bool:
        """True when closing may continue (nothing to save, or saved/discarded)."""
        if not self._dirty or self._layout_path is None:
            return True
        if os.environ.get(SAVE_PROMPT_ENV):
            return True
        answer = QMessageBox.question(
            self,
            "排版尚未保存",
            f"排版「{self._layout_path.name}」有未保存的修改。",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Save:
            return self.save_layout()
        return True

    def _stop_preview_for_close(self) -> bool:
        self._closing_preview = True
        timer = getattr(self, "_preview_timer", None)
        if timer is not None:
            timer.stop()
        worker = self._preview_thread
        if worker is not None and worker.isRunning():
            worker.requestInterruption()
            if not worker.wait(5000):
                self._closing_preview = False
                self.preview_status.setText("等待后台预览结束后再关闭...")
                return False
        self._preview_thread = None
        return True

    def _request_close(self) -> None:
        if not self._confirm_discard():
            return
        if self._stop_preview_for_close():
            self.reject()

    def _schedule_preview(self, *args) -> None:
        self._mark_dirty()
        if hasattr(self, "_preview_timer"):
            self._preview_timer.start()
        else:
            self._refresh_preview()

    def _preview_signature(self, layout: CollageLayout):
        return (
            layout.page_width_mm,
            layout.width_fraction,
            layout.panel_gap_mm,
            layout.sync_typography,
            layout.force_aspect,
            layout.aspect_ratio,
            layout.columns,
            layout.flow,
            layout.number_style,
            layout.typography_scale,
            tuple(
                (
                    id(panel.source),
                    panel.is_blank,
                    panel.missing.text if panel.missing is not None else "",
                    panel.label.visible,
                    panel.label.text,
                    panel.label.anchor,
                    panel.label.dx_pt,
                    panel.label.dy_pt,
                    panel.label.size_pt,
                )
                for panel in self._panels
            ),
        )

    def _force_preview(self) -> None:
        """Rebuild the preview even when the layout signature is unchanged."""
        self._last_preview_signature = None
        self._refresh_preview()

    def _ask_auto_correct(self, conflicts: list["CollageConflict"]) -> bool:
        """Ask once whether conflicts may be repaired automatically."""
        if os.environ.get(AUTO_CORRECT_PROMPT_ENV):
            return True
        details = list(dict.fromkeys(conflict.message for conflict in conflicts))
        shown = details[:8]
        if len(details) > len(shown):
            shown.append(f"……另有 {len(details) - len(shown)} 处")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("拼图设置需要修正")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            "以下面板按原设置绘制时会与图例或编号重叠：\n\n"
            + "\n".join(shown)
            + "\n\n是否自动更正？\n"
            "选择“保持原设置”会强行按原设置绘制，重叠部分会保留。"
        )
        auto_button = box.addButton("自动更正", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("保持原设置", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(auto_button)
        box.exec()
        answer = box.clickedButton() is auto_button
        self.message_label.setText(
            "已启用自动更正：图例/编号会避让重叠位置。"
            if answer
            else "已保持原设置：重叠处按原样绘制。"
        )
        return answer

    def _refresh_preview(self) -> None:
        if self._closing_preview:
            return
        layout = self._layout_from_controls()
        signature = self._preview_signature(layout)
        if signature == self._last_preview_signature and self._result is not None:
            return
        if self._preview_thread is not None and self._preview_thread.isRunning():
            if signature != self._last_preview_signature:
                self._preview_pending = True
            return
        self._last_preview_signature = signature
        panels = [panel.copy() for panel in self._panels]
        baseline = self._baseline_source
        self._preview_generation += 1
        generation = self._preview_generation
        self._preview_pending = False
        self.preview_status.setText("正在后台生成预览...")
        worker = TaskThread(
            lambda: build_collage_figure(
                panels,
                layout,
                dpi=100,
                baseline_source=baseline,
                auto_correct=bool(self._auto_correct),
            ),
            self,
        )
        self._preview_thread = worker
        worker.completed.connect(
            lambda result, gen=generation, lay=layout, snap=panels: self._on_preview_ready(
                result, gen, lay, snap
            )
        )
        worker.failed.connect(
            lambda message, gen=generation: self._on_preview_failed(message, gen)
        )
        worker.finished.connect(lambda: self._on_preview_finished(worker))
        worker.start()

    def _on_preview_ready(
        self,
        result: CollageRenderResult,
        generation: int,
        layout: CollageLayout,
        panels: list[CollagePanel],
    ) -> None:
        if self._closing_preview or generation != self._preview_generation:
            return
        if self._preview_pending:
            return
        self._result = result
        self._install_canvas(result.figure)
        width_mm, height_mm = (value * 25.4 for value in result.figure.get_size_inches())
        rows = max(1, math.ceil(len(panels) / max(1, layout.columns)))
        self.baseline_label.setText(
            f"基准：{self._baseline_source.display_name}（坐标区宽高比 {self._baseline_source.aspect_ratio:.4f}）"
            if self._baseline_source is not None
            else "基准：—"
        )
        sizes = self._preview_font_sizes(result)
        size_text = (
            f"；字号：刻度 {sizes[0]:.1f} pt / 轴标签 {sizes[1]:.1f} pt"
            if sizes is not None
            else ""
        )
        self.info_label.setText(
            f"导出画布：{width_mm:.1f} × {height_mm:.1f} mm；"
            f"{rows} 行 × {int(layout.columns)} 列；字体/线宽同步："
            f"{'开启' if layout.sync_typography else '关闭'}"
            f"（缩放 {layout.typography_scale:.0%}）{size_text}"
        )
        self.preview_status.setText(
            f"预览已更新（{len(panels)} 个面板"
            + (
                f"，其中 {sum(1 for panel in panels if panel.is_placeholder)} 个缺失占位"
                if any(panel.is_placeholder for panel in panels)
                else ""
            )
            + "）"
            + (f"；{len(result.warnings)} 条警告" if result.warnings else "")
        )
        if self._auto_correct is None:
            # First finished preview: does the imported layout still work?
            if result.conflicts:
                self._auto_correct = self._ask_auto_correct(result.conflicts)
                self._force_preview()
                return
            self._auto_correct = True
        all_warnings = list(result.warnings)
        if result.conflicts and (self._auto_correct is False or not result.auto_corrected):
            all_warnings.extend(conflict.message for conflict in result.conflicts)
        if self._initial_warnings:
            all_warnings = [*self._initial_warnings, *all_warnings]
            self._initial_warnings = []
        if not layout.force_aspect:
            all_warnings.extend(
                aspect_ratio_warnings(panels, baseline_source=self._baseline_source)
            )
        all_warnings.extend(right_axis_placement_warnings(panels, layout))
        if all_warnings:
            self.diagnostic_label.setText("\n".join(dict.fromkeys(all_warnings[:5])))
            self.diagnostic_label.setVisible(True)
        else:
            self.diagnostic_label.setVisible(False)
        self._emit_warnings(all_warnings)

    def _on_preview_failed(self, message: str, generation: int) -> None:
        if self._closing_preview or generation != self._preview_generation:
            return
        if self._preview_pending:
            return
        self._clear_preview()
        self._result = None
        self.preview_status.setText(f"预览失败：{message}")
        self.diagnostic_label.setText(f"预览失败：{message}")
        self.diagnostic_label.setVisible(True)
        self.message_label.setText(message)
        self._emit_warnings([f"预览失败：{message}"])

    def _on_preview_finished(self, worker: TaskThread) -> None:
        if self._preview_thread is worker:
            self._preview_thread = None
        worker.deleteLater()
        if self._preview_pending and not self._closing_preview:
            self._preview_pending = False
            QTimer.singleShot(0, self._refresh_preview)

    @staticmethod
    def _preview_font_sizes(result: CollageRenderResult) -> tuple[float, float] | None:
        """Effective tick and axis-label point sizes of the first drawn panel."""
        for subfig in getattr(result.figure, "subfigs", ()):
            for ax in getattr(subfig, "axes", ()):
                try:
                    ticks = [label for label in ax.get_xticklabels() if label.get_text()]
                    tick = float(ticks[0].get_fontsize()) if ticks else 0.0
                    label_size = float(ax.xaxis.label.get_fontsize())
                except Exception:
                    continue
                if tick > 0 and label_size > 0:
                    return tick, label_size
        return None

    def _emit_warnings(self, warnings: list[str]) -> None:
        unique = list(dict.fromkeys(str(message) for message in warnings if str(message).strip()))
        if not unique:
            return
        new = [message for message in unique if message not in self._reported_warnings]
        if not new:
            return
        self._reported_warnings.update(new)
        self.warning_reported.emit(new)

    def _clear_preview(self) -> None:
        if self._preview_host is not None:
            self._preview_host.deleteLater()
            self._preview_host = None
        if self._canvas is not None:
            self._canvas = None
        while self.preview_layout.count():
            item = self.preview_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _install_canvas(self, figure) -> None:
        canvas = AutoResizeCanvas(figure)
        canvas.mpl_connect("button_press_event", self._on_preview_click)
        host = CollagePreviewHost(canvas, figure.get_size_inches())
        old_host = self._preview_host
        self._canvas = canvas
        self._preview_host = host
        if old_host is None:
            self.preview_layout.addWidget(host, 1)
        else:
            self.preview_layout.replaceWidget(old_host, host)
            old_host.deleteLater()
        canvas.draw_idle()

    def _on_preview_click(self, event) -> None:
        if event.button != 1 or self._result is None:
            return
        try:
            x, y = self._result.figure.transFigure.inverted().transform((event.x, event.y))
        except Exception:
            return
        for index, box in self._result.cell_rects.items():
            if box.contains(x, y):
                if 0 <= index < self.table.rowCount():
                    self.table.selectRow(index)
                return

    def export_collage(self) -> None:
        worker = self._preview_thread
        if worker is not None and worker.isRunning():
            QMessageBox.information(self, "预览生成中", "请等待当前预览生成结束再导出。")
            return
        layout = self._layout_from_controls()
        validation = layout.validate()
        if validation:
            QMessageBox.warning(self, "拼图设置", "\n".join(validation))
            return
        baseline = self._baseline_source or next(
            (panel.source for panel in self._panels if panel.source is not None), None
        )
        default_name = "拼图.png"
        path, selected_filter = QFileDialog.getSaveFileName(
            self,
            "导出拼图",
            default_name,
            "PNG (*.png);;PDF (*.pdf);;SVG (*.svg);;TIFF (*.tif *.tiff)",
        )
        if not path:
            return
        output = Path(path)
        if not output.suffix:
            suffix = ".png"
            if "PDF" in selected_filter:
                suffix = ".pdf"
            elif "SVG" in selected_filter:
                suffix = ".svg"
            elif "TIFF" in selected_filter:
                suffix = ".tif"
            output = output.with_suffix(suffix)
        base_style = baseline.style if baseline is not None else PlotStyle()
        style = base_style.with_overrides({"save_bbox_inches": False})
        if output.suffix.lower() in {".png", ".tif", ".tiff"}:
            remembered_dpi = self._export_settings.get("dpi")
            default_dpi = (
                int(remembered_dpi)
                if isinstance(remembered_dpi, int) and remembered_dpi > 0
                else int(style.save_dpi)
            )
            dpi, accepted = QInputDialog.getInt(
                self,
                "拼图导出分辨率",
                "导出 DPI（只增加像素，不改变画布尺寸）:",
                default_dpi,
                72,
                1200,
                50,
            )
            if not accepted:
                return
            style = style.with_overrides({"save_dpi": dpi})
            self._export_settings["dpi"] = int(dpi)
        self._export_settings["format"] = output.suffix.lstrip(".").lower()
        try:
            result = build_collage_figure(
                self._panels,
                layout,
                dpi=style.save_dpi,
                baseline_source=self._baseline_source,
                auto_correct=bool(self._auto_correct),
            )
            if result.conflicts and not result.auto_corrected:
                self._emit_warnings([conflict.message for conflict in result.conflicts])
            self._emit_warnings(result.warnings)
            export_figure(result.figure, output, style, full_canvas=True)
            self.message.emit(f"拼图已导出: {output}")
            self.message_label.setText(f"已导出：{output}")
        except Exception as exc:  # noqa: BLE001
            self.warning_reported.emit([f"导出拼图失败：{exc}"])
            QMessageBox.critical(self, "导出拼图失败", str(exc))

    def closeEvent(self, event) -> None:
        if not self._confirm_discard():
            event.ignore()
            return
        if not self._stop_preview_for_close():
            event.ignore()
            return
        super().closeEvent(event)


__all__ = ["CollageEditorDialog"]
