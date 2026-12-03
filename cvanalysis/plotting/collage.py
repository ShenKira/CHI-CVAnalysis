# -*- coding: utf-8 -*-
"""Vector collage/montage rendering for multiple project plots."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import numpy as np
from matplotlib import rcParams
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle
from matplotlib.transforms import Bbox

from cvanalysis.analysis.eis import EISMetrics
from cvanalysis.analysis.fitting import EISFitResult
from cvanalysis.domain.models import Dataset
from cvanalysis.plotting.colors import (
    apply_color_overrides,
    apply_rebuilt_legend_text_overrides,
)
from cvanalysis.plotting.export import render_panel
from cvanalysis.plotting.legend import legend_sources
from cvanalysis.plotting.paper import (
    PAPER_AXIS_LABEL_PAD_PT,
    legend_fits_inside_axes,
    make_panel_legend,
    paper_insertion_scale,
    paper_legend_settings,
    paper_linewidth_factor,
    paper_overrides,
    scale_figure_strokes,
)
from cvanalysis.plotting.spec import PlotSpec
from cvanalysis.plotting.style import PlotStyle


PAGE_EDGE_PAD_MM = 0.6
# A panel number that leaves the nominal page grows the canvas on that side; the
# same edge padding is kept between the number and the new canvas edge.
LABEL_CANVAS_EDGE_PAD_IN = PAGE_EDGE_PAD_MM / 25.4
MIN_GUTTER_MM = 0.8
MIN_PAGE_WIDTH_MM = 50.0
MAX_PAGE_WIDTH_MM = 400.0
MIN_ASPECT_RATIO = 0.1
MAX_ASPECT_RATIO = 10.0
DEFAULT_PAGE_WIDTH_MM = 160.0
DEFAULT_COLUMNS = 2
ASPECT_TOLERANCE_REL = 1e-3
ASPECT_TOLERANCE_ABS = 1e-6
DEFAULT_LABEL_OFFSET_PT = 4.0
MIN_TYPOGRAPHY_SCALE = 0.02
MAX_TYPOGRAPHY_SCALE = 40.0
MIN_USER_TYPOGRAPHY_SCALE = 0.5
MAX_USER_TYPOGRAPHY_SCALE = 2.0
MIN_LABEL_SIZE_PT = 4.0
MAX_LABEL_SIZE_PT = 48.0

# Sized typography and strokes that must zoom with the panel, never stay fixed.
TYPOGRAPHY_FIELDS = (
    "font_size",
    "title_size",
    "label_size",
    "xlabel_size",
    "ylabel_size",
    "tick_size",
    "legend_size",
    "annotation_size",
)
STROKE_FIELDS = (
    "line_width",
    "axes_linewidth",
    "tick_width",
    "tick_length",
    "grid_width",
    "marker_size",
)

NUMBER_STYLES = {
    "1": lambda n: str(n),
    "1.": lambda n: f"{n}.",
    "(1)": lambda n: f"({n})",
    "a": lambda n: _alpha_number(n, upper=False),
    "a.": lambda n: f"{_alpha_number(n, upper=False)}.",
    "(a)": lambda n: f"({_alpha_number(n, upper=False)})",
    "A": lambda n: _alpha_number(n, upper=True),
    "A.": lambda n: f"{_alpha_number(n, upper=True)}.",
    "(A)": lambda n: f"({_alpha_number(n, upper=True)})",
}

LABEL_ANCHORS = {
    "top-left": (0.0, 1.0),
    "top-center": (0.5, 1.0),
    "top-right": (1.0, 1.0),
    "center-left": (0.0, 0.5),
    "center": (0.5, 0.5),
    "center-right": (1.0, 0.5),
    "bottom-left": (0.0, 0.0),
    "bottom-center": (0.5, 0.0),
    "bottom-right": (1.0, 0.0),
}

# Matplotlib legend locations grouped by the box corner that anchors them.  A
# renderer-resolved "best" location is pinned to the nearest one before the
# legend is rebuilt with the compact single-plot geometry, so normalising the
# legend never makes it jump to a different corner.
LEGEND_LOCATION_ANCHORS = {
    "upper right": ((1.0, 1.0), (1.0, 1.0)),
    "upper left": ((0.0, 1.0), (0.0, 1.0)),
    "lower left": ((0.0, 0.0), (0.0, 0.0)),
    "lower right": ((1.0, 0.0), (1.0, 0.0)),
    "right": ((1.0, 0.5), (1.0, 0.5)),
    "center left": ((0.0, 0.5), (0.0, 0.5)),
    "center right": ((1.0, 0.5), (1.0, 0.5)),
    "lower center": ((0.5, 0.0), (0.5, 0.0)),
    "upper center": ((0.5, 1.0), (0.5, 1.0)),
    "center": ((0.5, 0.5), (0.5, 0.5)),
}

# Values stored in the per-panel correction map.
LEGEND_CORRECTION_COLUMNS = "columns"
LEGEND_CORRECTION_ABOVE = "above"
LABEL_PLACEMENT_INSIDE = "inside"
LABEL_PLACEMENT_OUTSIDE_ABOVE = "outside-above"
LABEL_PLACEMENT_OUTSIDE_BELOW = "outside-below"


def _alpha_number(number: int, *, upper: bool) -> str:
    """Excel/Word-like alphabetic numbering: 1=a ... 26=z, 27=aa."""
    if number <= 0:
        return ""
    value = number
    letters: list[str] = []
    while value:
        value, remainder = divmod(value - 1, 26)
        letters.append(chr(ord("A" if upper else "a") + remainder))
    return "".join(reversed(letters))


@dataclass
class PanelSource:
    """Everything required to render one source plot outside its main window tab."""

    file_name: str
    tab_name: str
    dataset: Dataset
    spec: PlotSpec
    style: PlotStyle
    fits: dict[str, EISFitResult] = field(default_factory=dict)
    metrics: dict[str, EISMetrics] = field(default_factory=dict)
    color_config: dict = field(default_factory=dict)
    text_values: dict = field(default_factory=dict)
    source_path: str = ""
    preview_png: bytes = b""
    axes_aspect_ratio: float | None = None
    has_right_axis: bool = False
    plot_index: int = -1
    # Renderer diagnostics already shown when the projects were imported.  They
    # are analysis notes that do not change the drawing, so rebuilding a preview
    # must not report them again.
    diagnostics: tuple[str, ...] = ()

    @property
    def display_name(self) -> str:
        return f"{self.file_name} — {self.tab_name}"

    @property
    def canvas_aspect_ratio(self) -> float:
        width, height = self.style.figure_size
        return float(width) / max(float(height), 1e-9)

    @property
    def aspect_ratio(self) -> float:
        """Preferred aspect ratio: measured axes block, then source canvas."""
        if (
            self.axes_aspect_ratio is not None
            and math.isfinite(self.axes_aspect_ratio)
            and self.axes_aspect_ratio > 0
        ):
            return float(self.axes_aspect_ratio)
        return self.canvas_aspect_ratio


@dataclass
class PanelLabel:
    visible: bool = True
    text: str = ""
    anchor: str = "top-left"
    dx_pt: float = DEFAULT_LABEL_OFFSET_PT
    dy_pt: float = DEFAULT_LABEL_OFFSET_PT
    # Absolute printed size; None follows the panel's annotation size.
    size_pt: float | None = None

    def copy(self) -> "PanelLabel":
        return PanelLabel(
            visible=self.visible,
            text=self.text,
            anchor=self.anchor,
            dx_pt=self.dx_pt,
            dy_pt=self.dy_pt,
            size_pt=self.size_pt,
        )


@dataclass
class MissingPanel:
    """Slot kept for a project/plot a saved layout referenced but cannot use.

    The collage draws a prominent note in that frame instead of silently
    dropping the panel or rendering a wrong plot.  ``entry`` keeps the saved
    layout entry so re-saving the layout keeps the reference intact.
    """

    text: str
    entry: dict[str, Any] = field(default_factory=dict)

    def copy(self) -> "MissingPanel":
        return MissingPanel(self.text, dict(self.entry))


@dataclass
class CollagePanel:
    source: PanelSource | None = None
    label: PanelLabel = field(default_factory=PanelLabel)
    missing: MissingPanel | None = None

    @property
    def is_blank(self) -> bool:
        return self.source is None and self.missing is None

    @property
    def is_placeholder(self) -> bool:
        return self.source is None and self.missing is not None

    @property
    def display_name(self) -> str:
        if self.source is not None:
            return self.source.display_name
        if self.missing is not None:
            return f"缺失占位：{self.missing.text.replace(chr(10), ' ')}"
        return "空白占位"

    def copy(self) -> "CollagePanel":
        return CollagePanel(
            self.source,
            self.label.copy(),
            self.missing.copy() if self.missing is not None else None,
        )


@dataclass
class CollageLayout:
    page_width_mm: float = DEFAULT_PAGE_WIDTH_MM
    width_fraction: float = 1.0
    panel_gap_mm: float = MIN_GUTTER_MM
    sync_typography: bool = True
    force_aspect: bool = False
    aspect_ratio: float | None = None  # target axes-frame width / height, not the cell/canvas ratio
    columns: int = DEFAULT_COLUMNS
    flow: str = "row"  # row: left-to-right then top-to-bottom; column: top-to-bottom then left-to-right
    number_style: str = "1"
    # Multiplier on the printed (paper) target size; independent of page width.
    typography_scale: float = 1.0

    def validate(self) -> list[str]:
        warnings: list[str] = []
        if not math.isfinite(self.page_width_mm) or not MIN_PAGE_WIDTH_MM <= self.page_width_mm <= MAX_PAGE_WIDTH_MM:
            warnings.append("页面宽度须在 50–400 mm 之间")
        if not math.isfinite(self.width_fraction) or not 0.02 <= self.width_fraction <= 1.0:
            warnings.append("拼图总宽占比须在 2%–100% 之间")
        if not math.isfinite(self.panel_gap_mm) or not 0.0 <= self.panel_gap_mm <= 10.0:
            warnings.append("面板间距须在 0–10 mm 之间")
        if self.columns < 1:
            warnings.append("列数至少为 1")
        if not math.isfinite(self.typography_scale) or not MIN_USER_TYPOGRAPHY_SCALE <= self.typography_scale <= MAX_USER_TYPOGRAPHY_SCALE:
            warnings.append(
                f"字号缩放须在 {MIN_USER_TYPOGRAPHY_SCALE:.0%}–{MAX_USER_TYPOGRAPHY_SCALE:.0%} 之间"
            )
        if self.force_aspect:
            if (
                self.aspect_ratio is None
                or not math.isfinite(self.aspect_ratio)
                or not MIN_ASPECT_RATIO <= self.aspect_ratio <= MAX_ASPECT_RATIO
            ):
                warnings.append("强制坐标区宽高比须在 1:10 到 10:1 之间")
        if self.flow not in {"row", "column"}:
            warnings.append("未知的排列方向")
        if self.number_style not in NUMBER_STYLES:
            warnings.append("未知的编号样式")
        return warnings


@dataclass(frozen=True)
class CollageConflict:
    """A saved panel setting that cannot be drawn without overlapping."""

    panel_index: int
    panel_name: str
    kind: str  # "legend" (figure legend leaves the axes frame) or "label"
    message: str


@dataclass
class CollageRenderResult:
    figure: Figure
    warnings: list[str]
    cell_rects: dict[int, Bbox]
    axes_rects: dict[int, Bbox]
    # Settings that would overlap as configured.  Empty when the saved layout
    # can be drawn as-is.  ``auto_corrected`` reports whether the repair pass
    # was applied to produce ``figure``.
    conflicts: list[CollageConflict] = field(default_factory=list)
    auto_corrected: bool = False


def baseline_aspect_ratio(
    panels: list[CollagePanel], baseline_source: PanelSource | None = None
) -> float:
    if baseline_source is not None:
        return baseline_source.aspect_ratio
    for panel in panels:
        if panel.source is not None:
            return panel.source.aspect_ratio
    return 4.0 / 3.0


def aspect_ratio_warnings(
    panels: list[CollagePanel],
    *,
    baseline: float | None = None,
    baseline_source: PanelSource | None = None,
) -> list[str]:
    """Return human-readable warnings for source plots with mismatched aspects."""
    base = (
        baseline
        if baseline is not None
        else baseline_aspect_ratio(panels, baseline_source)
    )
    warnings: list[str] = []
    for panel in panels:
        if panel.source is None:
            continue
        ratio = panel.source.aspect_ratio
        if not math.isclose(
            ratio,
            base,
            rel_tol=ASPECT_TOLERANCE_REL,
            abs_tol=ASPECT_TOLERANCE_ABS,
        ):
            warnings.append(
                f"{panel.source.display_name} 的坐标区宽高比 {ratio:.4f} 与基准 {base:.4f} 不同"
            )
    return warnings


def right_axis_placement_warnings(
    panels: list[CollagePanel],
    layout: CollageLayout,
) -> list[str]:
    """Recommend placing panels with a secondary right axis in the last column."""
    if not panels:
        return []
    columns = max(1, int(layout.columns))
    rows = max(1, math.ceil(len(panels) / columns))
    warnings: list[str] = []
    for index, panel in enumerate(panels):
        if panel.source is None or not panel.source.has_right_axis:
            continue
        _, column = _cell_for_index(index, columns, rows, layout.flow)
        if column != columns - 1:
            warnings.append(
                f"{panel.source.display_name} 含右侧 Y 轴，建议移到最右列，"
                "否则右侧数值/标签可能超出显示框。"
            )
    return warnings


def _safe_style(style: PlotStyle) -> PlotStyle:
    return style.with_overrides(
        {
            "axes_aspect": "auto",
            "tight_layout": False,
            "constrained_layout": False,
            "save_bbox_inches": False,
        }
    )


def _target_typography(style: PlotStyle) -> dict[str, Any]:
    return {
        "font_family": style.font_family,
        "font_size": style.font_size,
        "title_size": style.title_size,
        "label_size": style.label_size,
        "xlabel_size": style.xlabel_size,
        "ylabel_size": style.ylabel_size,
        "tick_size": style.tick_size,
        "legend_size": style.legend_size,
        "annotation_size": style.annotation_size,
        "title_bold": style.title_bold,
        "label_bold": style.label_bold,
        "xlabel_bold": style.xlabel_bold,
        "ylabel_bold": style.ylabel_bold,
        "annotation_bold": style.annotation_bold,
        "line_width": style.line_width,
        "axes_linewidth": style.axes_linewidth,
        "tick_width": style.tick_width,
        "tick_length": style.tick_length,
        "grid_width": style.grid_width,
        "marker_size": style.marker_size,
    }


def _design_style(source: PanelSource) -> PlotStyle:
    """Style as the single-plot preview draws it, including paper compensation."""
    style = source.style
    layout = source.spec.paper_layout or {}
    if layout.get("enabled"):
        try:
            style = style.with_overrides(paper_overrides(layout, style))
        except Exception:
            pass
        # The single-plot view resolves the legend column count from the paper
        # layout; the collage must use the same count or a wide top legend turns
        # into a narrow stack in a different-looking place.
        try:
            _placement, _threshold, columns = paper_legend_settings(
                layout, fraction=float(layout.get("fraction", 0.5))
            )
        except Exception:
            columns = "auto"
        if isinstance(columns, int) and 1 <= columns <= 8:
            style = style.with_overrides({"legend_columns": int(columns)})
    return style


def _print_scale(source: PanelSource | None, design: PlotStyle) -> float:
    """Factor from the source-canvas design to the printed paper target size.

    The collage canvas *is* the final printed figure, so text and strokes must
    be drawn at the size they should have on paper.  ``paper_insertion_scale``
    is exactly the canvas → paper insertion ratio the single-plot flow uses to
    compensate: multiplying the compensated canvas values by it yields the
    journal body size (e.g. 8 pt ticks) at any page width.  Panels without a
    paper layout keep their own point sizes.
    """
    if source is None:
        return 1.0
    layout = source.spec.paper_layout or {}
    if not layout.get("enabled"):
        return 1.0
    try:
        scale = float(paper_insertion_scale(layout, design))
    except Exception:
        return 1.0
    if not math.isfinite(scale) or scale <= 0:
        return 1.0
    return min(MAX_TYPOGRAPHY_SCALE, max(MIN_TYPOGRAPHY_SCALE, scale))


def _print_pad_scale(source: PanelSource | None, design: PlotStyle | None) -> float | None:
    """Print scale for axis-title and tick-label gaps, or None without paper.

    ``None`` means the single-plot flow keeps matplotlib's canvas defaults, so
    the collage must keep them too.  A number means the source plot has a paper
    layout and its padding is expressed in source-canvas points that get scaled
    by ``paper_insertion_scale`` when inserted into the paper.
    """
    if source is None or design is None:
        return None
    layout = source.spec.paper_layout or {}
    if not layout.get("enabled"):
        return None
    return _print_scale(source, design)


def _apply_printed_axis_padding(subfig: Any, scale: float) -> None:
    """Match the single paper plot's printed axis-text gaps.

    ``finish_paper()`` sets the axis-title pad to ``PAPER_AXIS_LABEL_PAD_PT`` on
    the source canvas and leaves matplotlib's default tick pads in place.  A
    single plot is later inserted at ``paper_insertion_scale``, so on paper those
    gaps are ``pad * scale``.  The collage canvas already *is* the printed page,
    therefore it must multiply the source-canvas pads by the same scale;
    otherwise it keeps the (larger) canvas defaults and the axis text looks more
    spread out than in the single plot.
    """
    scale = float(scale)
    if not math.isfinite(scale) or scale <= 0.0:
        return
    label_pad = PAPER_AXIS_LABEL_PAD_PT * scale
    major_pad = float(rcParams["xtick.major.pad"]) * scale
    minor_pad = float(rcParams["xtick.minor.pad"]) * scale
    for ax in subfig.axes:
        ax.xaxis.labelpad = label_pad
        ax.yaxis.labelpad = label_pad
        ax.tick_params(axis="both", which="major", pad=major_pad)
        ax.tick_params(axis="both", which="minor", pad=minor_pad)


def _scale_style(style: PlotStyle, scale: float) -> PlotStyle:
    """Return the style with every sized point value multiplied by ``scale``."""
    if not math.isfinite(scale) or abs(scale - 1.0) < 1e-9:
        return style
    overrides: dict[str, Any] = {}
    for name in (*TYPOGRAPHY_FIELDS, *STROKE_FIELDS):
        value = getattr(style, name, None)
        if value is None:
            continue
        try:
            overrides[name] = float(value) * scale
        except (TypeError, ValueError):
            continue
    return style.with_overrides(overrides)


class _PanelStyles(NamedTuple):
    styles: list[PlotStyle | None]
    linewidth_factors: list[float]
    # Print scale used for axis-title/tick-label gaps; None keeps canvas defaults.
    pad_scales: list[float | None]


def _resolved_styles(
    panels: list[CollagePanel],
    layout: CollageLayout,
    baseline_source: PanelSource | None = None,
) -> _PanelStyles:
    designs: dict[int, PlotStyle] = {
        index: _design_style(panel.source)
        for index, panel in enumerate(panels)
        if panel.source is not None
    }
    baseline_panel_source: PanelSource | None = baseline_source
    if baseline_panel_source is not None:
        baseline_design: PlotStyle | None = _design_style(baseline_panel_source)
        baseline_layout = baseline_panel_source.spec.paper_layout
    elif designs:
        first = min(designs)
        baseline_panel_source = panels[first].source
        baseline_design = designs[first]
        baseline_layout = panels[first].source.spec.paper_layout
    else:
        baseline_design = None
        baseline_layout = None
    target = (
        _target_typography(baseline_design)
        if baseline_design is not None and layout.sync_typography
        else None
    )
    # Printed sizes are absolute; the page width, width fraction and column
    # count only change the canvas geometry, never the point sizes.  The user
    # multiplier is the only way to enlarge/shrink the whole page's typography.
    baseline_scale = (
        _print_scale(baseline_panel_source, baseline_design)
        if baseline_design is not None
        else 1.0
    )
    baseline_pad_scale = (
        _print_pad_scale(baseline_panel_source, baseline_design)
        if baseline_design is not None
        else None
    )
    user_scale = float(layout.typography_scale)
    if not math.isfinite(user_scale):
        user_scale = 1.0
    # One stroke factor for the whole page: the baseline's own paper coefficient
    # (synchronized mode) or each panel's own one.  Applied to widths that already
    # carry the print scale, so lines and text keep the same relative weight.
    if layout.sync_typography and baseline_design is not None and baseline_layout is not None:
        shared_factor = paper_linewidth_factor(baseline_layout, baseline_design)
    else:
        shared_factor = None
    styles: list[PlotStyle | None] = []
    linewidth_factors: list[float] = []
    pad_scales: list[float | None] = []
    for index, panel in enumerate(panels):
        if panel.source is None or index not in designs:
            # Missing-plot placeholders still need the page's typography so their
            # note matches the surrounding panels; blank slots stay unstyled.
            if panel.is_placeholder:
                base = baseline_design if baseline_design is not None else PlotStyle()
                if target is not None:
                    base = base.with_overrides(target)
                styles.append(_safe_style(_scale_style(base, baseline_scale * user_scale)))
                linewidth_factors.append(shared_factor if shared_factor is not None else 1.0)
                pad_scales.append(
                    None if baseline_pad_scale is None else baseline_pad_scale * user_scale
                )
            else:
                styles.append(None)
                linewidth_factors.append(1.0)
                pad_scales.append(None)
            continue
        style = designs[index]
        if target is not None:
            style = style.with_overrides(target)
        scale = (baseline_scale if target is not None else _print_scale(panel.source, designs[index]))
        styles.append(_safe_style(_scale_style(style, scale * user_scale)))
        if shared_factor is not None:
            linewidth_factors.append(shared_factor)
        else:
            linewidth_factors.append(
                paper_linewidth_factor(panel.source.spec.paper_layout, designs[index])
            )
        pad_scale = (
            baseline_pad_scale
            if target is not None
            else _print_pad_scale(panel.source, designs[index])
        )
        # The user multiplier scales the whole typography layer; axis-text gaps
        # follow it like tick lengths so the panel does not look cramped at 150%.
        pad_scales.append(None if pad_scale is None else pad_scale * user_scale)
    return _PanelStyles(styles, linewidth_factors, pad_scales)



def _cell_for_index(index: int, columns: int, rows: int, flow: str) -> tuple[int, int]:
    if flow == "column":
        return index % rows, index // rows
    return index // columns, index % columns


def _draw_panel_labels(
    figure: Figure,
    panels: list[CollagePanel],
    styles: list[PlotStyle | None],
    axes_rects: dict[int, Bbox],
    *,
    number_style: str,
    placements: dict[int, tuple[str, float]] | None = None,
) -> dict[int, Any]:
    """Draw the panel numbers and return the created texts keyed by panel.

    ``placements`` may move a number outside its axes frame when the configured
    inside position would cover a legend or annotation; the second value is the
    measured decoration band (inches) the number must clear.  The layout pass
    has already reserved the matching margin.
    """
    placements = placements or {}
    drawn: dict[int, Any] = {}
    sequence = 0
    for index, panel in enumerate(panels):
        if panel.is_blank:
            continue
        sequence += 1
        if not panel.label.visible or index not in axes_rects:
            continue
        style = styles[index] or next((item for item in styles if item is not None), None)
        if style is None:
            continue
        text = panel.label.text.strip() or NUMBER_STYLES[number_style](sequence)
        anchor = LABEL_ANCHORS.get(panel.label.anchor, LABEL_ANCHORS["top-left"])
        rect = axes_rects[index]
        width_in, height_in = figure.get_size_inches()
        placement, clearance_in = placements.get(index, (LABEL_PLACEMENT_INSIDE, 0.0))
        # Offsets are printed points, exactly like the label size: they must not
        # change with the canvas width.
        dx = panel.label.dx_pt / 72.0 / width_in
        dy = panel.label.dy_pt / 72.0 / height_in
        clearance = max(0.0, float(clearance_in)) / height_in
        x = rect.x0 + rect.width * anchor[0] + dx
        if placement == LABEL_PLACEMENT_OUTSIDE_ABOVE:
            y = rect.y1 + clearance + abs(dy)
            vertical = "bottom"
        elif placement == LABEL_PLACEMENT_OUTSIDE_BELOW:
            y = rect.y0 - clearance - abs(dy)
            vertical = "top"
        else:
            y = rect.y0 + rect.height * anchor[1] - dy
            vertical = "top" if anchor[1] == 1 else "bottom" if anchor[1] == 0 else "center"
        horizontal = "left" if anchor[0] == 0 else "right" if anchor[0] == 1 else "center"
        size = panel.label.size_pt
        if size is None or not math.isfinite(float(size)) or float(size) <= 0:
            size = style.annotation_size
        label = figure.text(
            x,
            y,
            text,
            transform=figure.transFigure,
            ha=horizontal,
            va=vertical,
            fontsize=float(size),
            fontfamily=style.text_font_family(),
            fontweight="bold" if style.annotation_bold else "normal",
            color="black",
            clip_on=False,
        )
        label.set_in_layout(False)
        drawn[index] = label
    return drawn


def _measure_panel_margins(
    figure: Figure,
    panel_subfigures: dict[int, Any],
) -> dict[int, tuple[float, float, float, float]]:
    """Measure per-panel decoration margins in inches (left, right, bottom, top)."""
    renderer = figure.canvas.get_renderer()
    dpi = max(1.0, float(figure.dpi))
    margins: dict[int, tuple[float, float, float, float]] = {}
    for index, subfig in panel_subfigures.items():
        # Absolute 2 pt breathing room: printed points do not zoom with the page.
        padding = 2.0 / 72.0
        if not subfig.axes:
            margins[index] = (0.0, 0.0, 0.0, 0.0)
            continue
        axes_boxes = [ax.get_window_extent(renderer) for ax in subfig.axes]
        tight_boxes = [ax.get_tightbbox(renderer) for ax in subfig.axes]
        for ax in subfig.axes:
            legend = ax.get_legend()
            if legend is not None and legend.get_visible():
                tight_boxes.append(legend.get_window_extent(renderer))
        for legend in getattr(subfig, "legends", ()):
            if legend.get_visible():
                tight_boxes.append(legend.get_window_extent(renderer))
        axes_boxes = [box for box in axes_boxes if box is not None]
        tight_boxes = [box for box in tight_boxes if box is not None]
        if not axes_boxes or not tight_boxes:
            margins[index] = (0.0, 0.0, 0.0, 0.0)
            continue
        axes_box = Bbox.union(axes_boxes)
        tight_box = Bbox.union(tight_boxes)
        margins[index] = (
            max(0.0, (axes_box.x0 - tight_box.x0) / dpi) + padding,
            max(0.0, (tight_box.x1 - axes_box.x1) / dpi) + padding,
            max(0.0, (axes_box.y0 - tight_box.y0) / dpi) + padding,
            max(0.0, (tight_box.y1 - axes_box.y1) / dpi) + padding,
        )
    return margins


MISSING_PANEL_COLOR = "#b3261e"
MISSING_PANEL_FILL = "#fdecea"


def _draw_missing_panel(subfig: Any, text: str, style: PlotStyle) -> None:
    """Turn one panel frame into a prominent "this panel is missing" note."""
    axis = subfig.add_subplot(111)
    axis.set_axis_off()
    axis.add_patch(
        Rectangle(
            (0.0, 0.0),
            1.0,
            1.0,
            transform=axis.transAxes,
            facecolor=MISSING_PANEL_FILL,
            edgecolor=MISSING_PANEL_COLOR,
            linewidth=max(0.6, float(style.axes_linewidth) * 1.4),
            linestyle=(0, (4.0, 2.5)),
            zorder=1,
            clip_on=False,
        )
    )
    axis.text(
        0.5,
        0.5,
        text,
        transform=axis.transAxes,
        ha="center",
        va="center",
        color=MISSING_PANEL_COLOR,
        fontsize=max(1.0, float(style.annotation_size) * 1.15),
        fontfamily=style.text_font_family(),
        fontweight="bold",
        linespacing=1.4,
        wrap=False,
        zorder=2,
        clip_on=False,
    )


def _render_panels(
    figure: Figure,
    panels: list[CollagePanel],
    resolved: _PanelStyles,
    panel_subfigures: dict[int, Any],
    *,
    legend_corrections: dict[int, tuple[str, int | None]] | None = None,
) -> list[str]:
    warnings: list[str] = []
    styles = resolved.styles
    corrections = legend_corrections or {}
    try:
        renderer = figure.canvas.get_renderer()
    except Exception:
        renderer = None
    for index, panel in enumerate(panels):
        subfig = panel_subfigures.get(index)
        if panel.source is None:
            if panel.missing is not None and subfig is not None:
                style = styles[index]
                if style is not None:
                    _draw_missing_panel(subfig, panel.missing.text, style)
                message = f"面板 {index + 1} 缺失：{panel.missing.text.replace(chr(10), ' ')}"
                if message not in warnings:
                    warnings.append(message)
            continue
        style = styles[index]
        if style is None or subfig is None:
            continue
        source = panel.source
        # Diagnostics already reported when the projects were imported do not
        # change the drawing; keep them out of every preview rebuild.
        import_diagnostics = {
            f"{source.display_name}：{message}" for message in source.diagnostics
        }
        rendered_ok = True
        try:
            panel_warnings = render_panel(
                subfig,
                source.dataset,
                source.spec,
                style,
                color_config=source.color_config,
                fits=source.fits,
                metrics=source.metrics,
                text_values=source.text_values,
            )
        except Exception as exc:  # noqa: BLE001 - keep other panels renderable
            panel_warnings = [f"{source.display_name} 渲染失败：{exc}"]
            rendered_ok = False
            subfig.clear()
            _draw_missing_panel(
                subfig,
                f"渲染失败\n{source.file_name} — {source.tab_name}",
                style,
            )
        for message in panel_warnings:
            prefixed = f"{source.display_name}：{message}"
            if prefixed in import_diagnostics:
                continue
            if prefixed not in warnings:
                warnings.append(prefixed)
        if not rendered_ok:
            continue
        _apply_panel_style(
            subfig,
            style,
            spec=source.spec,
            renderer=renderer,
            correction=corrections.get(index),
            pad_scale=resolved.pad_scales[index],
        )
        factor = resolved.linewidth_factors[index]
        if factor != 1.0:
            try:
                scale_figure_strokes(subfig, factor)
            except Exception:
                pass
    return warnings


def _create_probe_page(
    panels: list[CollagePanel],
    resolved: _PanelStyles,
    layout: CollageLayout,
    target_ratio: float,
    dpi: int,
) -> tuple[Figure, dict[int, tuple[float, float, float, float]], list[str]]:
    """Render a provisional page used only to measure per-panel decorations."""
    width_in = layout.page_width_mm * layout.width_fraction / 25.4
    columns = max(1, int(layout.columns))
    rows = max(1, math.ceil(len(panels) / columns))
    gap_in = max(0.0, layout.panel_gap_mm) / 25.4
    usable = width_in - (columns - 1) * gap_in
    if usable <= 0:
        raise ValueError("拼图页面宽度不足以容纳当前列数")
    cell_width = usable / columns
    cell_height = cell_width / target_ratio
    height_in = rows * cell_height + (rows - 1) * gap_in
    figure = Figure(figsize=(width_in, height_in), dpi=max(50, int(dpi)))
    figure.set_facecolor("white")
    FigureCanvasAgg(figure)
    grid = np.asarray(
        figure.subfigures(
            rows,
            columns,
            wspace=gap_in / cell_width,
            hspace=gap_in / cell_height,
        )
    ).reshape(rows, columns)
    panel_subfigures: dict[int, Any] = {}
    for index in range(len(panels)):
        row, column = _cell_for_index(index, columns, rows, layout.flow)
        subfig = grid[row, column]
        subfig.set_facecolor("white")
        subfig.subplots_adjust(left=0.08, right=0.99, bottom=0.08, top=0.98)
        panel_subfigures[index] = subfig
    warnings = _render_panels(figure, panels, resolved, panel_subfigures)
    _place_probe_legends(figure, panel_subfigures)
    margins = _measure_panel_margins(figure, panel_subfigures)
    return figure, margins, warnings


def _place_probe_legends(figure: Figure, panel_subfigures: dict[int, Any]) -> None:
    """Resolve legend placement on the probe page without rasterizing the data.

    The probe page exists only to measure text and legend margins.  Legend
    "best" placement is decided while the legend draws, so drawing just the
    legends is enough; drawing the whole page also rasterizes every data line
    and dominates the cost for projects with many cycles.
    """
    try:
        renderer = figure.canvas.get_renderer()
        for subfig in panel_subfigures.values():
            legends = [ax.get_legend() for ax in subfig.axes]
            legends.extend(getattr(subfig, "legends", ()))
            for legend in legends:
                if legend is not None and legend.get_visible():
                    legend.draw(renderer)
    except Exception:
        # A legend that cannot lay itself out must not produce bogus margins.
        figure.canvas.draw()


def _build_spaced_page(
    panels: list[CollagePanel],
    resolved: _PanelStyles,
    layout: CollageLayout,
    margins: dict[int, tuple[float, float, float, float]],
    target_ratio: float,
    dpi: int,
    *,
    legend_corrections: dict[int, tuple[str, int | None]] | None = None,
    label_placements: dict[int, tuple[str, float]] | None = None,
    outer_extra: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0),
) -> tuple[Figure, list[str], dict[int, Bbox], dict[int, Bbox], dict[int, Any]]:
    """Place axes frames on a uniform grid with per-column/row gutters.

    The axes frames themselves have exactly the target width/height. Labels
    and legends occupy the spacer rows/columns around them, so adjacent
    panels do not reserve the union of both sides twice.

    ``outer_extra`` adds canvas space outside the nominal page without touching
    the page width the frames are computed from.  A panel number moved past the
    page edge is contained by growing only that side; frame size and all printed
    point sizes stay exactly as they are when every number starts inside.
    """
    extra_left, extra_right, extra_bottom, extra_top = (
        max(0.0, float(value)) for value in outer_extra
    )
    columns = max(1, int(layout.columns))
    rows = max(1, math.ceil(len(panels) / columns))
    page_width = layout.page_width_mm * layout.width_fraction / 25.4
    column_left = [0.0] * columns
    column_right = [0.0] * columns
    row_bottom = [0.0] * rows
    row_top = [0.0] * rows
    for index, panel in enumerate(panels):
        row, column = _cell_for_index(index, columns, rows, layout.flow)
        left, right, bottom, top = margins.get(index, (0.0, 0.0, 0.0, 0.0))
        column_left[column] = max(column_left[column], left)
        column_right[column] = max(column_right[column], right)
        row_bottom[row] = max(row_bottom[row], bottom)
        row_top[row] = max(row_top[row], top)
    edge = PAGE_EDGE_PAD_MM / 25.4
    gutter = max(0.0, layout.panel_gap_mm) / 25.4
    # Nominal page margins: these decide the axes frame width.
    outer_left = column_left[0] + edge
    outer_right = column_right[-1] + edge
    column_gutters = [
        column_right[index] + column_left[index + 1] + gutter
        for index in range(columns - 1)
    ]
    frame_width = (
        page_width - outer_left - outer_right - sum(column_gutters)
    ) / columns
    if frame_width <= 0.1:
        raise ValueError("面板文字/图例占用过宽，无法形成拼图坐标区")
    frame_height = frame_width / target_ratio
    outer_top = row_top[0] + edge
    outer_bottom = row_bottom[-1] + edge
    row_gutters = [
        row_bottom[index] + row_top[index + 1] + gutter
        for index in range(rows - 1)
    ]
    height = outer_top + rows * frame_height + sum(row_gutters) + outer_bottom
    # The extra canvas sits outside the nominal page; every ratio still sums to
    # the final figure size so the GridSpec keeps the axes frames undistorted.
    figure_width = page_width + extra_left + extra_right
    figure_height = height + extra_bottom + extra_top
    column_ratios: list[float] = [max(1e-6, outer_left + extra_left)]
    for index in range(columns):
        column_ratios.append(max(1e-6, frame_width))
        if index < columns - 1:
            column_ratios.append(max(1e-6, column_gutters[index]))
    column_ratios.append(max(1e-6, outer_right + extra_right))
    row_ratios: list[float] = [max(1e-6, outer_top + extra_top)]
    for index in range(rows):
        row_ratios.append(max(1e-6, frame_height))
        if index < rows - 1:
            row_ratios.append(max(1e-6, row_gutters[index]))
    row_ratios.append(max(1e-6, outer_bottom + extra_bottom))
    figure = Figure(figsize=(figure_width, figure_height), dpi=max(50, int(dpi)))
    figure.set_facecolor("white")
    FigureCanvasAgg(figure)
    grid = figure.add_gridspec(
        len(row_ratios),
        len(column_ratios),
        left=0.0,
        right=1.0,
        bottom=0.0,
        top=1.0,
        width_ratios=column_ratios,
        height_ratios=row_ratios,
    )
    panel_subfigures: dict[int, Any] = {}
    for index in range(len(panels)):
        row, column = _cell_for_index(index, columns, rows, layout.flow)
        subfig = figure.add_subfigure(grid[2 * row + 1, 2 * column + 1])
        subfig.set_facecolor("white")
        subfig.subplots_adjust(left=0.0, right=1.0, bottom=0.0, top=1.0)
        panel_subfigures[index] = subfig
    warnings = _render_panels(
        figure,
        panels,
        resolved,
        panel_subfigures,
        legend_corrections=legend_corrections,
    )
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    cell_rects: dict[int, Bbox] = {}
    axes_rects: dict[int, Bbox] = {}
    for index, subfig in panel_subfigures.items():
        coords = figure.transFigure.inverted().transform(subfig.bbox.get_points())
        cell_rects[index] = Bbox.from_extents(
            float(coords[:, 0].min()),
            float(coords[:, 1].min()),
            float(coords[:, 0].max()),
            float(coords[:, 1].max()),
        )
        if subfig.axes:
            boxes = [ax.get_window_extent(renderer) for ax in subfig.axes]
            if boxes:
                display_union = Bbox.union(boxes)
                coords = figure.transFigure.inverted().transform(display_union.get_points())
                axes_rects[index] = Bbox.from_extents(
                    float(coords[:, 0].min()),
                    float(coords[:, 1].min()),
                    float(coords[:, 0].max()),
                    float(coords[:, 1].max()),
                )
    label_texts = _draw_panel_labels(
        figure,
        panels,
        resolved.styles,
        axes_rects,
        number_style=layout.number_style,
        placements=label_placements,
    )
    figure.canvas.draw()
    return figure, warnings, cell_rects, axes_rects, label_texts


def _label_canvas_overflow(
    figure: Figure,
    label_texts: dict[int, Any],
) -> tuple[float, float, float, float]:
    """Canvas growth in inches (left, right, bottom, top) for panel numbers.

    Panel numbers use absolute printed-point offsets, so a number may be moved
    past the page edge.  In that case the canvas grows by exactly the overflow
    on that side instead of shrinking the plot or the type.  The measurement is
    repeated from the current label positions on every build, so the behaviour
    is adaptive and reversible: moving the number back inside restores the
    original canvas.
    """
    try:
        renderer = figure.canvas.get_renderer()
    except Exception:
        return (0.0, 0.0, 0.0, 0.0)
    dpi = max(1.0, float(figure.dpi))
    figure_box = figure.bbox
    left = right = bottom = top = 0.0
    for label in label_texts.values():
        try:
            label.draw(renderer)
            box = label.get_window_extent(renderer)
        except Exception:
            continue
        if box is None:
            continue
        left = max(left, figure_box.x0 - box.x0)
        right = max(right, box.x1 - figure_box.x1)
        bottom = max(bottom, figure_box.y0 - box.y0)
        top = max(top, box.y1 - figure_box.y1)

    def grow(overflow_px: float) -> float:
        if overflow_px <= 1e-6:
            return 0.0
        return overflow_px / dpi + LABEL_CANVAS_EDGE_PAD_IN

    return (grow(left), grow(right), grow(bottom), grow(top))




def _boxes_overlap(first: Bbox, second: Bbox) -> bool:
    return not (
        first.x1 <= second.x0
        or second.x1 <= first.x0
        or first.y1 <= second.y0
        or second.y1 <= first.y0
    )


def _merge_margin(
    existing: tuple[float, float, float, float] | None,
    extra: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    if existing is None:
        return tuple(float(value) for value in extra)  # type: ignore[return-value]
    return tuple(max(float(a), float(b)) for a, b in zip(existing, extra))  # type: ignore[return-value]


def _merge_layout_margins(
    margins: dict[int, tuple[float, float, float, float]],
    extra: dict[int, tuple[float, float, float, float]],
) -> dict[int, tuple[float, float, float, float]]:
    merged = dict(margins)
    for index, margin in extra.items():
        merged[index] = _merge_margin(merged.get(index), margin)
    return merged


def _legend_column_count(style: PlotStyle, label_count: int) -> int:
    try:
        requested = int(style.legend_columns)
    except (TypeError, ValueError):
        requested = 1
    return max(1, min(requested, max(1, label_count)))


def _resolve_legend_location(legend, ax, renderer) -> str:
    """Pin matplotlib's resolved ``best`` location to an explicit corner.

    Rebuilding a legend with a different geometry can otherwise make ``best``
    jump to another corner.  Keeping the corner the renderer already chose makes
    the collage change only the legend's padding, not its position.
    """
    try:
        legend.draw(renderer)
        box = legend.get_window_extent(renderer)
        axes_box = ax.get_window_extent(renderer)
    except Exception:
        return "best"
    best_location = "upper right"
    best_distance = math.inf
    for location, (legend_fraction, axes_fraction) in LEGEND_LOCATION_ANCHORS.items():
        legend_x = box.x0 + legend_fraction[0] * box.width
        legend_y = box.y0 + legend_fraction[1] * box.height
        axes_x = axes_box.x0 + axes_fraction[0] * axes_box.width
        axes_y = axes_box.y0 + axes_fraction[1] * axes_box.height
        distance = math.hypot(legend_x - axes_x, legend_y - axes_y)
        if distance < best_distance:
            best_location, best_distance = location, distance
    return best_location


def _legend_above_anchor(ax, renderer) -> float:
    """Axes-fraction Y that places a legend above the panel's top decorations.

    A title or annotation may already occupy the band just above the frame; the
    legend must clear it, and the reserved top margin then covers both.
    """
    try:
        axes_box = ax.get_window_extent(renderer)
        top_decoration = max(0.0, ax.get_tightbbox(renderer).y1 - axes_box.y1)
        gap = renderer.points_to_pixels(1.0)
        return 1.0 + (top_decoration + gap) / max(axes_box.height, 1e-9)
    except Exception:
        return 1.01


def _repair_legend_overflow(
    ax,
    legend,
    style: PlotStyle,
    renderer,
) -> tuple[tuple[str, int | None] | None, Bbox]:
    """Find the least invasive way to keep an oversized legend readable.

    Tries fewer columns first (no layout change), then places the legend just
    above the axes frame where the probe pass can reserve a real margin.
    Returns the chosen correction and the legend box that will be drawn.
    """
    handles, labels = legend_sources(ax, legend)
    if not handles or not labels:
        return None, legend.get_window_extent(renderer)
    location = style.legend_location
    if location == "best":
        location = _resolve_legend_location(legend, ax, renderer)
    if location not in LEGEND_LOCATION_ANCHORS:
        location = "upper right"
    current = _legend_column_count(style, len(labels))

    def probe_candidate(ncols: int, loc: str, anchor=None):
        # ``Axes.legend`` registers the new legend as the axes legend; put the
        # real one back afterwards so measuring a candidate never hides it.
        candidate = make_panel_legend(
            ax.figure,
            handles,
            labels,
            style,
            ncols=ncols,
            axis=ax,
            loc=loc,
            anchor=anchor,
        )
        try:
            candidate.draw(renderer)
            box = candidate.get_window_extent(renderer)
            fits = legend_fits_inside_axes(candidate, ax, renderer)
        finally:
            candidate.remove()
            try:
                ax.legend_ = legend
            except Exception:
                pass
        return box, fits

    for ncols in range(max(1, current - 1), 0, -1):
        box, fits = probe_candidate(ncols, location)
        if fits:
            return (LEGEND_CORRECTION_COLUMNS, ncols), box
    # Above the frame, past whatever already occupies that band (e.g. a title),
    # so the reserve we ask for is real and nothing is covered.
    anchor_y = _legend_above_anchor(ax, renderer)
    box, _fits = probe_candidate(current, "lower center", (0.5, anchor_y))
    return (LEGEND_CORRECTION_ABOVE, None), box


def _audit_decorations(
    figure: Figure,
    panels: list[CollagePanel],
    resolved: _PanelStyles,
    axes_rects: dict[int, Bbox],
    label_texts: dict[int, Any],
    *,
    ignore_legends: set[int] | None = None,
    ignore_labels: set[int] | None = None,
) -> tuple[
    list[CollageConflict],
    dict[int, tuple[str, int | None]],
    dict[int, tuple[str, float]],
    dict[int, tuple[float, float, float, float]],
]:
    """Measure the finished page and report settings that overlap.

    Returns the conflicts, the repairs that would resolve them, the label
    placements to use and the extra margins those repairs require.  The current
    figure is never modified: candidate legends are created temporarily and
    removed again so the caller can either keep the original drawing
    (``auto_correct`` off) or rebuild with the repairs.
    """
    conflicts: list[CollageConflict] = []
    legend_corrections: dict[int, tuple[str, int | None]] = {}
    label_placements: dict[int, tuple[str, float]] = {}
    extra_margins: dict[int, tuple[float, float, float, float]] = {}
    ignore_legends = ignore_legends or set()
    ignore_labels = ignore_labels or set()
    try:
        renderer = figure.canvas.get_renderer()
    except Exception:
        return conflicts, legend_corrections, label_placements, extra_margins
    dpi = max(1.0, float(figure.dpi))
    subfigures = list(getattr(figure, "subfigs", ()))
    for index, panel in enumerate(panels):
        source = panel.source
        if source is None or index not in axes_rects or index >= len(subfigures):
            continue
        style = resolved.styles[index]
        if style is None:
            continue
        subfig = subfigures[index]
        axes = [ax for ax in subfig.axes if getattr(ax, "axison", True)]
        if not axes:
            continue
        top_clearance = 0.0
        bottom_clearance = 0.0
        try:
            axes_union = Bbox.union([ax.get_window_extent(renderer) for ax in axes])
            tight_boxes = [
                box
                for box in (ax.get_tightbbox(renderer) for ax in axes)
                if box is not None
            ]
            if tight_boxes:
                tight_union = Bbox.union(tight_boxes)
                top_clearance = max(0.0, (tight_union.y1 - axes_union.y1) / dpi)
                bottom_clearance = max(0.0, (axes_union.y0 - tight_union.y0) / dpi)
        except Exception:
            pass
        legend_boxes: list[Bbox] = []
        above_legend = False
        if index not in ignore_legends:
            for ax in axes:
                legend = ax.get_legend()
                if legend is None or not legend.get_visible():
                    continue
                try:
                    legend.draw(renderer)
                except Exception:
                    pass
                box = legend.get_window_extent(renderer)
                if not legend_fits_inside_axes(legend, ax, renderer):
                    try:
                        action, repaired_box = _repair_legend_overflow(ax, legend, style, renderer)
                    except Exception:
                        action, repaired_box = None, box
                    if action is not None:
                        legend_corrections[index] = action
                        box = repaired_box
                        if action[0] == LEGEND_CORRECTION_ABOVE:
                            above_legend = True
                            try:
                                axes_box = ax.get_window_extent(renderer)
                                extra_top = max(0.0, (box.y1 - axes_box.y1) / dpi)
                                extra_left = max(0.0, (axes_box.x0 - box.x0) / dpi)
                                extra_right = max(0.0, (box.x1 - axes_box.x1) / dpi)
                            except Exception:
                                extra_top = box.height / dpi
                                extra_left = extra_right = 0.0
                            extra_top += 1.0 / 72.0
                            extra_margins[index] = _merge_margin(
                                extra_margins.get(index),
                                (extra_left, extra_right, 0.0, extra_top),
                            )
                    conflicts.append(
                        CollageConflict(
                            panel_index=index,
                            panel_name=source.display_name,
                            kind="legend",
                            message=(
                                f"{source.display_name}：图例超出坐标框"
                                f"（{box.width / dpi * 25.4:.1f} × {box.height / dpi * 25.4:.1f} mm）"
                            ),
                        )
                    )
                legend_boxes.append(box)
        else:
            for ax in axes:
                legend = ax.get_legend()
                if legend is not None and legend.get_visible():
                    try:
                        legend.draw(renderer)
                    except Exception:
                        pass
                    legend_boxes.append(legend.get_window_extent(renderer))
        label = label_texts.get(index)
        if label is None or index in ignore_labels:
            continue
        try:
            label.draw(renderer)
        except Exception:
            continue
        label_box = label.get_window_extent(renderer)
        obstacles = list(legend_boxes)
        for ax in axes:
            try:
                if ax.get_title():
                    obstacles.append(ax.title.get_window_extent(renderer))
            except Exception:
                pass
            for artist in ax.texts:
                try:
                    if not artist.get_visible() or not str(artist.get_text()).strip():
                        continue
                    artist.draw(renderer)
                    obstacles.append(artist.get_window_extent(renderer))
                except Exception:
                    continue
        if not any(_boxes_overlap(label_box, obstacle) for obstacle in obstacles):
            continue
        if above_legend:
            placement = LABEL_PLACEMENT_OUTSIDE_BELOW
            clearance = bottom_clearance
        else:
            placement = LABEL_PLACEMENT_OUTSIDE_ABOVE
            clearance = top_clearance
        label_placements[index] = (placement, clearance)
        height_in = max(0.0, label_box.height / dpi)
        gap = abs(float(panel.label.dy_pt)) / 72.0
        if gap <= 0:
            gap = DEFAULT_LABEL_OFFSET_PT / 72.0
        extent = gap + clearance + height_in + 0.5 / 72.0
        # A long custom number can stick out sideways when it moves outside;
        # reserve that horizontal space as well so it never leaves the canvas.
        try:
            axes_union = Bbox.union([ax.get_window_extent(renderer) for ax in axes])
            extra_left = max(0.0, (axes_union.x0 - label_box.x0) / dpi)
            extra_right = max(0.0, (label_box.x1 - axes_union.x1) / dpi)
        except Exception:
            extra_left = extra_right = 0.0
        if placement == LABEL_PLACEMENT_OUTSIDE_ABOVE:
            extra = (extra_left, extra_right, 0.0, extent)
        else:
            extra = (extra_left, extra_right, extent, 0.0)
        extra_margins[index] = _merge_margin(extra_margins.get(index), extra)
        conflicts.append(
            CollageConflict(
                panel_index=index,
                panel_name=source.display_name,
                kind="label",
                message=(
                    f"{source.display_name}：编号“{label.get_text()}”与"
                    f"{'图例' if legend_boxes else '轴内文字'}重叠"
                ),
            )
        )
    return conflicts, legend_corrections, label_placements, extra_margins


def _reapply_legend_colors(subfig, spec: PlotSpec | None) -> None:
    """Recolor artists after rebuilding a legend, matching ``render_plot``."""
    if spec is None:
        return
    options = getattr(spec, "analysis_options", None) or {}
    overrides = options.get("color_overrides")
    by_role = options.get("color_overrides_by_role")
    if not overrides and not by_role:
        return
    try:
        apply_color_overrides(subfig, overrides, by_role)
        if by_role:
            apply_rebuilt_legend_text_overrides(subfig, overrides, by_role)
    except Exception:
        pass


def _rebuild_axes_legends(
    subfig,
    style: PlotStyle,
    spec: PlotSpec | None,
    renderer,
    *,
    correction: tuple[str, int | None] | None = None,
) -> None:
    """Recreate axes legends with the compact single-plot geometry.

    ``render_panel`` stops before the final layout pass, so renderer-created
    legends keep matplotlib's default padding and handle sizes.  Rebuilding them
    through ``make_panel_legend`` makes a collage panel look like the same plot
    drawn on its own (same frame/font/padding) and lets the repair pass apply a
    corrected column count or an above-frame placement.
    """
    rebuilt = False
    for ax in subfig.axes:
        legend = ax.get_legend()
        if legend is None or not legend.get_visible():
            continue
        try:
            location = style.legend_location
            if location == "best":
                location = _resolve_legend_location(legend, ax, renderer)
            handles, labels = legend_sources(ax, legend)
            if not handles or not labels:
                continue
            ncols = _legend_column_count(style, len(labels))
            anchor = None
            if correction is not None:
                action, value = correction
                if action == LEGEND_CORRECTION_COLUMNS and value:
                    ncols = max(1, min(int(value), len(labels)))
                elif action == LEGEND_CORRECTION_ABOVE:
                    location = "lower center"
                    anchor = (0.5, _legend_above_anchor(ax, renderer))
            legend.remove()
            make_panel_legend(
                ax.figure,
                handles,
                labels,
                style,
                ncols=ncols,
                axis=ax,
                loc=location,
                anchor=anchor,
            )
            rebuilt = True
        except Exception:
            # One unusual legend must not fail the whole panel; it keeps the
            # renderer-created legend styling applied by _restyle_legends.
            continue
    if rebuilt:
        _reapply_legend_colors(subfig, spec)


def build_collage_figure(
    panels: list[CollagePanel],
    layout: CollageLayout,
    *,
    dpi: int = 100,
    baseline_source: PanelSource | None = None,
    auto_correct: bool = False,
) -> CollageRenderResult:
    """Build one vector Matplotlib page with equally sized axes frames.

    ``auto_correct`` keeps the saved panel settings intact (false) or repairs
    the conflicts found by the measurement pass (true): fewer legend columns,
    a legend moved above its frame, and a panel number moved outside the frame.
    The margins reserved for those repairs keep every axes frame identical.

    When a panel number is positioned past the page edge, the canvas grows on
    that side just enough to contain it.  The growth is measured from the
    current label positions and is not persisted, so the page adapts and returns
    to its original size when the number moves back inside.
    """
    if not panels:
        raise ValueError("拼图至少需要一个面板")
    validation = layout.validate()
    if validation:
        raise ValueError("；".join(validation))
    target_ratio = (
        layout.aspect_ratio
        if layout.force_aspect
        else baseline_aspect_ratio(panels, baseline_source)
    )
    if target_ratio is None or not math.isfinite(float(target_ratio)) or float(target_ratio) <= 0:
        raise ValueError("拼图坐标区宽高比无效")
    target_ratio = float(target_ratio)
    resolved = _resolved_styles(panels, layout, baseline_source)
    _, margins, probe_warnings = _create_probe_page(
        panels,
        resolved,
        layout,
        target_ratio,
        dpi,
    )
    figure, warnings, cell_rects, axes_rects, label_texts = _build_spaced_page(
        panels,
        resolved,
        layout,
        margins,
        target_ratio,
        dpi,
    )
    conflicts, legend_corrections, label_placements, extra_margins = _audit_decorations(
        figure, panels, resolved, axes_rects, label_texts
    )
    auto_corrected = False
    page_margins = margins
    applied_legend_corrections: dict[int, tuple[str, int | None]] | None = None
    applied_label_placements: dict[int, tuple[str, float]] | None = None
    if auto_correct and conflicts and (legend_corrections or label_placements):
        page_margins = _merge_layout_margins(margins, extra_margins)
        applied_legend_corrections = legend_corrections
        applied_label_placements = label_placements
        figure, corrected_warnings, cell_rects, axes_rects, label_texts = _build_spaced_page(
            panels,
            resolved,
            layout,
            page_margins,
            target_ratio,
            dpi,
            legend_corrections=applied_legend_corrections,
            label_placements=applied_label_placements,
        )
        warnings = list(dict.fromkeys([*warnings, *corrected_warnings]))
        auto_corrected = True
        remaining, _, _, _ = _audit_decorations(
            figure,
            panels,
            resolved,
            axes_rects,
            label_texts,
            ignore_legends=set(legend_corrections),
            ignore_labels=set(label_placements),
        )
        for conflict in remaining:
            message = f"{conflict.message}（自动更正后仍有重叠）"
            if message not in warnings:
                warnings.append(message)
    # Numbers are placed last with printed-point offsets, so one may stick out
    # past the page edge.  Growing only that side of the canvas keeps the number
    # visible without touching the layout that decided the point sizes: frames,
    # fonts and line widths were already final before this pass and are measured
    # against the nominal page.  Nothing about the growth is stored, so moving
    # the number back inside the page restores the original canvas size.
    canvas_extra = _label_canvas_overflow(figure, label_texts)
    if any(extra > 0.0 for extra in canvas_extra):
        figure, overflow_warnings, cell_rects, axes_rects, label_texts = _build_spaced_page(
            panels,
            resolved,
            layout,
            page_margins,
            target_ratio,
            dpi,
            legend_corrections=applied_legend_corrections,
            label_placements=applied_label_placements,
            outer_extra=canvas_extra,
        )
        warnings = list(dict.fromkeys([*warnings, *overflow_warnings]))
    figure.canvas.draw()
    return CollageRenderResult(
        figure=figure,
        warnings=list(dict.fromkeys([*probe_warnings, *warnings])),
        cell_rects=cell_rects,
        axes_rects=axes_rects,
        conflicts=conflicts,
        auto_corrected=auto_corrected,
    )


def _restyle_legends(subfig, style: PlotStyle) -> None:
    """Re-apply the panel style to every legend the renderer created.

    Most renderers pass the legend kwargs themselves, but a renderer that calls
    ``ax.legend(...)`` with defaults would otherwise leave matplotlib's default
    frame/font in the collage, which the single-plot path hides by rebuilding
    the legend during the final paper layout.
    """
    legends = [legend for legend in getattr(subfig, "legends", ()) if legend is not None]
    for ax in subfig.axes:
        legend = ax.get_legend()
        if legend is not None:
            legends.append(legend)
    for legend in legends:
        try:
            style.style_legend(legend)
        except Exception:
            continue


def _apply_panel_style(
    subfig,
    style: PlotStyle,
    *,
    spec: PlotSpec | None = None,
    renderer=None,
    correction: tuple[str, int | None] | None = None,
    pad_scale: float | None = None,
) -> None:
    try:
        style.apply(subfig)
    except Exception:
        try:
            subfig.set_facecolor(style.figure_facecolor)
        except Exception:
            pass
        for ax in subfig.axes:
            style.apply_axes(ax)
    if pad_scale is not None:
        _apply_printed_axis_padding(subfig, pad_scale)
    if renderer is not None:
        _rebuild_axes_legends(
            subfig,
            style,
            spec,
            renderer,
            correction=correction,
        )
    _restyle_legends(subfig, style)


__all__ = [
    "ASPECT_TOLERANCE_ABS",
    "ASPECT_TOLERANCE_REL",
    "CollageConflict",
    "CollageLayout",
    "CollagePanel",
    "CollageRenderResult",
    "DEFAULT_LABEL_OFFSET_PT",
    "LABEL_ANCHORS",
    "LABEL_CANVAS_EDGE_PAD_IN",
    "MAX_ASPECT_RATIO",
    "MAX_LABEL_SIZE_PT",
    "MAX_USER_TYPOGRAPHY_SCALE",
    "MIN_ASPECT_RATIO",
    "MIN_LABEL_SIZE_PT",
    "MIN_USER_TYPOGRAPHY_SCALE",
    "MissingPanel",
    "NUMBER_STYLES",
    "PanelLabel",
    "PanelSource",
    "aspect_ratio_warnings",
    "baseline_aspect_ratio",
    "build_collage_figure",
    "right_axis_placement_warnings",
]
