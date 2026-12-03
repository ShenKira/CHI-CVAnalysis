# -*- coding: utf-8 -*-
"""Collage layout files: schema, restore, placeholders and entry dialog."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import matplotlib
import pytest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

matplotlib.use("Agg")

from cvanalysis.domain.models import Dataset
from cvanalysis.plotting.collage import (
    CollageLayout,
    CollagePanel,
    MissingPanel,
    PanelLabel,
    build_collage_figure,
)
from cvanalysis.plotting.spec import PlotSpec
from cvanalysis.services.collage_layout_service import (
    COLLAGE_LAYOUT_FORMAT,
    COLLAGE_LAYOUT_SUFFIX,
    COLLAGE_LAYOUT_VERSION,
    load_collage_layout,
    resolve_layout_panels,
    save_collage_layout,
)
from cvanalysis.services.collage_service import (
    load_collage_projects,
    panel_source_from_plot,
)
from cvanalysis.services.project_service import save_project
from cvanalysis.services.settings_service import SettingsService
from cvanalysis.ui.dialogs.collage_editor_dialog import CollageEditorDialog
from cvanalysis.ui.dialogs.collage_entry_dialog import CollageEntryDialog
from cvanalysis.ui.main_window import MainWindow


# ---------------------------------------------------------------------------
# helpers


def _write_project(tmp_path, runs, name="project.cvproj", *, specs=None, subdir=""):
    folder = tmp_path / subdir if subdir else tmp_path
    folder.mkdir(parents=True, exist_ok=True)
    dataset = Dataset(cv_runs=list(runs))
    plots = specs if specs is not None else [
        PlotSpec("cv_overlay", [run.run_id for run in runs])
    ]
    path = folder / name
    save_project(path, dataset, plots=plots, name=Path(name).stem)
    return path


def _panels_for(paths, *, indices=None, labels=None):
    """Load projects and build panels in the given (path, plot index) order."""
    spec_list = indices if indices is not None else [0] * len(paths)
    projects = load_collage_projects([Path(path) for path in paths])
    panels = []
    for project, index, label in zip(projects, spec_list, labels or [None] * len(projects)):
        source = panel_source_from_plot(project, index)
        panels.append(CollagePanel(source, label.copy() if label else PanelLabel()))
    return panels, projects


def _layout(**overrides) -> CollageLayout:
    values = dict(
        page_width_mm=170.0,
        width_fraction=0.9,
        panel_gap_mm=1.2,
        sync_typography=False,
        force_aspect=True,
        aspect_ratio=4.0 / 3.0,
        columns=2,
        flow="column",
        number_style="(A)",
        typography_scale=1.25,
    )
    values.update(overrides)
    return CollageLayout(**values)


def _rewrite_plots(path, runs, specs):
    dataset = Dataset(cv_runs=list(runs))
    save_project(path, dataset, plots=specs, name=path.stem)


def _wait_for_preview(editor, app: QApplication, timeout: float = 60.0) -> None:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        time.sleep(0.01)
        if editor._preview_thread is None and not editor._preview_pending:
            if editor._result is not None:
                break
    app.processEvents()


def _frame_inches(result, index):
    width_in, height_in = result.figure.get_size_inches()
    box = result.axes_rects[index]
    return box.width * width_in, box.height * height_in


# ---------------------------------------------------------------------------
# service level


def test_layout_roundtrip_preserves_layout_panels_labels_and_blanks(
    tmp_path, synthetic_cv_runs
):
    runs = list(synthetic_cv_runs)
    first = _write_project(
        tmp_path,
        runs[:2],
        "alpha.cvproj",
        specs=[
            PlotSpec("cv_overlay", [run.run_id for run in runs[:2]]),
            PlotSpec("cv_cap_scan", [run.run_id for run in runs[:2]]),
        ],
    )
    second = _write_project(
        tmp_path,
        runs[2:],
        "beta.cvproj",
        specs=[PlotSpec("cv_cap_scan", [runs[2].run_id])],
    )
    panels, projects = _panels_for(
        [first, second],
        indices=[1, 0],
        labels=[
            PanelLabel(text="(a)", anchor="top-left", dx_pt=6.0, dy_pt=6.0, size_pt=13.5),
            PanelLabel(text="(c)", anchor="bottom-right", dx_pt=7.5, dy_pt=-3.0),
        ],
    )
    panels.insert(1, CollagePanel(label=PanelLabel(visible=False)))
    layout = _layout()
    assert layout.typography_scale == pytest.approx(1.25)

    target = tmp_path / f"版面{COLLAGE_LAYOUT_SUFFIX}"
    written = save_collage_layout(
        target, layout, panels, baseline_index=0, export={"dpi": 600, "format": "png"}
    )

    assert written == target
    assert not (tmp_path / (target.name + ".tmp")).exists()
    payload = json.loads(written.read_text(encoding="utf-8"))
    assert payload["format"] == COLLAGE_LAYOUT_FORMAT
    assert payload["version"] == COLLAGE_LAYOUT_VERSION
    assert payload["baseline_panel_index"] == 0
    assert payload["layout"]["typography_scale"] == pytest.approx(1.25)
    assert payload["panels"][0]["label"]["size_pt"] == pytest.approx(13.5)

    loaded = load_collage_layout(written)
    assert loaded.layout == layout
    assert loaded.layout.typography_scale == pytest.approx(1.25)
    assert loaded.baseline_index == 0
    assert loaded.export == {"dpi": 600, "format": "png"}
    assert loaded.issues == []
    assert [entry.blank for entry in loaded.panels] == [False, True, False]
    assert loaded.panels[0].label == panels[0].label
    assert loaded.panels[0].label.size_pt == pytest.approx(13.5)
    assert loaded.panels[2].label.size_pt is None
    assert loaded.panels[2].label == panels[2].label
    assert loaded.panels[0].plot_raw["kind"] == "cv_cap_scan"
    assert loaded.panels[0].plot_raw["run_count"] == 2

    restored, baseline_index, warnings = resolve_layout_panels(loaded, projects)
    assert len(restored) == 3
    assert restored[1].is_blank
    assert [panel.label.text for panel in restored] == ["(a)", "", "(c)"]
    assert restored[0].label.size_pt == pytest.approx(13.5)
    assert restored[0].source.spec.kind == "cv_cap_scan"
    assert baseline_index == 0
    assert warnings == []

def test_layout_uses_relative_paths_and_survives_moving_the_folder(
    tmp_path, synthetic_cv_runs
):
    bundle = tmp_path / "bundle"
    project = _write_project(bundle, synthetic_cv_runs[:1], "alpha.cvproj", subdir="data")
    panels, _ = _panels_for([project])
    target = bundle / f"layout{COLLAGE_LAYOUT_SUFFIX}"
    save_collage_layout(target, _layout(), panels)

    payload = json.loads(target.read_text(encoding="utf-8"))
    recorded = payload["panels"][0]["project"]
    assert recorded["path"] == str(Path("data") / "alpha.cvproj")
    assert Path(recorded["absolute_path"]).is_absolute()

    moved = tmp_path / "moved"
    shutil.move(str(bundle), str(moved))
    moved_layout = moved / target.name
    loaded = load_collage_layout(moved_layout)
    assert loaded.issues == []
    assert loaded.panels[0].project_path == moved / "data" / "alpha.cvproj"
    restored, _, warnings = resolve_layout_panels(
        loaded, load_collage_projects([moved / "data" / "alpha.cvproj"])
    )
    assert restored[0].source is not None
    assert warnings == []


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "不是合法 JSON"),
        (json.dumps({"format": "something-else", "version": 1}), "format 不匹配"),
        (
            json.dumps({"format": COLLAGE_LAYOUT_FORMAT, "version": 999}),
            "高于当前支持版本",
        ),
        (json.dumps([1, 2, 3]), "顶层必须是 JSON 对象"),
    ],
)
def test_layout_rejects_unusable_files(tmp_path, content, message):
    path = tmp_path / f"broken{COLLAGE_LAYOUT_SUFFIX}"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_collage_layout(path)
    with pytest.raises(ValueError, match="无法读取排版文件"):
        load_collage_layout(tmp_path / "missing.cvlayout")


def test_layout_reports_changed_and_missing_files(tmp_path, synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    changed = _write_project(tmp_path, runs[:1], "changed.cvproj")
    missing = _write_project(tmp_path, runs[1:2], "missing.cvproj")
    panels, projects = _panels_for([changed, missing])
    target = tmp_path / f"layout{COLLAGE_LAYOUT_SUFFIX}"
    save_collage_layout(target, _layout(), panels)

    # Same file, different content: the layout must point that out but still draw.
    _rewrite_plots(
        changed,
        runs[:1],
        [PlotSpec("cv_overlay", [runs[0].run_id]), PlotSpec("cv_cap_scan", [runs[0].run_id])],
    )
    missing.unlink()

    loaded = load_collage_layout(target)
    kinds = {issue.kind for issue in loaded.issues}
    assert kinds == {"changed_file", "missing_file"}
    assert any("已修改" in issue.message for issue in loaded.issues)
    assert any("文件不存在" in issue.message for issue in loaded.issues)

    reloaded = load_collage_projects([changed, missing])
    restored, _, warnings = resolve_layout_panels(loaded, reloaded)
    assert restored[0].source is not None
    assert restored[1].is_placeholder
    assert "项目文件缺失" in restored[1].missing.text
    assert any("已修改" in message for message in warnings)
    assert any("缺失" in message for message in warnings)


def test_layout_plot_resolution_survives_index_drift(tmp_path, synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    project = _write_project(
        tmp_path,
        runs[:1],
        "alpha.cvproj",
        specs=[
            PlotSpec("cv_overlay", [runs[0].run_id]),
            PlotSpec("cv_cap_scan", [runs[0].run_id]),
        ],
    )
    panels, _ = _panels_for([project], indices=[1])
    target = tmp_path / f"layout{COLLAGE_LAYOUT_SUFFIX}"
    save_collage_layout(target, _layout(), panels)

    # Same plots, reversed order: the recorded index is stale.
    _rewrite_plots(
        project,
        runs[:1],
        [
            PlotSpec("cv_cap_scan", [runs[0].run_id]),
            PlotSpec("cv_overlay", [runs[0].run_id]),
        ],
    )
    loaded = load_collage_layout(target)
    restored, _, warnings = resolve_layout_panels(
        loaded, load_collage_projects([project])
    )
    assert restored[0].source is not None
    assert restored[0].source.spec.kind == "cv_cap_scan"
    assert restored[0].source.plot_index == 0
    assert any("位置已变化" in message for message in warnings)


def test_layout_missing_plot_keeps_slot_as_placeholder(tmp_path, synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    project = _write_project(
        tmp_path,
        runs[:1],
        "alpha.cvproj",
        specs=[
            PlotSpec("cv_overlay", [runs[0].run_id]),
            PlotSpec("cv_cap_scan", [runs[0].run_id]),
        ],
    )
    panels, _ = _panels_for([project], indices=[1])
    panels.append(CollagePanel())
    target = tmp_path / f"layout{COLLAGE_LAYOUT_SUFFIX}"
    save_collage_layout(target, _layout(), panels, baseline_index=0)

    # Drop the referenced plot but keep the project readable.
    _rewrite_plots(project, runs[:1], [PlotSpec("cv_overlay", [runs[0].run_id])])
    loaded = load_collage_layout(target)
    restored, baseline_index, warnings = resolve_layout_panels(
        loaded, load_collage_projects([project])
    )
    assert len(restored) == 2
    assert restored[0].is_placeholder
    assert "标签页缺失" in restored[0].missing.text
    assert "cv_cap_scan" in restored[0].missing.text
    assert restored[1].is_blank
    assert baseline_index is None
    assert any("找不到标签页" in message for message in warnings)
    assert any("基准面板缺失" in message for message in warnings)


def test_layout_reference_survives_resave_after_missing(tmp_path, synthetic_cv_runs):
    runs = list(synthetic_cv_runs)
    first = _write_project(tmp_path, runs[:1], "alpha.cvproj")
    second = _write_project(tmp_path, runs[1:2], "beta.cvproj")
    panels, _ = _panels_for([first, second])
    target = tmp_path / f"layout{COLLAGE_LAYOUT_SUFFIX}"
    save_collage_layout(target, _layout(), panels, baseline_index=0)

    second.unlink()
    loaded = load_collage_layout(target)
    restored, baseline_index, _ = resolve_layout_panels(
        loaded, load_collage_projects([first])
    )
    assert restored[1].is_placeholder
    assert "beta.cvproj" in restored[1].missing.text

    resaved = save_collage_layout(
        tmp_path / f"resaved{COLLAGE_LAYOUT_SUFFIX}",
        loaded.layout,
        restored,
        baseline_index=baseline_index,
    )
    again = load_collage_layout(resaved)
    assert [entry.project_raw.get("file_name") for entry in again.panels] == [
        "alpha.cvproj",
        "beta.cvproj",
    ]
    assert again.panels[1].project_raw["absolute_path"].endswith("beta.cvproj")


def test_collage_renders_placeholder_text_and_keeps_frames_aligned(
    tmp_path, synthetic_cv_runs
):
    project = _write_project(tmp_path, synthetic_cv_runs[:1], "alpha.cvproj")
    panels, _ = _panels_for([project])
    panels.append(
        CollagePanel(
            source=None,
            missing=MissingPanel("项目文件缺失\nbeta.cvproj", {"project": {"file_name": "beta.cvproj"}}),
        )
    )
    layout = CollageLayout(
        page_width_mm=160.0, columns=2, force_aspect=True, aspect_ratio=4.0 / 3.0
    )
    result = build_collage_figure(panels, layout, dpi=100)

    frames = [_frame_inches(result, index) for index in (0, 1)]
    assert frames[0] == pytest.approx(frames[1], rel=1e-3, abs=0.02)
    placeholder_axes = result.figure.subfigs[1].axes[0]
    texts = [text.get_text() for text in placeholder_axes.texts if text.get_text()]
    assert any("项目文件缺失" in text and "beta.cvproj" in text for text in texts)
    assert any("缺失" in message for message in result.warnings)
    # A missing panel still occupies a numbered slot.
    labels = [text.get_text() for text in result.figure.texts]
    assert labels == ["1", "2"]
    # The note must stay inside its frame.
    assert placeholder_axes.axison is False


# ---------------------------------------------------------------------------
# entry dialog


def _dialog(tmp_path, projects) -> CollageEntryDialog:
    QApplication.instance() or QApplication([])
    settings = SettingsService(tmp_path / "config.json")
    dialog = CollageEntryDialog(settings)
    if projects:
        dialog.add_project_paths(projects)
    return dialog


def test_entry_dialog_starts_with_new_layout(tmp_path, synthetic_cv_runs):
    project = _write_project(tmp_path, synthetic_cv_runs[:1], "alpha.cvproj")
    app = QApplication.instance() or QApplication([])
    dialog = _dialog(tmp_path, [])
    dialog.show()
    app.processEvents()
    assert dialog.layout_combo.currentText() == "新建排版"
    assert dialog.layout_file() is None
    assert not dialog.ok_button.isEnabled()
    assert dialog.project_paths() == []

    dialog.add_project_paths([project])
    app.processEvents()
    assert [path.name for path in dialog.project_paths()] == ["alpha.cvproj"]
    assert dialog.ok_button.isEnabled()
    dialog.accept()
    assert dialog.result() == QDialog.Accepted
    dialog.close()
    app.processEvents()


def test_entry_dialog_loads_saved_layout_and_reports_issues(
    tmp_path, synthetic_cv_runs, monkeypatch
):
    runs = list(synthetic_cv_runs)
    first = _write_project(tmp_path, runs[:1], "alpha.cvproj")
    second = _write_project(tmp_path, runs[1:2], "beta.cvproj")
    panels, _ = _panels_for([first, second])
    target = tmp_path / f"layout{COLLAGE_LAYOUT_SUFFIX}"
    save_collage_layout(target, _layout(), panels)

    app = QApplication.instance() or QApplication([])
    dialog = _dialog(tmp_path, [])
    assert dialog.select_layout(target)
    app.processEvents()
    assert dialog.layout_file() is not None
    assert [path.name for path in dialog.project_paths()] == ["alpha.cvproj", "beta.cvproj"]
    assert "已读取排版" in dialog.layout_hint.text()

    # Delete one referenced project, refresh by reloading the layout.
    second.unlink()
    assert dialog.select_layout(target)
    app.processEvents()
    assert "文件不存在" in dialog.warning_label.text()

    # Re-point it at a copy and the warning clears.
    replacement = _write_project(tmp_path / "elsewhere", runs[1:2], "beta.cvproj")
    assert dialog.replace_project(second, replacement)
    app.processEvents()
    assert [path.name for path in dialog.project_paths()] == ["alpha.cvproj", "beta.cvproj"]
    assert str(replacement) in {str(path) for path in dialog.project_paths()}
    assert "文件不存在" not in dialog.warning_label.text()

    # Dropping a listed project keeps its panels, which become placeholders.
    dialog.project_list.setCurrentRow(1)
    dialog._remove_selected()
    app.processEvents()
    assert [path.name for path in dialog.project_paths()] == ["alpha.cvproj"]
    assert "已排除" in dialog.warning_label.text()
    assert "提示框" in dialog.warning_label.text()
    dialog.close()
    app.processEvents()


def test_entry_dialog_rejects_duplicate_basenames(tmp_path, synthetic_cv_runs, monkeypatch):
    first = _write_project(tmp_path / "one", synthetic_cv_runs[:1], "same.cvproj")
    second = _write_project(tmp_path / "two", synthetic_cv_runs[1:2], "same.cvproj")
    app = QApplication.instance() or QApplication([])
    dialog = _dialog(tmp_path, [first, second])
    shown: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "critical", lambda *args, **kwargs: shown.append(args[2] if len(args) > 2 else "")
    )
    dialog.accept()
    assert shown and "同名" in shown[0]
    assert dialog.result() != QDialog.Accepted
    dialog.close()
    app.processEvents()


# ---------------------------------------------------------------------------
# editor


def test_editor_restores_layout_and_saves_it(tmp_path, synthetic_cv_runs, monkeypatch):
    project = _write_project(tmp_path, synthetic_cv_runs[:2], "alpha.cvproj")
    panels, _ = _panels_for(
        [project], labels=[PanelLabel(text="(a)", size_pt=12.0)]
    )
    panels.append(CollagePanel())
    layout = _layout(page_width_mm=120.0, columns=1, force_aspect=False, aspect_ratio=None)

    app = QApplication.instance() or QApplication([])
    editor = CollageEditorDialog(panels, layout=layout)
    editor.show()
    app.processEvents()
    _wait_for_preview(editor, app)
    assert editor.page_width_spin.value() == pytest.approx(120.0)
    assert editor.columns_spin.value() == 1
    assert editor.typography_scale_spin.value() == pytest.approx(125.0)
    assert editor.label_size_cb.isChecked()
    assert editor.label_size_spin.value() == pytest.approx(12.0)
    assert "第 1 个" in editor.label_group.title() and "(a)" in editor.label_group.title()
    assert not editor.force_aspect_cb.isChecked()
    assert editor.layout_label.text() == "排版：未保存（仅本次会话）"
    assert editor._dirty is False

    target = tmp_path / f"saved{COLLAGE_LAYOUT_SUFFIX}"
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(target), "layout")
    )
    saved: list[str] = []
    editor.layout_saved.connect(saved.append)
    assert editor.save_layout() is True
    assert target.is_file()
    assert saved == [str(target)]
    assert editor._dirty is False
    assert target.name in editor.layout_label.text()

    editor.page_width_spin.setValue(150.0)
    editor._schedule_preview()
    assert editor._dirty is True
    assert "已修改" in editor.layout_label.text()

    editor._closing_preview = True
    editor.close()
    app.processEvents()

    loaded = load_collage_layout(target)
    assert loaded.layout.page_width_mm == pytest.approx(120.0)
    assert loaded.layout.typography_scale == pytest.approx(1.25)
    assert len(loaded.panels) == 2
    assert loaded.panels[0].label.size_pt == pytest.approx(12.0)
    assert loaded.panels[1].blank


def test_editor_label_size_toggle_and_group_title(tmp_path, synthetic_cv_runs, monkeypatch):
    runs = list(synthetic_cv_runs)
    project = _write_project(
        tmp_path,
        runs[:2],
        "alpha.cvproj",
        specs=[
            PlotSpec("cv_overlay", [run.run_id for run in runs[:2]]),
            PlotSpec("cv_cap_scan", [run.run_id for run in runs[:2]]),
        ],
    )
    panels, _ = _panels_for(
        [project, project],
        indices=[0, 1],
        labels=[PanelLabel(text=""), PanelLabel(text="(z)")],
    )
    panels.append(CollagePanel())
    app = QApplication.instance() or QApplication([])
    editor = CollageEditorDialog(panels, layout=_layout())
    editor.show()
    app.processEvents()
    _wait_for_preview(editor, app)

    # The group title names the selected panel and the number it carries.
    editor.table.selectRow(0)
    app.processEvents()
    title = editor.label_group.title()
    assert "第 1 个" in title and "(A)" in title  # number_style "(A)" from _layout
    editor.table.selectRow(1)
    app.processEvents()
    assert "第 2 个" in editor.label_group.title() and "(z)" in editor.label_group.title()
    editor.table.selectRow(2)
    app.processEvents()
    assert "空白占位" in editor.label_group.title()

    # Explicit size overrides the style; clearing it returns to "follow style".
    editor.table.selectRow(0)
    app.processEvents()
    assert not editor.label_size_cb.isChecked()
    editor.label_size_cb.setChecked(True)
    editor.label_size_spin.setValue(16.0)
    editor.label_size_spin.editingFinished.emit()
    assert editor._panels[0].label.size_pt == pytest.approx(16.0)
    editor.label_size_cb.setChecked(False)
    assert editor._panels[0].label.size_pt is None
    editor._closing_preview = True
    editor.close()
    app.processEvents()


def test_layout_rejects_invalid_typography_scale_and_label_size(
    tmp_path, synthetic_cv_runs
):
    project = _write_project(tmp_path, synthetic_cv_runs[:1], "alpha.cvproj")
    panels, _ = _panels_for([project])
    target = tmp_path / f"layout{COLLAGE_LAYOUT_SUFFIX}"
    save_collage_layout(target, _layout(), panels)
    payload = json.loads(target.read_text(encoding="utf-8"))
    payload["layout"]["typography_scale"] = 9.0
    payload["panels"][0]["label"]["size_pt"] = 500
    broken = tmp_path / f"broken{COLLAGE_LAYOUT_SUFFIX}"
    broken.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    loaded = load_collage_layout(broken)
    assert loaded.layout.typography_scale == pytest.approx(1.0)
    assert loaded.panels[0].label.size_pt is None
    assert any("字号缩放无效" in message for message in loaded.warnings)


def test_editor_close_skips_prompt_when_disabled(tmp_path, synthetic_cv_runs, monkeypatch):
    project = _write_project(tmp_path, synthetic_cv_runs[:1], "alpha.cvproj")
    panels, _ = _panels_for([project])
    target = tmp_path / f"layout{COLLAGE_LAYOUT_SUFFIX}"
    save_collage_layout(target, _layout(), panels)

    app = QApplication.instance() or QApplication([])
    editor = CollageEditorDialog(panels, layout=_layout(), layout_path=target)
    editor.show()
    app.processEvents()
    _wait_for_preview(editor, app)
    editor.columns_spin.setValue(1)
    editor._schedule_preview()
    assert editor._dirty is True
    monkeypatch.setenv("CVANALYSIS_DISABLE_SAVE_PROMPTS", "1")
    assert editor._confirm_discard() is True
    editor._closing_preview = True
    editor.close()
    app.processEvents()


# ---------------------------------------------------------------------------
# main window integration


def test_open_collage_from_saved_layout_restores_editor(
    tmp_path, synthetic_cv_runs, monkeypatch
):
    runs = list(synthetic_cv_runs)
    project = _write_project(tmp_path, runs[:2], "alpha.cvproj")
    panels, projects = _panels_for([project])
    panels.append(CollagePanel())
    target = tmp_path / f"layout{COLLAGE_LAYOUT_SUFFIX}"
    save_collage_layout(target, _layout(page_width_mm=110.0, columns=1), panels)
    loaded = load_collage_layout(target)

    app = QApplication.instance() or QApplication([])
    window = MainWindow(settings_path=tmp_path / "config.json")
    from cvanalysis.ui import main_window as main_window_module

    class FakeEntry:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.Accepted

        def layout_file(self):
            return loaded

        def project_paths(self):
            return [project]

    monkeypatch.setattr(main_window_module, "CollageEntryDialog", FakeEntry)
    monkeypatch.setattr(
        main_window_module,
        "load_collage_projects",
        lambda paths, **kwargs: projects,
    )
    window.open_collage()
    for _ in range(400):
        app.processEvents()
        time.sleep(0.01)
        if window._collage_editor is not None and not window._tasks:
            break
    editor = window._collage_editor
    assert isinstance(editor, CollageEditorDialog)
    assert editor.page_width_spin.value() == pytest.approx(110.0)
    assert editor.columns_spin.value() == 1
    assert len(editor._panels) == 2
    assert editor._panels[1].is_blank
    assert editor._layout_path == target
    assert str(target) in window.settings_service.settings["app"]["recent_collage_layouts"]
    editor._closing_preview = True
    editor.close()
    window.close()
    app.processEvents()


# ---------------------------------------------------------------------------
# conflict detection / auto-correction prompt


_CONFLICT_PAPER = {
    "enabled": True,
    "text_width_mm": 160.0,
    "fraction": 0.5,
    "body_pt": 10.0,
}


def _conflict_panels(tmp_path, runs):
    """One panel whose top-left number sits under its upper-left legend."""
    dataset = Dataset(cv_runs=list(runs))
    spec = PlotSpec("cv_cap_scan", [run.run_id for run in runs])
    spec.paper_layout = dict(_CONFLICT_PAPER)
    spec.overrides = {
        "legend": True,
        "legend_location": "upper left",
        "legend_columns": 1,
    }
    path = tmp_path / "conflict.cvproj"
    save_project(path, dataset, plots=[spec], name="conflict")
    projects = load_collage_projects([path])
    source = panel_source_from_plot(projects[0], 0)
    return [CollagePanel(source, PanelLabel())]


def _conflict_layout() -> CollageLayout:
    return CollageLayout(
        page_width_mm=100.0,
        columns=2,
        force_aspect=True,
        aspect_ratio=4.0 / 3.0,
        sync_typography=False,
        number_style="(a)",
    )


def test_editor_detects_conflict_and_asks_auto_correct_once(
    tmp_path, synthetic_cv_runs, monkeypatch
):
    app = QApplication.instance() or QApplication([])
    panels = _conflict_panels(tmp_path, synthetic_cv_runs)
    asked: list[list] = []

    def fake_ask(self, conflicts):
        asked.append(list(conflicts))
        return False

    monkeypatch.setattr(CollageEditorDialog, "_ask_auto_correct", fake_ask)
    editor = CollageEditorDialog(panels, layout=_conflict_layout())
    editor.show()
    app.processEvents()
    _wait_for_preview(editor, app)

    assert len(asked) == 1
    assert any(conflict.kind == "label" for conflict in asked[0])
    assert editor._auto_correct is False
    assert editor._result is not None and editor._result.conflicts

    # Later edits reuse the decision instead of asking again.
    editor.page_width_spin.setValue(95.0)
    editor._refresh_preview()
    _wait_for_preview(editor, app)
    assert len(asked) == 1
    assert editor._result is not None and editor._result.auto_corrected is False

    editor._closing_preview = True
    editor.close()
    app.processEvents()


def test_editor_auto_correct_moves_the_number_outside(
    tmp_path, synthetic_cv_runs, monkeypatch
):
    app = QApplication.instance() or QApplication([])
    panels = _conflict_panels(tmp_path, synthetic_cv_runs)
    monkeypatch.setattr(
        CollageEditorDialog, "_ask_auto_correct", lambda self, conflicts: True
    )
    editor = CollageEditorDialog(panels, layout=_conflict_layout())
    editor.show()
    app.processEvents()
    _wait_for_preview(editor, app)

    assert editor._auto_correct is True
    result = editor._result
    assert result is not None and result.auto_corrected
    renderer = result.figure.canvas.get_renderer()
    axis = next(
        ax for ax in result.figure.subfigs[0].axes if getattr(ax, "axison", True)
    )
    label = next(text for text in result.figure.texts if text.get_text().startswith("("))
    assert label.get_window_extent(renderer).y0 >= axis.get_window_extent(renderer).y1

    editor._closing_preview = True
    editor.close()
    app.processEvents()


def test_editor_reports_import_diagnostics_only_once(tmp_path, synthetic_cv_runs):
    app = QApplication.instance() or QApplication([])
    runs = list(synthetic_cv_runs)
    runs[0].warnings = [*runs[0].warnings, "测试诊断：仅导入时出现"]
    dataset = Dataset(cv_runs=runs)
    spec = PlotSpec("cv_overlay", [run.run_id for run in runs])
    path = tmp_path / "diag.cvproj"
    save_project(path, dataset, plots=[spec], name="diag")
    panels, _ = _panels_for([path])
    assert any("测试诊断" in message for message in panels[0].source.diagnostics)

    layout = CollageLayout(page_width_mm=160.0, columns=1)
    editor = CollageEditorDialog(panels, layout=layout)
    emitted: list[str] = []
    editor.warning_reported.connect(emitted.extend)
    editor.show()
    app.processEvents()
    _wait_for_preview(editor, app)
    assert any("测试诊断" in message for message in emitted)

    emitted.clear()
    editor.page_width_spin.setValue(150.0)
    editor._refresh_preview()
    _wait_for_preview(editor, app)
    assert not any("测试诊断" in message for message in emitted)

    editor._closing_preview = True
    editor.close()
    app.processEvents()
