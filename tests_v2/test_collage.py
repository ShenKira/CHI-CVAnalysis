# -*- coding: utf-8 -*-
"""Collage rendering, loading, selection and editor coverage."""

from __future__ import annotations

import time
from pathlib import Path

import matplotlib
import numpy as np
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

matplotlib.use("Agg")

from matplotlib.backends.backend_agg import FigureCanvasAgg

from cvanalysis.domain.models import Dataset, SweepMetadata, SweepRun
from cvanalysis.plotting.collage import (
    CollageLayout,
    CollagePanel,
    LABEL_CANVAS_EDGE_PAD_IN,
    PanelLabel,
    PanelSource,
    aspect_ratio_warnings,
    baseline_aspect_ratio,
    build_collage_figure,
)
from cvanalysis.plotting.export import render_to_new_figure
from cvanalysis.plotting.paper import (
    PANEL_LEGEND_GEOMETRY,
    PAPER_AXIS_LABEL_PAD_PT,
    paper_insertion_scale,
)
from cvanalysis.plotting.presets import BUILTIN_PRESETS
from cvanalysis.plotting.spec import PlotSpec
from cvanalysis.services.collage_service import (
    CollageProject,
    duplicate_basenames,
    load_collage_projects,
    panel_source_from_plot,
)
from cvanalysis.services.project_service import ProjectState, save_project
from cvanalysis.ui.main_window import MainWindow
from cvanalysis.ui.dialogs.collage_selection_dialog import CollageSelectionDialog
from cvanalysis.ui.dialogs.collage_editor_dialog import CollageEditorDialog


def _wait_for_preview(editor, app) -> None:
    for _ in range(300):
        app.processEvents()
        time.sleep(0.01)
        if editor._preview_thread is None and not editor._preview_pending:
            if editor._result is not None:
                break
    app.processEvents()


def _source(dataset, run, kind="cv_overlay", tab="A", style=None):
    return PanelSource(
        "a.cvproj",
        tab,
        dataset,
        PlotSpec(kind, [run.run_id]),
        style or BUILTIN_PRESETS["daily"],
    )


def _panel_text_sizes(result, index=0) -> dict[str, float]:
    """Drawn point sizes per text class plus the number-label offset."""
    subfigure = result.figure.subfigs[index]
    axis = subfigure.axes[0]
    tick_labels = [label for label in axis.get_xticklabels() if label.get_text()]
    annotations = [text for text in axis.texts if text.get_text()]
    legend = axis.get_legend()
    label = result.figure.texts[index]
    figure_width = result.figure.get_size_inches()[0]
    frame = result.axes_rects[index]
    return {
        "xlabel": axis.xaxis.label.get_fontsize(),
        "tick": tick_labels[0].get_fontsize() if tick_labels else 0.0,
        "annotation": annotations[0].get_fontsize() if annotations else 0.0,
        "legend": (
            legend.get_texts()[0].get_fontsize()
            if legend is not None and legend.get_texts()
            else 0.0
        ),
        # Number label offset, converted back to points at the panel design scale.
        "label_offset": (
            label.get_position()[0] * figure_width - frame.x0 * figure_width
        )
        * 72.0,
    }


def test_collage_applies_panel_style_and_facecolors(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    style = BUILTIN_PRESETS["daily"].with_overrides(
        {
            "spines_top": False,
            "spines_right": False,
            "ticks_top": False,
            "ticks_right": False,
            "grid": False,
            "line_width": 3.2,
            "axes_linewidth": 2.0,
            "tick_width": 1.8,
            "figure_facecolor": "#f0f0f0",
            "axes_facecolor": "#fafafa",
            "legend": False,
            "show_title": True,
            "title_size": 17.0,
        }
    )
    spec = PlotSpec("cv_overlay", [runs[0].run_id])
    spec.show_legend = False
    spec.title = "Styled"
    source = PanelSource("a.cvproj", "A", dataset, spec, style)
    result = build_collage_figure(
        [CollagePanel(source)],
        CollageLayout(columns=1),
        dpi=100,
    )
    subfigure = result.figure.subfigs[0]
    axis = subfigure.axes[0]
    # No paper layout: the printed point sizes are the project's own sizes.
    assert not axis.spines["top"].get_visible()
    assert not axis.spines["right"].get_visible()
    assert not any(line.get_visible() for line in axis.get_xgridlines())
    assert axis.lines[0].get_linewidth() == pytest.approx(3.2)
    assert subfigure.get_facecolor() == pytest.approx((0.9411764705882353, 0.9411764705882353, 0.9411764705882353, 1.0))
    assert axis.get_facecolor() == pytest.approx((0.9803921568627451, 0.9803921568627451, 0.9803921568627451, 1.0))
    assert axis.get_title() == "Styled"
    assert axis.get_legend() is None


PAPER = {"enabled": True, "text_width_mm": 160.0, "fraction": 0.5, "body_pt": 10.0}


def _typography_source(dataset, runs, *, style=None, paper=None):
    """A multi-run CV fit panel: draws axis labels, ticks, legend and annotation."""
    spec = PlotSpec("cv_cap_scan", [run.run_id for run in runs])
    if paper:
        spec.paper_layout = dict(paper)
    return PanelSource("a.cvproj", "A", dataset, spec, style or BUILTIN_PRESETS["daily"])


def _typography_collage(
    dataset, runs, *, width_mm, columns=2, style=None, paper=None,
    fraction=1.0, scale=1.0,
):
    panel = _typography_source(dataset, runs, style=style, paper=paper)
    layout = CollageLayout(
        page_width_mm=width_mm,
        width_fraction=fraction,
        columns=columns,
        force_aspect=True,
        aspect_ratio=4.0 / 3.0,
        typography_scale=scale,
    )
    return build_collage_figure([CollagePanel(panel)], layout, dpi=100)


def _frame_in(result, index=0):
    width_in, height_in = result.figure.get_size_inches()
    box = result.axes_rects[index]
    return box.width * width_in, box.height * height_in


def test_collage_typography_is_print_absolute(synthetic_cv_runs):
    """Text keeps its printed size; a narrower figure only makes it relatively larger."""
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    narrow = _typography_collage(dataset, runs, width_mm=80.0, paper=PAPER)
    wide = _typography_collage(dataset, runs, width_mm=240.0, paper=PAPER)
    narrow_sizes = _panel_text_sizes(narrow)
    wide_sizes = _panel_text_sizes(wide)

    # body 10 pt → tick 8, label 9, annotation 7.5, legend 8, independent of width
    assert wide_sizes["tick"] == pytest.approx(8.0, rel=1e-6)
    assert wide_sizes["xlabel"] == pytest.approx(9.0, rel=1e-6)
    assert wide_sizes["annotation"] == pytest.approx(7.5, rel=1e-6)
    for kind, value in narrow_sizes.items():
        assert value == pytest.approx(wide_sizes[kind], rel=1e-9), kind

    # The canvas shrinks, so the same text occupies a larger share of it.  The
    # canvas width scales exactly with the page width (fixed gaps/border do not
    # enter the canvas), so the relative text size grows by the same ratio.
    narrow_canvas = narrow.figure.get_size_inches()[0]
    wide_canvas = wide.figure.get_size_inches()[0]
    narrow_ratio = narrow_sizes["xlabel"] / narrow_canvas
    wide_ratio = wide_sizes["xlabel"] / wide_canvas
    assert narrow_ratio == pytest.approx(wide_ratio * 3.0, rel=1e-6)


def test_collage_total_width_no_longer_shrinks_the_text(synthetic_cv_runs):
    """Reducing 总宽占页面 keeps point sizes and recalculates the frames."""
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    full = _typography_collage(dataset, runs, width_mm=160.0, paper=PAPER, fraction=1.0)
    half = _typography_collage(dataset, runs, width_mm=160.0, paper=PAPER, fraction=0.5)
    full_sizes = _panel_text_sizes(full)
    half_sizes = _panel_text_sizes(half)
    for kind in ("xlabel", "tick", "annotation", "legend"):
        assert half_sizes[kind] == pytest.approx(full_sizes[kind], rel=1e-9), kind
    # The canvas and frames shrink (fixed point margins take a larger share).
    assert half.figure.get_size_inches()[0] == pytest.approx(
        full.figure.get_size_inches()[0] / 2.0, rel=1e-9
    )
    assert _frame_in(half)[0] < _frame_in(full)[0] * 0.6


def test_collage_column_count_does_not_change_printed_type(synthetic_cv_runs):
    """One column gives wider panels with the same printed text size."""
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    single = _typography_collage(dataset, runs, width_mm=160.0, columns=1, paper=PAPER)
    double = _typography_collage(dataset, runs, width_mm=160.0, columns=2, paper=PAPER)
    single_sizes = _panel_text_sizes(single)
    double_sizes = _panel_text_sizes(double)
    for kind in ("xlabel", "tick", "annotation", "legend"):
        assert single_sizes[kind] == pytest.approx(double_sizes[kind], rel=1e-9), kind
    assert _frame_in(single)[0] == pytest.approx(_frame_in(double)[0] * 2.0, rel=0.05)


def test_collage_typography_scale_multiplies_target_sizes(synthetic_cv_runs):
    """The explicit scale knob enlarges text and strokes together."""
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    base = _typography_collage(dataset, runs, width_mm=160.0, paper=PAPER)
    scaled = _typography_collage(dataset, runs, width_mm=160.0, paper=PAPER, scale=1.25)
    base_sizes = _panel_text_sizes(base)
    scaled_sizes = _panel_text_sizes(scaled)
    for kind in ("xlabel", "tick", "annotation", "legend"):
        assert scaled_sizes[kind] == pytest.approx(base_sizes[kind] * 1.25, rel=1e-9), kind
    base_line = base.figure.subfigs[0].axes[0].lines[0].get_linewidth()
    scaled_line = scaled.figure.subfigs[0].axes[0].lines[0].get_linewidth()
    assert scaled_line == pytest.approx(base_line * 1.25, rel=1e-6)


def test_collage_sync_typography_uses_one_paper_ladder(synthetic_cv_runs):
    """Synchronized panels share the baseline paper body ladder for every text."""
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    paper = {"enabled": True, "text_width_mm": 160.0, "fraction": 0.5, "body_pt": 10.0}
    base_source = _typography_source(dataset, runs, paper=paper)
    other_style = BUILTIN_PRESETS["daily"].with_overrides(
        {"annotation_size": 30.0, "tick_size": 30.0, "label_size": 30.0}
    )
    other_source = _typography_source(dataset, runs, style=other_style, paper=paper)

    layout = CollageLayout(
        page_width_mm=160.0, columns=2, force_aspect=True, aspect_ratio=4.0 / 3.0
    )
    result = build_collage_figure(
        [CollagePanel(base_source), CollagePanel(other_source)], layout, dpi=100
    )
    base = _panel_text_sizes(result, 0)
    other = _panel_text_sizes(result, 1)
    for kind in ("xlabel", "tick", "annotation", "legend"):
        assert other[kind] == pytest.approx(base[kind], rel=1e-9), kind
    # 绝对印刷字号来自 body_pt 阶梯：轴标签 9、刻度/图例 8、图内文字 7.5
    assert base["xlabel"] == pytest.approx(9.0, rel=1e-6)
    assert base["tick"] == pytest.approx(8.0, rel=1e-6)
    assert base["legend"] == pytest.approx(8.0, rel=1e-6)
    assert base["annotation"] == pytest.approx(7.5, rel=1e-6)


def _sweep_panel(*, legend_frame: bool, legend_shadow: bool, paper=PAPER):
    """An I-T panel: its renderer creates the legend without style kwargs."""
    run = SweepRun(
        "it_legend",
        "sample",
        "it",
        np.array([0.0, 1.0, 2.0]),
        np.array([1e-6, 2e-6, 4e-6]),
        SweepMetadata("test", {}),
    )
    dataset = Dataset(it_runs=[run])
    spec = PlotSpec("it_curve", [run.run_id])
    if paper:
        spec.paper_layout = dict(paper)
    style = BUILTIN_PRESETS["daily"].with_overrides(
        {
            "legend": True,
            "legend_frame": legend_frame,
            "legend_shadow": legend_shadow,
            "legend_size": 10.0,
        }
    )
    return PanelSource("i-t.cvproj", "I-T", dataset, spec, style)


def test_collage_legend_style_follows_the_project(synthetic_cv_runs):
    """A renderer that forgets legend kwargs must still get the project style."""
    panel = _sweep_panel(legend_frame=False, legend_shadow=False)
    result = build_collage_figure(
        [CollagePanel(panel)],
        CollageLayout(page_width_mm=160.0, columns=1, force_aspect=True, aspect_ratio=4.0 / 3.0),
        dpi=100,
    )
    legend = result.figure.subfigs[0].axes[0].get_legend()
    assert legend is not None
    assert legend.get_frame_on() is False
    assert legend.shadow is False
    assert legend.get_texts()[0].get_fontsize() == pytest.approx(8.0, rel=1e-6)

    framed = _sweep_panel(legend_frame=True, legend_shadow=True)
    framed_result = build_collage_figure(
        [CollagePanel(framed)],
        CollageLayout(page_width_mm=160.0, columns=1, force_aspect=True, aspect_ratio=4.0 / 3.0),
        dpi=100,
    )
    framed_legend = framed_result.figure.subfigs[0].axes[0].get_legend()
    assert framed_legend.get_frame_on() is True
    assert framed_legend.shadow is True


def test_collage_legend_columns_follow_the_paper_layout(synthetic_cv_runs):
    """A wide top legend must stay wide, not collapse into a narrow stack."""
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    style = BUILTIN_PRESETS["daily"].with_overrides(
        {"legend": True, "legend_columns": 1, "legend_location": "upper center"}
    )
    spec = PlotSpec("cv_contribution_vs_rate", [run.run_id for run in runs])
    spec.paper_layout = {**PAPER, "legend_columns": 2}
    source = PanelSource("d.cvproj", "D", dataset, spec, style)
    layout = CollageLayout(
        page_width_mm=160.0, columns=1, force_aspect=True, aspect_ratio=4.0 / 3.0
    )
    result = build_collage_figure([CollagePanel(source)], layout, dpi=100)
    legend = result.figure.subfigs[0].axes[0].get_legend()
    assert legend is not None and len(legend.get_texts()) == 2
    paper_box = legend.get_window_extent(result.figure.canvas.get_renderer())

    # Without a paper layout the project style's own column count wins.
    plain_spec = PlotSpec("cv_contribution_vs_rate", [run.run_id for run in runs])
    plain = PanelSource("d.cvproj", "D", dataset, plain_spec, style)
    plain_result = build_collage_figure([CollagePanel(plain)], layout, dpi=100)
    plain_legend = plain_result.figure.subfigs[0].axes[0].get_legend()
    plain_box = plain_legend.get_window_extent(plain_result.figure.canvas.get_renderer())

    # Two columns = one wide, flat row; the style's single column stacks the
    # entries.  Both boxes contain the same two labels.
    assert paper_box.width > plain_box.width
    assert paper_box.height < plain_box.height


def test_collage_number_label_size_is_explicit(synthetic_cv_runs):
    """A number may set its own printed size; otherwise it follows the style."""
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    panel = _typography_source(dataset, runs, paper=PAPER)
    layout = CollageLayout(page_width_mm=160.0, columns=1)
    default_result = build_collage_figure([CollagePanel(panel)], layout, dpi=100)
    default_size = default_result.figure.texts[0].get_fontsize()
    assert default_size == pytest.approx(7.5, rel=1e-6)  # annotation ladder

    custom = CollagePanel(panel, PanelLabel(size_pt=14.0))
    custom_result = build_collage_figure([custom], layout, dpi=100)
    assert custom_result.figure.texts[0].get_fontsize() == pytest.approx(14.0)

    scaled = CollageLayout(page_width_mm=160.0, columns=1, typography_scale=1.5)
    scaled_result = build_collage_figure([CollagePanel(panel)], scaled, dpi=100)
    assert scaled_result.figure.texts[0].get_fontsize() == pytest.approx(7.5 * 1.5, rel=1e-6)


def test_duplicate_basenames_are_case_insensitive(tmp_path):
    first = tmp_path / "one" / "Project.CVPROJ"
    second = tmp_path / "two" / "project.cvproj"
    assert duplicate_basenames([first, second]) == ["Project.CVPROJ"]
    assert duplicate_basenames([first, tmp_path / "other.cvproj"]) == []


def test_load_collage_projects_keeps_valid_files_when_one_fails(tmp_path, synthetic_cv_runs):
    dataset = Dataset(cv_runs=list(synthetic_cv_runs))
    spec = PlotSpec("cv_overlay", [run.run_id for run in synthetic_cv_runs])
    valid = tmp_path / "valid.cvproj"
    save_project(valid, dataset, plots=[spec], name="valid")
    broken = tmp_path / "broken.cvproj"
    broken.write_text("{broken", encoding="utf-8")

    projects = load_collage_projects([valid, broken], fallback_settings=None)

    assert projects[0].available
    assert projects[0].state is not None
    assert projects[0].previews
    assert projects[0].axes_ratios
    assert projects[1].error
    assert not projects[1].available

    app = QApplication.instance() or QApplication([])
    dialog = CollageSelectionDialog(projects[:1])
    dialog.show()
    child = dialog.tree.topLevelItem(0).child(0)
    child.setCheckState(0, Qt.CheckState.Checked)
    dialog.tree.setCurrentItem(child)
    app.processEvents()
    assert dialog.preview_label.pixmap() is not None
    assert not dialog.preview_label.pixmap().isNull()
    dialog.close()
    app.processEvents()


def test_collage_force_ratio_applies_to_axes_frame(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    panels = [
        CollagePanel(_source(dataset, runs[0], kind="cv_overlay")),
        CollagePanel(_source(dataset, runs[1], kind="cv_cap_scan")),
    ]
    result = build_collage_figure(
        panels,
        CollageLayout(columns=2, force_aspect=True, aspect_ratio=1.5),
        dpi=100,
    )
    width_in, height_in = result.figure.get_size_inches()
    frames = [
        (box.width * width_in, box.height * height_in)
        for box in result.axes_rects.values()
    ]
    assert len(frames) == 2
    assert frames[0] == pytest.approx(frames[1], rel=1e-6, abs=1e-6)
    assert frames[0][0] / frames[0][1] == pytest.approx(1.5, rel=2e-3)


def test_right_axis_panel_is_advised_to_rightmost_column(synthetic_cv_runs):
    from cvanalysis.plotting.collage import right_axis_placement_warnings

    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    right = _source(dataset, runs[0])
    right.has_right_axis = True
    panels = [CollagePanel(right), CollagePanel(_source(dataset, runs[1]))]
    warnings = right_axis_placement_warnings(panels, CollageLayout(columns=2))
    assert warnings and "最右列" in warnings[0]
    assert right_axis_placement_warnings(panels[::-1], CollageLayout(columns=2)) == []


def test_collage_has_equal_axes_boxes_and_vector_svg(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    source_a = _source(dataset, runs[0], kind="cv_overlay", tab="叠加")
    source_b = _source(dataset, runs[1], kind="cv_cap_scan", tab="扫速")
    panels = [
        CollagePanel(source_a, PanelLabel(text="a")),
        CollagePanel(source_b, PanelLabel(text="b")),
        CollagePanel(),
    ]
    layout = CollageLayout(page_width_mm=160.0, width_fraction=0.8, columns=2)
    result = build_collage_figure(panels, layout, dpi=100)

    width_in, height_in = result.figure.get_size_inches()
    assert width_in == pytest.approx(160.0 * 0.8 / 25.4)
    boxes = list(result.axes_rects.values())
    assert len(boxes) == 2
    physical_sizes = [(box.width * width_in, box.height * height_in) for box in boxes]
    assert physical_sizes[0] == pytest.approx(physical_sizes[1], rel=1e-6, abs=1e-6)
    assert [text.get_text() for text in result.figure.texts] == ["a", "b"]
    assert all(text.get_in_layout() is False for text in result.figure.texts)

    from io import BytesIO

    buffer = BytesIO()
    result.figure.savefig(buffer, format="svg")
    svg = buffer.getvalue()
    assert b"<svg" in svg
    assert b"<image" not in svg


def test_collage_single_column_multiple_rows(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    panels = [
        CollagePanel(_source(dataset, run, tab=str(index)))
        for index, run in enumerate(runs[:3])
    ]
    result = build_collage_figure(panels, CollageLayout(columns=1), dpi=100)
    assert len(result.cell_rects) == 3
    width_in, height_in = result.figure.get_size_inches()
    sizes = [
        (box.width * width_in, box.height * height_in)
        for box in result.axes_rects.values()
    ]
    assert all(size == pytest.approx(sizes[0], rel=1e-6, abs=1e-6) for size in sizes)


def test_collage_bode_block_aligns_with_single_axis(synthetic_cv_runs, synthetic_eis_run):
    cv_dataset = Dataset(cv_runs=list(synthetic_cv_runs))
    eis_dataset = Dataset(eis_runs=[synthetic_eis_run])
    cv_source = _source(cv_dataset, synthetic_cv_runs[0], kind="cv_overlay")
    bode_source = PanelSource(
        "b.cvproj",
        "Bode",
        eis_dataset,
        PlotSpec("eis_bode", [synthetic_eis_run.run_id]),
        BUILTIN_PRESETS["daily"],
    )
    result = build_collage_figure(
        [CollagePanel(cv_source), CollagePanel(bode_source)],
        CollageLayout(columns=2),
        dpi=100,
    )
    width_in, height_in = result.figure.get_size_inches()
    cv_box = result.axes_rects[0]
    bode_box = result.axes_rects[1]
    assert (cv_box.width * width_in, cv_box.height * height_in) == pytest.approx(
        (bode_box.width * width_in, bode_box.height * height_in),
        rel=1e-6,
        abs=1e-6,
    )


def test_aspect_ratio_tolerance_and_warning(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    base = BUILTIN_PRESETS["daily"]
    square = base.with_overrides({"figure_size": (3.2, 3.2)})
    source_a = _source(dataset, runs[0], style=base)
    source_b = _source(dataset, runs[1], style=square)
    panels = [CollagePanel(source_a), CollagePanel(source_b)]
    warnings = aspect_ratio_warnings(panels)
    assert warnings and "不同" in warnings[0]
    assert baseline_aspect_ratio(panels) == pytest.approx(4.0 / 3.0)

    close = base.with_overrides({"figure_size": (3.2 * (4.0 / 3.0 + 1e-6), 3.2)})
    assert aspect_ratio_warnings([CollagePanel(source_a), CollagePanel(_source(dataset, runs[1], style=close))]) == []


def test_selection_dialog_first_checked_is_baseline_and_force_ignore(
    synthetic_cv_runs, monkeypatch
):
    app = QApplication.instance() or QApplication([])
    dataset = Dataset(cv_runs=list(synthetic_cv_runs))
    spec = PlotSpec("cv_overlay", [synthetic_cv_runs[0].run_id])
    project = CollageProject(
        Path("a.cvproj"),
        state=ProjectState(dataset=dataset, plots=[spec]),
    )
    failed = CollageProject(Path("b.cvproj"), error="minor load problem")
    dialog = CollageSelectionDialog([project, failed])
    dialog.show()
    app.processEvents()
    child = dialog.tree.topLevelItem(0).child(0)
    child.setCheckState(0, Qt.CheckState.Checked)
    app.processEvents()
    assert len(dialog.selected_sources()) == 1
    assert dialog.ok_button.isEnabled()

    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )
    dialog.accept()
    assert dialog.result() == QDialog.Accepted
    dialog.close()
    app.processEvents()


def test_editor_reorder_blank_and_label_controls(synthetic_cv_runs):
    app = QApplication.instance() or QApplication([])
    data = Dataset(cv_runs=list(synthetic_cv_runs))
    source = _source(data, synthetic_cv_runs[0])
    editor = CollageEditorDialog([CollagePanel(source)])
    editor.show()
    app.processEvents()
    _wait_for_preview(editor, app)
    assert editor.table.rowCount() == 1

    editor._add_blank()
    assert editor.table.rowCount() == 2
    editor._move_panel(1, 0)
    assert editor._panels[0].is_blank
    assert editor._baseline_source is source

    editor.table.selectRow(1)
    editor.label_visible_cb.setChecked(True)
    editor.label_text_edit.setText("(i)")
    editor.label_dx_spin.setValue(8.0)
    editor._on_label_control_changed()
    editor._refresh_preview()
    _wait_for_preview(editor, app)
    assert editor._result is not None
    assert any(text.get_text() == "(i)" for text in editor._result.figure.texts)
    editor.close()
    app.processEvents()


def test_editor_exports_full_canvas_svg(tmp_path, synthetic_cv_runs, monkeypatch):
    app = QApplication.instance() or QApplication([])
    data = Dataset(cv_runs=list(synthetic_cv_runs))
    style = BUILTIN_PRESETS["daily"].with_overrides({"save_dpi": 100})
    source = _source(data, synthetic_cv_runs[0], style=style)
    editor = CollageEditorDialog([CollagePanel(source)])
    editor.show()
    app.processEvents()
    _wait_for_preview(editor, app)
    output = tmp_path / "collage.svg"
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(output), "SVG (*.svg)"),
    )
    editor.export_collage()
    assert output.exists()
    data = output.read_bytes()
    assert b"<svg" in data
    assert b"<image" not in data
    editor.close()
    app.processEvents()


def test_main_window_opens_collage_editor(tmp_path, synthetic_cv_runs, monkeypatch):
    app = QApplication.instance() or QApplication([])
    data = Dataset(cv_runs=list(synthetic_cv_runs))
    spec = PlotSpec("cv_overlay", [synthetic_cv_runs[0].run_id])
    source = _source(data, synthetic_cv_runs[0])
    project = CollageProject(
        Path("a.cvproj"),
        state=ProjectState(dataset=data, plots=[spec]),
    )
    window = MainWindow(settings_path=tmp_path / "config.json")
    from cvanalysis.ui import main_window as main_window_module

    class FakeSelection:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.Accepted

        def selected_sources(self):
            return [source]

    class FakeEntry:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.Accepted

        def layout_file(self):
            return None

        def project_paths(self):
            return [Path("a.cvproj")]

    monkeypatch.setattr(main_window_module, "CollageEntryDialog", FakeEntry)
    monkeypatch.setattr(main_window_module, "CollageSelectionDialog", FakeSelection)
    monkeypatch.setattr(
        main_window_module,
        "load_collage_projects",
        lambda paths, **kwargs: [project],
    )
    window.open_collage()
    for _ in range(200):
        app.processEvents()
        QTest.qWait(10)
        if window._collage_editor is not None and not window._tasks:
            break
    assert isinstance(window._collage_editor, CollageEditorDialog)
    window._collage_editor.close()
    window.close()
    app.processEvents()


# ---------------------------------------------------------------------------
# legend geometry, collision detection and auto-correction


def _paper_panel(dataset, runs, *, legend_location="best", legend_columns=1, paper=None):
    spec = PlotSpec("cv_cap_scan", [run.run_id for run in runs])
    spec.paper_layout = dict(paper or PAPER)
    style = BUILTIN_PRESETS["daily"].with_overrides(
        {
            "legend": True,
            "legend_location": legend_location,
            "legend_columns": legend_columns,
        }
    )
    return PanelSource("a.cvproj", "A", dataset, spec, style)


def _legend_box_inches(figure, legend):
    renderer = figure.canvas.get_renderer()
    box = legend.get_window_extent(renderer)
    return box.width / figure.dpi, box.height / figure.dpi


def test_collage_legend_geometry_matches_single_view(synthetic_cv_runs):
    """A collage legend uses the same compact paper geometry as one plot."""
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    # Pin one legend column so the single view does not auto-split the legend.
    source = _paper_panel(
        dataset,
        runs,
        legend_location="upper right",
        paper={**PAPER, "legend_columns": 1},
    )
    layout = CollageLayout(
        page_width_mm=160.0, columns=2, force_aspect=True, aspect_ratio=4.0 / 3.0
    )
    collage = build_collage_figure([CollagePanel(source)], layout, dpi=100)
    collage_legend = collage.figure.subfigs[0].axes[0].get_legend()
    assert collage_legend is not None
    for name, value in PANEL_LEGEND_GEOMETRY.items():
        assert getattr(collage_legend, name) == pytest.approx(value), name

    single = render_to_new_figure(dataset, source.spec, source.style)
    if single.canvas is None or not hasattr(single.canvas, "get_renderer"):
        FigureCanvasAgg(single)
    single_legend = next(
        ax.get_legend() for ax in single.axes if ax.get_legend() is not None
    )
    insertion = paper_insertion_scale(source.spec.paper_layout, source.style)
    collage_width, collage_height = _legend_box_inches(collage.figure, collage_legend)
    single_width, single_height = _legend_box_inches(single, single_legend)
    # The collage canvas is the printed page; the single view still needs the
    # paper insertion factor before its inches are comparable.
    assert collage_width == pytest.approx(single_width * insertion, rel=0.08)
    assert collage_height == pytest.approx(single_height * insertion, rel=0.15)


def _overlaps(first, second) -> bool:
    return not (
        first.x1 <= second.x0
        or second.x1 <= first.x0
        or first.y1 <= second.y0
        or second.y1 <= first.y0
    )


def _axis_frame_boxes(result, index=0):
    renderer = result.figure.canvas.get_renderer()
    axes = [
        ax for ax in result.figure.subfigs[index].axes if getattr(ax, "axison", True)
    ]
    return renderer, axes


def test_collage_number_moves_outside_when_it_overlaps_the_legend(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    source = _paper_panel(dataset, runs, legend_location="upper left")
    layout = CollageLayout(
        page_width_mm=100.0, columns=2, force_aspect=True, aspect_ratio=4.0 / 3.0
    )
    panels = [CollagePanel(source, PanelLabel())]
    detected = build_collage_figure(panels, layout, dpi=100, auto_correct=False)
    assert any(conflict.kind == "label" for conflict in detected.conflicts)
    assert detected.auto_corrected is False

    corrected = build_collage_figure(panels, layout, dpi=100, auto_correct=True)
    assert corrected.auto_corrected is True
    renderer, axes = _axis_frame_boxes(corrected)
    axis = axes[0]
    legend = axis.get_legend()
    assert legend is not None
    label = next(text for text in corrected.figure.texts if text.get_text() == "1")
    label_box = label.get_window_extent(renderer)
    axes_box = axis.get_window_extent(renderer)
    assert label_box.y0 >= axes_box.y1 - 1e-6
    assert not _overlaps(label_box, legend.get_window_extent(renderer))

    # Without the repair the conflict is really drawn: label inside, overlapping.
    detected_renderer, detected_axes = _axis_frame_boxes(detected)
    detected_axis = detected_axes[0]
    detected_label = next(
        text for text in detected.figure.texts if text.get_text() == "1"
    )
    detected_legend = detected_axis.get_legend()
    assert detected_legend is not None
    assert _overlaps(
        detected_label.get_window_extent(detected_renderer),
        detected_legend.get_window_extent(detected_renderer),
    )
    # The repair only reserves vertical space; axes frames stay identical.
    assert corrected.axes_rects[0].width == pytest.approx(
        detected.axes_rects[0].width, rel=1e-9
    )
    assert corrected.figure.get_figheight() > detected.figure.get_figheight()


def test_collage_oversized_legend_is_moved_above_the_frame(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    source = _paper_panel(dataset, runs, legend_location="upper center", legend_columns=3)
    # A single label must exceed the frame even after reducing to one column.
    # Otherwise font metrics and tick geometry may legitimately allow the
    # less-invasive one-column correction on different Matplotlib versions.
    source.text_values = {"legend.measured": "Measurement points"}
    layout = CollageLayout(
        page_width_mm=60.0, columns=2, force_aspect=True, aspect_ratio=4.0 / 3.0
    )
    panels = [CollagePanel(source)]
    detected = build_collage_figure(panels, layout, dpi=100, auto_correct=False)
    assert any(conflict.kind == "legend" for conflict in detected.conflicts)
    corrected = build_collage_figure(panels, layout, dpi=100, auto_correct=True)
    assert corrected.auto_corrected is True
    renderer, axes = _axis_frame_boxes(corrected)
    axis = axes[0]
    legend = axis.get_legend()
    assert legend is not None
    legend_box = legend.get_window_extent(renderer)
    assert legend_box.y0 >= axis.get_window_extent(renderer).y1 - 1e-6
    assert not _overlaps(legend_box, axis.get_window_extent(renderer))
    # An existing top margin may already have enough space for the repaired
    # legend, so the whole figure does not necessarily need to become taller.
    assert legend_box.y1 <= corrected.figure.bbox.y1 + 1e-6


def test_collage_warnings_hide_import_time_render_diagnostics(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    runs[0].warnings = [*runs[0].warnings, "测试诊断：仅导入时出现"]
    dataset = Dataset(cv_runs=runs)
    source = PanelSource(
        "a.cvproj",
        "A",
        dataset,
        PlotSpec("cv_overlay", [runs[0].run_id]),
        BUILTIN_PRESETS["daily"],
    )
    layout = CollageLayout(columns=1)
    plain = build_collage_figure([CollagePanel(source)], layout, dpi=100)
    prefix = f"{source.display_name}："
    matches = [message for message in plain.warnings if "测试诊断" in message]
    assert matches and matches[0].startswith(prefix)
    # The import step stores the same renderer diagnostic on the panel source;
    # a preview rebuild must then stay silent about it.
    source.diagnostics = (matches[0][len(prefix) :],)
    filtered = build_collage_figure([CollagePanel(source)], layout, dpi=100)
    assert not any("测试诊断" in message for message in filtered.warnings)


def test_load_collage_projects_records_render_diagnostics(tmp_path, synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    runs[0].warnings = [*runs[0].warnings, "测试诊断：仅导入时出现"]
    dataset = Dataset(cv_runs=runs)
    spec = PlotSpec("cv_overlay", [run.run_id for run in runs])
    path = tmp_path / "diag.cvproj"
    save_project(path, dataset, plots=[spec], name="diag")

    projects = load_collage_projects([path])
    captured = projects[0].diagnostics.get(0, [])
    assert any("测试诊断" in message for message in captured)
    source = panel_source_from_plot(projects[0], 0)
    assert source.diagnostics
    assert any("测试诊断" in message for message in source.diagnostics)


# ---------------------------------------------------------------------------
# printed axis-text padding matches the single paper plot


def _axis_text_gaps_mm(figure, axis):
    """Measure title padding from the outer edges of tick labels, in mm."""
    if figure.canvas is None or not hasattr(figure.canvas, "get_renderer"):
        FigureCanvasAgg(figure)
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    xlabel = axis.xaxis.label.get_window_extent(renderer)
    ylabel = axis.yaxis.label.get_window_extent(renderer)
    xticks = [t.get_window_extent(renderer) for t in axis.get_xticklabels() if t.get_visible() and t.get_text()]
    yticks = [t.get_window_extent(renderer) for t in axis.get_yticklabels() if t.get_visible() and t.get_text()]
    assert xticks and yticks
    dpi = figure.dpi
    return (
        (min(t.y0 for t in xticks) - xlabel.y1) / dpi * 25.4,
        (min(t.x0 for t in yticks) - ylabel.x1) / dpi * 25.4,
    )


def test_collage_axis_text_padding_matches_single_paper_plot(synthetic_cv_runs):
    """Paper-compensated panels keep the single view's printed tick/title gaps."""
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    paper = {**PAPER, "fraction": 0.25}
    source = _typography_source(dataset, runs, paper=paper)
    layout = CollageLayout(
        page_width_mm=100.0,
        columns=1,
        force_aspect=True,
        aspect_ratio=4.0 / 3.0,
    )
    result = build_collage_figure([CollagePanel(source)], layout, dpi=100)
    axis = result.figure.subfigs[0].axes[0]
    insertion = paper_insertion_scale(paper, source.style)
    # finish_paper() uses a 2 pt axis-title pad and keeps matplotlib's default
    # tick pads on the source canvas; the collage draws directly at print size,
    # so those pads must carry the same insertion factor or the labels drift
    # away from the frame compared with one independently drawn plot.
    assert axis.xaxis.labelpad == pytest.approx(PAPER_AXIS_LABEL_PAD_PT * insertion)
    assert axis.yaxis.labelpad == pytest.approx(PAPER_AXIS_LABEL_PAD_PT * insertion)
    assert axis.xaxis.majorTicks[0].get_pad() == pytest.approx(
        float(matplotlib.rcParams["xtick.major.pad"]) * insertion
    )
    single = render_to_new_figure(dataset, source.spec, source.style)
    single_x, single_y = _axis_text_gaps_mm(single, single.axes[0])
    collage_x, collage_y = _axis_text_gaps_mm(result.figure, axis)
    assert collage_x == pytest.approx(single_x * insertion, abs=0.1)
    assert collage_y == pytest.approx(single_y * insertion, abs=0.1)

    # The page-wide typography multiplier also enlarges these gaps, so the
    # whole type layer stays proportional at 150%.
    scaled = build_collage_figure(
        [CollagePanel(source)],
        CollageLayout(
            page_width_mm=100.0,
            columns=1,
            force_aspect=True,
            aspect_ratio=4.0 / 3.0,
            typography_scale=1.5,
        ),
        dpi=100,
    )
    scaled_axis = scaled.figure.subfigs[0].axes[0]
    assert scaled_axis.xaxis.labelpad == pytest.approx(axis.xaxis.labelpad * 1.5)
    assert scaled_axis.xaxis.majorTicks[0].get_pad() == pytest.approx(
        axis.xaxis.majorTicks[0].get_pad() * 1.5
    )

    # A plot without a paper layout keeps matplotlib's own canvas defaults.
    plain = PanelSource(
        "a.cvproj",
        "A",
        dataset,
        PlotSpec("cv_cap_scan", [run.run_id for run in runs]),
        BUILTIN_PRESETS["daily"],
    )
    plain_result = build_collage_figure([CollagePanel(plain)], layout, dpi=100)
    plain_axis = plain_result.figure.subfigs[0].axes[0]
    assert plain_axis.xaxis.labelpad == pytest.approx(
        float(matplotlib.rcParams["axes.labelpad"])
    )
    assert plain_axis.xaxis.majorTicks[0].get_pad() == pytest.approx(
        float(matplotlib.rcParams["xtick.major.pad"])
    )


# ---------------------------------------------------------------------------
# panel numbers outside the nominal page grow the canvas adaptively


def _label_outside_collage(dataset, runs, label: PanelLabel, *, columns=1, width_mm=100.0):
    source = _typography_source(dataset, runs, paper=PAPER)
    layout = CollageLayout(
        page_width_mm=width_mm,
        columns=columns,
        force_aspect=True,
        aspect_ratio=4.0 / 3.0,
    )
    return build_collage_figure([CollagePanel(source, label)], layout, dpi=100)


def test_collage_number_outside_canvas_grows_only_the_needed_side(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    base = _label_outside_collage(dataset, runs, PanelLabel())
    base_width, base_height = base.figure.get_size_inches()

    # Each case moves the number past one page edge; only that side may grow.
    cases = {
        "left": (PanelLabel(anchor="top-left", dx_pt=-60.0), (True, False), "x0"),
        "right": (PanelLabel(anchor="top-right", dx_pt=60.0), (True, False), "x1"),
        "top": (PanelLabel(anchor="top-left", dy_pt=-60.0), (False, True), "y1"),
        "bottom": (PanelLabel(anchor="bottom-left", dy_pt=60.0), (False, True), "y0"),
    }
    for name, (label, (grows_width, grows_height), side) in cases.items():
        result = _label_outside_collage(dataset, runs, label)
        width, height = result.figure.get_size_inches()
        if grows_width:
            assert width > base_width + 1e-6, name
        else:
            assert width == pytest.approx(base_width, rel=1e-9), name
        if grows_height:
            assert height > base_height + 1e-6, name
        else:
            assert height == pytest.approx(base_height, rel=1e-9), name

        renderer = result.figure.canvas.get_renderer()
        text = next(item for item in result.figure.texts if item.get_text() == "1")
        box = text.get_window_extent(renderer)
        figure_box = result.figure.bbox
        assert box.x0 >= figure_box.x0 - 1e-6, name
        assert box.x1 <= figure_box.x1 + 1e-6, name
        assert box.y0 >= figure_box.y0 - 1e-6, name
        assert box.y1 <= figure_box.y1 + 1e-6, name
        # Adaptive and minimal: the grown side keeps the normal page edge pad.
        if side == "x0":
            margin = (box.x0 - figure_box.x0) / result.figure.dpi
        elif side == "x1":
            margin = (figure_box.x1 - box.x1) / result.figure.dpi
        elif side == "y0":
            margin = (box.y0 - figure_box.y0) / result.figure.dpi
        else:
            margin = (figure_box.y1 - box.y1) / result.figure.dpi
        assert margin == pytest.approx(LABEL_CANVAS_EDGE_PAD_IN, abs=1e-6), name


def test_collage_number_canvas_growth_is_reversible_and_keeps_print_sizes(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    base = _label_outside_collage(dataset, runs, PanelLabel())
    outside = _label_outside_collage(
        dataset, runs, PanelLabel(anchor="top-left", dx_pt=-60.0, dy_pt=-60.0)
    )
    back = _label_outside_collage(dataset, runs, PanelLabel())

    # Left + top growth; the nominal page is unchanged in both dimensions.
    base_width, base_height = base.figure.get_size_inches()
    outside_width, outside_height = outside.figure.get_size_inches()
    assert outside_width > base_width
    assert outside_height > base_height
    # Moving the number back inside restores the original canvas exactly.
    assert back.figure.get_size_inches() == pytest.approx(
        base.figure.get_size_inches(), rel=1e-9
    )

    # The frame and every printed size are measured against the nominal page and
    # must not change just because the canvas had to grow.
    base_frame = _frame_in(base)
    outside_frame = _frame_in(outside)
    assert outside_frame[0] == pytest.approx(base_frame[0], rel=1e-9)
    assert outside_frame[1] == pytest.approx(base_frame[1], rel=1e-9)
    base_sizes = _panel_text_sizes(base)
    outside_sizes = _panel_text_sizes(outside)
    for kind in ("xlabel", "tick", "annotation", "legend"):
        assert outside_sizes[kind] == pytest.approx(base_sizes[kind], rel=1e-9), kind
    base_label = base.figure.texts[0]
    outside_label = next(item for item in outside.figure.texts if item.get_text() == "1")
    assert outside_label.get_fontsize() == pytest.approx(base_label.get_fontsize())
    base_line = base.figure.subfigs[0].axes[0].lines[0].get_linewidth()
    outside_line = outside.figure.subfigs[0].axes[0].lines[0].get_linewidth()
    assert outside_line == pytest.approx(base_line)
    # Offsets stay printed points, independent of the expanded canvas.
    assert outside_sizes["label_offset"] == pytest.approx(-60.0, rel=1e-6)


def test_collage_canvas_grows_for_numbers_on_both_sides(synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    dataset = Dataset(cv_runs=runs)
    source = _typography_source(dataset, runs, paper=PAPER)
    layout = CollageLayout(
        page_width_mm=120.0,
        columns=2,
        force_aspect=True,
        aspect_ratio=4.0 / 3.0,
    )
    base = build_collage_figure([CollagePanel(source), CollagePanel(source)], layout, dpi=100)
    panels = [
        CollagePanel(source, PanelLabel(anchor="top-left", dx_pt=-60.0)),
        CollagePanel(source, PanelLabel(anchor="top-right", dx_pt=60.0)),
    ]
    result = build_collage_figure(panels, layout, dpi=100)
    assert result.figure.get_figwidth() > base.figure.get_figwidth()
    assert result.figure.get_figheight() == pytest.approx(base.figure.get_figheight(), rel=1e-9)
    # Both numbers are contained and the frames stay identical.
    renderer = result.figure.canvas.get_renderer()
    figure_box = result.figure.bbox
    for text in result.figure.texts:
        box = text.get_window_extent(renderer)
        assert box.x0 >= figure_box.x0 - 1e-6
        assert box.x1 <= figure_box.x1 + 1e-6
    assert result.axes_rects[0].width == pytest.approx(result.axes_rects[1].width, rel=1e-9)
    # Figures are now different widths, so compare the frames in inches.
    assert _frame_in(result)[0] == pytest.approx(_frame_in(base)[0], rel=1e-9)
    assert _frame_in(result)[1] == pytest.approx(_frame_in(base)[1], rel=1e-9)
