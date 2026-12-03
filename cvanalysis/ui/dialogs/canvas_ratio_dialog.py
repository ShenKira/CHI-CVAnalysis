# -*- coding: utf-8 -*-
"""Custom canvas aspect-ratio dialog for a plot tab."""

from __future__ import annotations

import math

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QVBoxLayout,
)

from cvanalysis.plotting.style import CANVAS_HEIGHT_IN
from cvanalysis.ui.layout import fit_dialog
from cvanalysis.ui.theme import apply_button_role, apply_theme_role


MIN_CANVAS_RATIO = 0.1
MAX_CANVAS_RATIO = 10.0
DEFAULT_CANVAS_RATIO = 4.0 / 3.0


class CanvasRatioDialog(QDialog):
    """Ask for a custom image width/height ratio, stored as a decimal."""

    def __init__(self, ratio: float, parent=None):
        super().__init__(parent)
        self.setWindowTitle("自定义图片比例")
        self._build_ui(ratio)
        fit_dialog(self, 400, 240, min_width=360, min_height=220)

    def _build_ui(self, ratio: float) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        hint = QLabel(
            "输入宽 ÷ 高的比值，支持小数，例如 3:2 填 1.5、16:9 填 1.7778。"
            f"画布高度统一为 {CANVAS_HEIGHT_IN:g} in，宽度按比例计算。"
        )
        hint.setWordWrap(True)
        apply_theme_role(hint, "hint")
        layout.addWidget(hint)

        form = QFormLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
        self.ratio_spin = QDoubleSpinBox()
        self.ratio_spin.setRange(MIN_CANVAS_RATIO, MAX_CANVAS_RATIO)
        self.ratio_spin.setDecimals(4)
        self.ratio_spin.setSingleStep(0.001)
        self.ratio_spin.setToolTip("支持 4 位小数；方向键或上下按钮每次调整 0.001")
        self.ratio_spin.setValue(self._safe_ratio(ratio))
        form.addRow("宽高比（宽 ÷ 高）:", self.ratio_spin)
        layout.addLayout(form)

        self.preview = QLabel()
        self.preview.setWordWrap(True)
        apply_theme_role(self.preview, "hint")
        layout.addWidget(self.preview)
        layout.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self._ok_button = buttons.button(QDialogButtonBox.Ok)
        cancel_button = buttons.button(QDialogButtonBox.Cancel)
        self._ok_button.setText("确定")
        cancel_button.setText("取消")
        apply_button_role(self._ok_button, "primary", pill=True)
        apply_button_role(cancel_button, "secondary")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.ratio_spin.valueChanged.connect(self._update_preview)
        self._update_preview()

    @staticmethod
    def _safe_ratio(ratio: float) -> float:
        try:
            value = float(ratio)
        except (TypeError, ValueError):
            return DEFAULT_CANVAS_RATIO
        if not math.isfinite(value) or value <= 0:
            return DEFAULT_CANVAS_RATIO
        return min(max(value, MIN_CANVAS_RATIO), MAX_CANVAS_RATIO)

    def ratio(self) -> float:
        return self.ratio_spin.value()

    def is_valid(self) -> bool:
        ratio = self.ratio()
        return math.isfinite(ratio) and MIN_CANVAS_RATIO <= ratio <= MAX_CANVAS_RATIO

    def _update_preview(self, *args) -> None:
        ratio = self.ratio()
        width_in = CANVAS_HEIGHT_IN * ratio
        self.preview.setText(
            f"当前比例：{ratio:.4f} : 1；画布约 {width_in:.3f} × {CANVAS_HEIGHT_IN:g} in"
        )
