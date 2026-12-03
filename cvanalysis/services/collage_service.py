# -*- coding: utf-8 -*-
"""Load independent project snapshots for the collage editor."""

from __future__ import annotations

from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from matplotlib.backends.backend_agg import FigureCanvasAgg

from cvanalysis.analysis.eis import metrics_from_fit
from cvanalysis.plotting.collage import PanelSource
from cvanalysis.plotting.export import render_to_new_figure
from cvanalysis.plotting.presets import resolve_preset
from cvanalysis.services.dataset_service import AnalysisSettings, refresh_analysis
from cvanalysis.services.project_service import ProjectState, load_project


@dataclass
class CollageProject:
    path: Path
    state: ProjectState | None = None
    warnings: list[str] = field(default_factory=list)
    error: str = ""
    previews: dict[int, bytes] = field(default_factory=dict)
    axes_ratios: dict[int, float] = field(default_factory=dict)
    right_axes: dict[int, bool] = field(default_factory=dict)
    # Renderer diagnostics per plot index, captured while the thumbnails are
    # built.  They are analysis notes that do not affect the drawing, so the
    # collage reports them once at import and never again during edits.
    diagnostics: dict[int, list[str]] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def available(self) -> bool:
        return self.state is not None and bool(self.state.plots)


def duplicate_basenames(paths: list[str | Path]) -> list[str]:
    """Return basenames that occur more than once, ignoring case (Windows)."""
    groups: dict[str, list[str]] = {}
    for raw in paths:
        name = Path(raw).name
        groups.setdefault(name.casefold(), []).append(name)
    return [names[0] for names in groups.values() if len(names) > 1]


def _analysis_settings(state: ProjectState, fallback: AnalysisSettings | None) -> AnalysisSettings:
    settings = state.analysis_settings or {}
    values = {
        key: value
        for key, value in settings.items()
        if key in AnalysisSettings.__dataclass_fields__
    }
    if values:
        return AnalysisSettings(**values)
    return fallback or AnalysisSettings()


def load_collage_projects(
    paths: list[str | Path],
    *,
    fallback_settings: AnalysisSettings | None = None,
    user_presets: dict | None = None,
    color_config: dict | None = None,
    text_values: dict | None = None,
    preview_dpi: int = 120,
) -> list[CollageProject]:
    """Load each project independently; one failure does not abort the batch."""
    loaded: list[CollageProject] = []
    for raw in paths:
        path = Path(raw)
        project = CollageProject(path=path)
        try:
            state = load_project(path)
            settings = _analysis_settings(state, fallback_settings)
            diagnostics = refresh_analysis(state.dataset, settings)
            project.state = state
            project.warnings.extend(state.warnings)
            project.warnings.extend(diagnostics)
            _apply_fit_metrics(state)
            _build_plot_previews(
                project,
                user_presets=user_presets or {},
                color_config=color_config or {},
                text_values=text_values or {},
                preview_dpi=preview_dpi,
            )
        except Exception as exc:  # noqa: BLE001 - user can continue with other files
            project.error = str(exc)
        loaded.append(project)
    return loaded


def _resolve_style(state: ProjectState, spec, user_presets: dict | None):
    style_map = {
        **(user_presets or {}),
        **{
            key: value
            for key, value in (state.styles or {}).items()
            if isinstance(key, str) and isinstance(value, dict)
        },
    }
    return resolve_preset(spec.preset, style_map).with_overrides(spec.overrides)


def _build_plot_previews(
    project: CollageProject,
    *,
    user_presets: dict,
    color_config: dict,
    text_values: dict,
    preview_dpi: int,
) -> None:
    state = project.state
    if state is None:
        return
    metrics = project_metrics(state)
    for plot_index, spec in enumerate(state.plots):
        if not spec.run_ids:
            continue
        try:
            style = _resolve_style(state, spec, user_presets).with_overrides(
                {"save_dpi": preview_dpi, "save_bbox_inches": True}
            )
            diagnostics: list[str] = []
            figure = render_to_new_figure(
                state.dataset,
                spec,
                style,
                color_config=color_config,
                fits=state.fits,
                metrics=metrics,
                text_values=text_values,
                diagnostics=diagnostics,
            )
            FigureCanvasAgg(figure)
            figure.canvas.draw()
            renderer = figure.canvas.get_renderer()
            axes = [
                ax for ax in figure.axes
                if getattr(ax, "axison", True) and ax.get_visible()
            ]
            if axes:
                boxes = [ax.get_window_extent(renderer) for ax in axes]
                union = _union_boxes(boxes)
                if union is not None and union.height > 0:
                    project.axes_ratios[plot_index] = union.width / union.height
            project.right_axes[plot_index] = _has_right_axis(axes)
            project.diagnostics[plot_index] = list(dict.fromkeys(diagnostics))
            buffer = BytesIO()
            figure.savefig(
                buffer,
                format="png",
                dpi=preview_dpi,
                facecolor=figure.get_facecolor(),
                bbox_inches="tight",
            )
            project.previews[plot_index] = buffer.getvalue()
        except Exception as exc:  # noqa: BLE001 - preview must not block loading
            project.warnings.append(f"{spec.label} 预览失败：{exc}")


def _union_boxes(boxes):
    if not boxes:
        return None
    from matplotlib.transforms import Bbox

    return Bbox.union(boxes)


def _has_right_axis(axes) -> bool:
    for index, first in enumerate(axes):
        first_pos = first.get_position().bounds
        for second in axes[index + 1:]:
            second_pos = second.get_position().bounds
            if max(abs(a - b) for a, b in zip(first_pos, second_pos)) > 1e-6:
                continue
            try:
                if first.yaxis.get_ticks_position() == "right":
                    return True
                if second.yaxis.get_ticks_position() == "right":
                    return True
            except Exception:
                continue
    return False


def _apply_fit_metrics(state: ProjectState) -> None:
    for run in state.dataset.eis_runs:
        if run.run_id in state.fits:
            run.summary = metrics_from_fit(run, state.fits[run.run_id], run.summary)


def project_metrics(state: ProjectState) -> dict:
    return {
        run.run_id: run.summary
        for run in state.dataset.eis_runs
        if run.summary is not None
    }


def panel_source_from_plot(
    project: CollageProject,
    plot_index: int,
    *,
    user_presets: dict | None = None,
    color_config: dict | None = None,
    text_values: dict | None = None,
) -> PanelSource:
    if project.state is None:
        raise ValueError(f"{project.name} 未成功加载")
    spec = project.state.plots[plot_index]
    style = _resolve_style(project.state, spec, user_presets)
    tab_name = spec.tab_name.strip() if isinstance(spec.tab_name, str) else ""
    if not tab_name:
        tab_name = spec.label
    return PanelSource(
        file_name=project.path.name,
        tab_name=tab_name,
        dataset=project.state.dataset,
        spec=spec.copy(),
        style=style,
        fits=project.state.fits,
        metrics=project_metrics(project.state),
        color_config=dict(color_config or {}),
        text_values=dict(text_values or {}),
        source_path=str(project.path),
        preview_png=project.previews.get(plot_index, b""),
        axes_aspect_ratio=project.axes_ratios.get(plot_index),
        has_right_axis=bool(project.right_axes.get(plot_index, False)),
        plot_index=int(plot_index),
        diagnostics=tuple(project.diagnostics.get(plot_index, ())),
    )


def source_aspect_ratio(source: PanelSource) -> float:
    return source.aspect_ratio


__all__ = [
    "CollageProject",
    "duplicate_basenames",
    "load_collage_projects",
    "panel_source_from_plot",
    "project_metrics",
]
