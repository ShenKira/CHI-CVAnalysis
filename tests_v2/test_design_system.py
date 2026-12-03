# -*- coding: utf-8 -*-
"""Shared GUI design tokens and QSS contract."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QDoubleSpinBox, QPushButton, QSpinBox, QStyle, QStyleOptionSpinBox,
)

from cvanalysis.ui.theme import (
    application_stylesheet,
    apply_button_role,
)
from cvanalysis.ui.tokens import UiTokens
from cvanalysis.ui.widgets.analysis_panel import AnalysisPanel


def test_ui_tokens_clamp_font_and_keep_shape_scale():
    base = UiTokens.from_scale(1.0)
    small = UiTokens.from_scale(0.8)
    large = UiTokens.from_scale(1.6)

    assert base.font_size_pt == 11.0
    assert small.font_size_pt == 9.0
    assert large.font_size_pt == 14.0
    assert base.radius_sm == 4
    assert base.radius_md == 6
    assert base.radius_lg == 8
    assert small.control_height >= 22
    assert large.control_height <= 40


@pytest.mark.parametrize(("widget_type", "scale", "theme"), [
    (QSpinBox, 0.8, "default"),
    (QDoubleSpinBox, 1.6, "kon"),
])
def test_spinbox_stepper_preserves_native_editing(test_application, widget_type, scale, theme):
    spin = widget_type()
    spin.setStyleSheet(application_stylesheet(scale, theme))
    spin.setRange(0, 10)
    spin.setSingleStep(2)
    spin.setSuffix(" V/s")
    spin.setValue(8)
    spin.resize(175, spin.sizeHint().height())
    spin.show()
    spin.setFocus()
    test_application.processEvents()

    def rect(control):
        option = QStyleOptionSpinBox()
        spin.initStyleOption(option)
        return spin.style().subControlRect(QStyle.CC_SpinBox, option, control, spin)

    upper = rect(QStyle.SC_SpinBoxUp)
    lower = rect(QStyle.SC_SpinBoxDown)
    editor = rect(QStyle.SC_SpinBoxEditField)
    assert upper.width() >= 24 and upper.height() >= 16
    assert spin.rect().contains(upper) and spin.rect().contains(lower)
    # Qt splits the padding box into two integer halves, leaving one pixel on odd heights.
    assert 0 <= lower.top() - upper.bottom() - 1 <= 1
    assert upper.left() == lower.left() and editor.right() < upper.left()

    QTest.mouseClick(spin, Qt.LeftButton, pos=upper.center())
    assert spin.value() == 10
    QTest.mouseClick(spin, Qt.LeftButton, pos=upper.center())
    assert spin.value() == 10
    QTest.mouseClick(spin, Qt.LeftButton, pos=lower.center())
    assert spin.value() == 8
    QTest.keyClick(spin, Qt.Key_Down)
    assert spin.value() == 6 and spin.text().endswith(" V/s")
    spin.setReadOnly(True)
    QTest.mouseClick(spin, Qt.LeftButton, pos=lower.center())
    QTest.keyClick(spin, Qt.Key_Down)
    assert spin.value() == 6


def test_narrow_cv_panel_leaves_space_for_number_unit_and_steps(test_application):
    panel = AnalysisPanel()
    panel.set_ui_scale(1.6)
    panel.setStyleSheet(application_stylesheet(1.6))
    panel.resize(280, 600)
    panel.show()
    spin = panel.scan_rate_spin
    spin.setValue(0.05)
    test_application.processEvents()

    scroll = panel.analysis_tabs.currentWidget()
    viewport = scroll.viewport()
    assert not scroll.horizontalScrollBar().isVisible()
    assert viewport.rect().contains(spin.mapTo(viewport, spin.rect().bottomRight()))
    assert viewport.rect().contains(spin.mapTo(viewport, QPoint(0, 0)))
    option = QStyleOptionSpinBox()
    spin.initStyleOption(option)
    edit = spin.style().subControlRect(QStyle.CC_SpinBox, option, QStyle.SC_SpinBoxEditField, spin)
    # The desktop font is not necessarily available to Qt's offscreen plugin.
    # Require a usable editor width, with text fit checked on the Windows capture.
    assert edit.width() >= 120


def test_stylesheet_contains_semantic_tokens_and_no_placeholders():
    qss = application_stylesheet(1.0, "default")
    assert "__" not in qss
    assert "#5b7080" in qss  # text_tertiary / muted
    assert "#7a8794" in qss  # border_control
    assert "#8a5a00" in qss  # warning distinct from error
    assert "#a33a3a" in qss  # error
    assert "QPushButton[primary=\"true\"]" in qss
    assert "QPushButton[pill=\"true\"]" in qss
    assert "border-radius: 8px" in qss
    assert "QScrollBar::handle:vertical" in qss
    assert "QDoubleSpinBox:disabled" in qss


def test_button_roles_are_explicit_and_repolishable():
    app = QApplication.instance() or QApplication([])
    button = QPushButton("应用")
    apply_button_role(button, "primary", pill=True)
    assert button.property("primary") is True
    assert button.property("pill") is True
    assert button.property("danger") is False

    apply_button_role(button, "danger")
    assert button.property("primary") is False
    assert button.property("danger") is True
    assert button.property("pill") is False
    button.deleteLater()
    app.processEvents()
