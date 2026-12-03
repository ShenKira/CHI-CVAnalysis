# -*- coding: utf-8 -*-
"""Persist and restore multi-project collage layouts (``.cvlayout``).

A layout file records **references** only: which ``.cvproj`` files a collage
used, which plot of each project filled each panel, the panel order (including
blank slots), the numbering/label settings and the page layout parameters.
It never embeds dataset values, never modifies the projects, and is never
written into a ``.cvproj``.

Missing or edited references must not discard the layout: every recorded
panel keeps its slot.  A panel whose project file or plot can no longer be
found becomes a ``MissingPanel`` so the collage shows a prominent note in that
frame instead of dropping it.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from cvanalysis.plotting.collage import (
    DEFAULT_COLUMNS,
    DEFAULT_LABEL_OFFSET_PT,
    DEFAULT_PAGE_WIDTH_MM,
    LABEL_ANCHORS,
    MAX_ASPECT_RATIO,
    MAX_LABEL_SIZE_PT,
    MAX_PAGE_WIDTH_MM,
    MAX_USER_TYPOGRAPHY_SCALE,
    MIN_ASPECT_RATIO,
    MIN_GUTTER_MM,
    MIN_LABEL_SIZE_PT,
    MIN_PAGE_WIDTH_MM,
    MIN_USER_TYPOGRAPHY_SCALE,
    CollageLayout,
    CollagePanel,
    MissingPanel,
    PanelLabel,
)
from cvanalysis.services.collage_service import CollageProject, panel_source_from_plot

COLLAGE_LAYOUT_FORMAT = "cvanalysis-collage"
COLLAGE_LAYOUT_VERSION = 1
COLLAGE_LAYOUT_SUFFIX = ".cvlayout"
MAX_LAYOUT_PANELS = 64
HASH_CHUNK_SIZE = 1 << 20

MISSING_FILE_TEXT = "项目文件缺失\n{name}"
MISSING_PLOT_TEXT = "标签页缺失\n{name}\n「{tab}」"
MISSING_PROJECT_TEXT = "项目未加载\n{name}"
FAILED_PROJECT_TEXT = "项目加载失败\n{name}"
BROKEN_ENTRY_TEXT = "排版条目损坏\n{name}"


# ---------------------------------------------------------------------------
# small helpers


def _text(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _number(value: Any, default: float, *, minimum: float, maximum: float | None = None) -> float:
    """Coerce to a finite float inside bounds, else return ``default``."""
    number, _invalid = _bounded_float(value, default, minimum=minimum, maximum=maximum)
    return number


def _bounded_float(
    value: Any, default: float, *, minimum: float, maximum: float | None = None
) -> tuple[float, bool]:
    """Return ``(number, invalid)``; ``invalid`` means a value was present but unusable."""
    if value is None:
        return default, False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default, True
    if not math.isfinite(number):
        return default, True
    if number < minimum or (maximum is not None and number > maximum):
        return default, True
    return number, False


def _integer(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if number < minimum or number > maximum:
        return default
    return number


def _boolean(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    return default


def label_to_dict(label: PanelLabel) -> dict[str, Any]:
    return {
        "visible": bool(label.visible),
        "text": str(label.text),
        "anchor": str(label.anchor),
        "dx_pt": float(label.dx_pt),
        "dy_pt": float(label.dy_pt),
        "size_pt": None if label.size_pt is None else float(label.size_pt),
    }


def label_from_dict(data: Any) -> PanelLabel:
    if not isinstance(data, dict):
        return PanelLabel()
    anchor = _text(data.get("anchor"), "top-left")
    if anchor not in LABEL_ANCHORS:
        anchor = "top-left"
    size_pt: float | None = None
    if data.get("size_pt") is not None:
        number, invalid = _bounded_float(
            data.get("size_pt"),
            DEFAULT_LABEL_OFFSET_PT,
            minimum=MIN_LABEL_SIZE_PT,
            maximum=MAX_LABEL_SIZE_PT,
        )
        size_pt = None if invalid else number
    return PanelLabel(
        visible=_boolean(data.get("visible"), True),
        text=_text(data.get("text"), ""),
        anchor=anchor,
        dx_pt=_number(data.get("dx_pt"), DEFAULT_LABEL_OFFSET_PT, minimum=-1000.0, maximum=1000.0),
        dy_pt=_number(data.get("dy_pt"), DEFAULT_LABEL_OFFSET_PT, minimum=-1000.0, maximum=1000.0),
        size_pt=size_pt,
    )


def layout_to_dict(layout: CollageLayout) -> dict[str, Any]:
    return {
        "page_width_mm": float(layout.page_width_mm),
        "width_fraction": float(layout.width_fraction),
        "panel_gap_mm": float(layout.panel_gap_mm),
        "sync_typography": bool(layout.sync_typography),
        "force_aspect": bool(layout.force_aspect),
        "aspect_ratio": None if layout.aspect_ratio is None else float(layout.aspect_ratio),
        "columns": int(layout.columns),
        "flow": str(layout.flow),
        "number_style": str(layout.number_style),
        "typography_scale": float(layout.typography_scale),
    }


def layout_from_dict(data: Any) -> tuple[CollageLayout, list[str]]:
    """Coerce a stored layout into a valid ``CollageLayout``.

    Invalid values fall back to defaults and are reported, so a hand-edited or
    future file still opens instead of raising.
    """
    warnings: list[str] = []
    source = data if isinstance(data, dict) else {}
    if not isinstance(data, dict):
        warnings.append("排版参数缺失，已使用默认版面")

    page_width, bad_width = _bounded_float(
        source.get("page_width_mm"), DEFAULT_PAGE_WIDTH_MM,
        minimum=MIN_PAGE_WIDTH_MM, maximum=MAX_PAGE_WIDTH_MM,
    )
    if bad_width:
        warnings.append("页面宽度无效，已使用默认值")
    fraction, bad_fraction = _bounded_float(
        source.get("width_fraction"), 1.0, minimum=0.02, maximum=1.0
    )
    if bad_fraction:
        warnings.append("总宽占比无效，已使用 100%")
    gap, bad_gap = _bounded_float(
        source.get("panel_gap_mm"), MIN_GUTTER_MM, minimum=0.0, maximum=10.0
    )
    if bad_gap:
        warnings.append("面板间距无效，已使用默认值")
    columns = _integer(source.get("columns"), DEFAULT_COLUMNS, minimum=1, maximum=6)
    force_aspect = _boolean(source.get("force_aspect"), False)
    aspect_ratio: float | None = None
    if force_aspect:
        aspect_ratio, bad_ratio = _bounded_float(
            source.get("aspect_ratio"), 4.0 / 3.0,
            minimum=MIN_ASPECT_RATIO, maximum=MAX_ASPECT_RATIO,
        )
        if bad_ratio or source.get("aspect_ratio") is None:
            warnings.append("强制比例无效，已使用 4:3")
    flow = _text(source.get("flow"), "row")
    if flow not in {"row", "column"}:
        flow = "row"
        warnings.append("未知的排列方向，已改为先行后列")
    typography_scale, bad_scale = _bounded_float(
        source.get("typography_scale"),
        1.0,
        minimum=MIN_USER_TYPOGRAPHY_SCALE,
        maximum=MAX_USER_TYPOGRAPHY_SCALE,
    )
    if bad_scale:
        warnings.append("字号缩放无效，已使用 100%")
    layout = CollageLayout(
        page_width_mm=page_width,
        width_fraction=fraction,
        panel_gap_mm=gap,
        sync_typography=_boolean(source.get("sync_typography"), True),
        force_aspect=force_aspect,
        aspect_ratio=aspect_ratio,
        columns=columns,
        flow=flow,
        number_style=_text(source.get("number_style"), "1"),
        typography_scale=typography_scale,
    )
    for message in layout.validate():
        warnings.append(f"排版参数：{message}")
    return layout, warnings


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(HASH_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _iso_mtime(stamp: float) -> str:
    return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="seconds")


def _relative_text(absolute: Path, base: Path) -> str | None:
    try:
        return os.path.relpath(str(absolute), str(base))
    except ValueError:  # different drives on Windows
        return None


# ---------------------------------------------------------------------------
# data model


@dataclass
class LayoutPanelEntry:
    """One recorded panel slot from a layout file."""

    blank: bool = False
    label: PanelLabel = field(default_factory=PanelLabel)
    project_path: Path | None = None
    project_raw: dict[str, Any] = field(default_factory=dict)
    plot_raw: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def file_name(self) -> str:
        name = _text(self.project_raw.get("file_name"), "")
        if name:
            return name
        return self.project_path.name if self.project_path is not None else "未知项目"

    @property
    def tab_name(self) -> str:
        return _text(self.plot_raw.get("tab_name"), "") or _text(self.plot_raw.get("kind"), "")

    @property
    def plot_kind(self) -> str:
        return _text(self.plot_raw.get("kind"), "")


@dataclass
class LayoutIssue:
    kind: str  # missing_file / changed_file / missing_plot / project_failed / project_not_loaded / duplicate
    message: str
    panel_index: int | None = None
    path: str = ""


@dataclass
class CollageLayoutFile:
    path: Path
    layout: CollageLayout
    panels: list[LayoutPanelEntry]
    baseline_index: int | None = None
    export: dict[str, Any] = field(default_factory=dict)
    issues: list[LayoutIssue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def project_paths(self) -> list[Path]:
        """Recorded project files, unique and in panel order."""
        seen: set[str] = set()
        paths: list[Path] = []
        for entry in self.panels:
            if entry.blank or entry.project_path is None:
                continue
            key = str(entry.project_path).casefold()
            if key in seen:
                continue
            seen.add(key)
            paths.append(entry.project_path)
        return paths


# ---------------------------------------------------------------------------
# saving


def _project_metadata(path: Path, layout_dir: Path) -> dict[str, Any]:
    absolute = path if path.is_absolute() else path.resolve()
    metadata: dict[str, Any] = {
        "file_name": absolute.name,
        "absolute_path": str(absolute),
    }
    relative = _relative_text(absolute, layout_dir)
    if relative:
        metadata["path"] = relative
    try:
        stat = absolute.stat()
    except OSError:
        return metadata
    metadata["size_bytes"] = int(stat.st_size)
    metadata["modified"] = _iso_mtime(stat.st_mtime)
    try:
        metadata["sha256"] = file_sha256(absolute)
    except OSError:
        pass
    return metadata


def _entry_from_source(panel: CollagePanel, layout_dir: Path) -> dict[str, Any]:
    source = panel.source
    assert source is not None
    path_text = str(source.source_path or "")
    if not path_text:
        raise ValueError(f"面板「{source.display_name}」没有记录项目文件路径，无法保存排版")
    project = _project_metadata(Path(path_text), layout_dir)
    spec = source.spec
    plot = {
        "index": int(source.plot_index),
        "kind": _text(spec.kind, ""),
        "tab_name": _text(spec.tab_name, ""),
        "label": _text(spec.label, ""),
        "run_count": len(spec.run_ids or []),
    }
    if source.axes_aspect_ratio is not None:
        plot["axes_aspect_ratio"] = float(source.axes_aspect_ratio)
    plot["has_right_axis"] = bool(source.has_right_axis)
    return {
        "blank": False,
        "label": label_to_dict(panel.label),
        "project": project,
        "plot": plot,
    }


def _entry_from_missing(panel: CollagePanel) -> dict[str, Any]:
    missing = panel.missing
    assert missing is not None
    raw = dict(missing.entry or {})
    if not raw.get("project") and not raw.get("plot"):
        # Nothing to re-reference; keep the slot as a plain blank.
        return {"blank": True, "label": label_to_dict(panel.label)}
    raw["blank"] = False
    raw["label"] = label_to_dict(panel.label)
    return raw


def save_collage_layout(
    path: str | Path,
    layout: CollageLayout,
    panels: Sequence[CollagePanel],
    *,
    baseline_index: int | None = None,
    export: dict[str, Any] | None = None,
) -> Path:
    """Write one layout file atomically. Returns the written path."""
    output = Path(path)
    if not output.suffix:
        output = output.with_suffix(COLLAGE_LAYOUT_SUFFIX)
    output.parent.mkdir(parents=True, exist_ok=True)
    layout_dir = output.parent.resolve()

    entries: list[dict[str, Any]] = []
    for panel in panels:
        if panel.source is not None:
            entries.append(_entry_from_source(panel, layout_dir))
        elif panel.missing is not None:
            entries.append(_entry_from_missing(panel))
        else:
            entries.append({"blank": True, "label": label_to_dict(panel.label)})
    if len(entries) > MAX_LAYOUT_PANELS:
        raise ValueError(f"排版面板过多（上限 {MAX_LAYOUT_PANELS} 个）")

    payload = {
        "format": COLLAGE_LAYOUT_FORMAT,
        "version": COLLAGE_LAYOUT_VERSION,
        "saved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "layout": layout_to_dict(layout),
        "baseline_panel_index": None if baseline_index is None else int(baseline_index),
        "export": dict(export or {}),
        "panels": entries,
    }
    temp = output.with_name(output.name + ".tmp")
    temp.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(temp, output)
    return output


# ---------------------------------------------------------------------------
# loading


def _entry_from_dict(data: Any, index: int, layout_dir: Path) -> tuple[LayoutPanelEntry, list[str]]:
    warnings: list[str] = []
    entry = LayoutPanelEntry(raw=dict(data) if isinstance(data, dict) else {})
    if not isinstance(data, dict):
        warnings.append(f"面板 {index + 1} 不是对象，已按空白占位处理")
        entry.blank = True
        return entry, warnings
    entry.blank = _boolean(data.get("blank"), False)
    entry.label = label_from_dict(data.get("label"))
    if entry.blank:
        return entry, warnings

    project = data.get("project")
    plot = data.get("plot")
    entry.project_raw = dict(project) if isinstance(project, dict) else {}
    entry.plot_raw = dict(plot) if isinstance(plot, dict) else {}
    if not entry.project_raw or not entry.plot_raw:
        warnings.append(f"面板 {index + 1} 缺少项目或标签页引用，将以缺失提示占位")

    path_text = _text(entry.project_raw.get("path"), "")
    absolute_text = _text(entry.project_raw.get("absolute_path"), "")
    if path_text:
        candidate = Path(path_text)
        if not candidate.is_absolute():
            candidate = (layout_dir / path_text).resolve()
        entry.project_path = candidate
    elif absolute_text:
        entry.project_path = Path(absolute_text)
    elif entry.project_raw:
        entry.project_path = None
    return entry, warnings


def load_collage_layout(path: str | Path) -> CollageLayoutFile:
    """Parse one layout file. Raises ``ValueError`` for unusable files."""
    source = Path(path)
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"无法读取排版文件：{exc}") from exc
    try:
        payload = json.loads(text)
    except Exception as exc:  # noqa: BLE001 - JSONDecodeError and any decoding issue
        raise ValueError(f"排版文件不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("排版文件顶层必须是 JSON 对象")
    if payload.get("format") != COLLAGE_LAYOUT_FORMAT:
        raise ValueError("不是 CVAnalysis 拼图排版文件（format 不匹配）")
    try:
        version = int(payload.get("version", 1))
    except (TypeError, ValueError, OverflowError):
        version = 1
    if version > COLLAGE_LAYOUT_VERSION:
        raise ValueError(
            f"排版文件版本 {version} 高于当前支持版本 {COLLAGE_LAYOUT_VERSION}，请升级 CVAnalysis"
        )

    layout, warnings = layout_from_dict(payload.get("layout"))
    raw_panels = payload.get("panels")
    if not isinstance(raw_panels, list):
        raw_panels = []
        warnings.append("排版文件没有面板列表")
    if len(raw_panels) > MAX_LAYOUT_PANELS:
        raise ValueError(f"排版面板过多（上限 {MAX_LAYOUT_PANELS} 个）")

    layout_dir = source.parent.resolve()
    panels: list[LayoutPanelEntry] = []
    for index, raw in enumerate(raw_panels):
        entry, entry_warnings = _entry_from_dict(raw, index, layout_dir)
        panels.append(entry)
        warnings.extend(entry_warnings)

    baseline_raw = payload.get("baseline_panel_index")
    baseline_index: int | None = None
    if baseline_raw is not None:
        try:
            value = int(baseline_raw)
        except (TypeError, ValueError, OverflowError):
            value = -1
        if 0 <= value < len(panels):
            baseline_index = value
        else:
            warnings.append("基准面板索引超出范围，已改用第一个可用面板")

    export = payload.get("export")
    result = CollageLayoutFile(
        path=source,
        layout=layout,
        panels=panels,
        baseline_index=baseline_index,
        export=dict(export) if isinstance(export, dict) else {},
        warnings=warnings,
    )
    result.issues = inspect_layout_files(result)
    return result


def inspect_layout_files(loaded: CollageLayoutFile) -> list[LayoutIssue]:
    """Report missing/edited project files without loading them fully."""
    issues: list[LayoutIssue] = []
    seen: set[str] = set()
    for entry in loaded.panels:
        if entry.blank or entry.project_path is None:
            continue
        key = str(entry.project_path).casefold()
        if key in seen:
            continue
        seen.add(key)
        name = entry.file_name
        path = entry.project_path
        if not path.is_file():
            issues.append(
                LayoutIssue("missing_file", f"{name}：文件不存在（{path}）", path=str(path))
            )
            continue
        recorded_size = entry.project_raw.get("size_bytes")
        recorded_hash = _text(entry.project_raw.get("sha256"), "")
        changed = False
        try:
            stat = path.stat()
            if isinstance(recorded_size, int) and stat.st_size != recorded_size:
                changed = True
            elif recorded_hash:
                changed = file_sha256(path) != recorded_hash
        except OSError:
            changed = True
        if changed:
            issues.append(
                LayoutIssue(
                    "changed_file",
                    f"{name}：项目自排版后已修改，仍按当前内容绘制",
                    path=str(path),
                )
            )
    return issues


# ---------------------------------------------------------------------------
# restoring panels


def _find_plot_index(project: CollageProject, entry: LayoutPanelEntry) -> tuple[int, bool]:
    """Return (plot index, matched_by_fallback). -1 index means "not found"."""
    state = project.state
    if state is None:
        return -1, False
    plots = list(state.plots)
    kind = entry.plot_kind
    tab = _text(entry.plot_raw.get("tab_name"), "")
    label = _text(entry.plot_raw.get("label"), "")
    try:
        recorded = int(entry.plot_raw.get("index", -1))
    except (TypeError, ValueError, OverflowError):
        recorded = -1
    if 0 <= recorded < len(plots):
        spec = plots[recorded]
        if (not kind or spec.kind == kind) and (not tab or _text(spec.tab_name, "") == tab):
            return recorded, False
    for wanted_tab in (tab, label):
        if not wanted_tab:
            continue
        for index, spec in enumerate(plots):
            if kind and spec.kind != kind:
                continue
            if _text(spec.tab_name, "") == wanted_tab:
                return index, True
    for index, spec in enumerate(plots):
        if kind and spec.kind != kind:
            continue
        if label and _text(spec.label, "") == label:
            return index, True
    return -1, False


def _placeholder(entry: LayoutPanelEntry, text: str) -> CollagePanel:
    return CollagePanel(
        source=None,
        label=entry.label.copy(),
        missing=MissingPanel(text=text, entry=dict(entry.raw)),
    )


def resolve_layout_panels(
    loaded: CollageLayoutFile,
    projects: Sequence[CollageProject],
    *,
    user_presets: dict | None = None,
    color_config: dict | None = None,
    text_values: dict | None = None,
) -> tuple[list[CollagePanel], int | None, list[str]]:
    """Rebuild collage panels from a layout plus its loaded projects.

    Missing references keep their slot as a ``MissingPanel`` placeholder so the
    layout stays recognizable and can be re-pointed later.
    """
    by_path: dict[str, CollageProject] = {}
    by_name: dict[str, CollageProject] = {}
    for project in projects:
        try:
            resolved = project.path.resolve()
        except OSError:
            resolved = project.path
        by_path.setdefault(str(resolved).casefold(), project)
        by_name.setdefault(project.path.name.casefold(), project)

    warnings: list[str] = []
    for issue in loaded.issues:
        if issue.message not in warnings:
            warnings.append(issue.message)

    panels: list[CollagePanel] = []
    for index, entry in enumerate(loaded.panels):
        if entry.blank:
            panels.append(CollagePanel(source=None, label=entry.label.copy()))
            continue
        name = entry.file_name
        project: CollageProject | None = None
        if entry.project_path is not None:
            try:
                key = str(entry.project_path.resolve()).casefold()
            except OSError:
                key = str(entry.project_path).casefold()
            project = by_path.get(key) or by_name.get(entry.project_path.name.casefold())
        if project is None:
            if entry.project_path is not None and entry.project_path.is_file():
                text = MISSING_PROJECT_TEXT.format(name=name)
                reason = "未包含在本次加载的项目列表中"
            elif entry.project_path is not None:
                text = MISSING_FILE_TEXT.format(name=name)
                reason = "文件不存在"
            else:
                text = BROKEN_ENTRY_TEXT.format(name=name)
                reason = "排版条目缺少项目路径"
            panels.append(_placeholder(entry, text))
            message = f"面板 {index + 1} 缺失：{name}（{reason}）"
            if message not in warnings:
                warnings.append(message)
            continue
        if project.state is None:
            if entry.project_path is not None and not entry.project_path.is_file():
                # The loader reported the project, but its file is gone: say so
                # instead of showing a generic load failure.
                text = MISSING_FILE_TEXT.format(name=project.name)
                reason = "文件不存在"
            else:
                text = FAILED_PROJECT_TEXT.format(name=project.name)
                reason = f"加载失败：{project.error or '未知错误'}"
            panels.append(_placeholder(entry, text))
            message = f"面板 {index + 1} 缺失：{project.name}（{reason}）"
            if message not in warnings:
                warnings.append(message)
            continue

        plot_index, fallback = _find_plot_index(project, entry)
        if plot_index < 0:
            tab = entry.tab_name or entry.plot_kind or "未知标签页"
            panels.append(_placeholder(entry, MISSING_PLOT_TEXT.format(name=project.name, tab=tab)))
            message = f"面板 {index + 1} 缺失：{project.name} 中找不到标签页「{tab}」"
            if message not in warnings:
                warnings.append(message)
            continue
        try:
            source = panel_source_from_plot(
                project,
                plot_index,
                user_presets=user_presets,
                color_config=color_config,
                text_values=text_values,
            )
        except Exception as exc:  # noqa: BLE001 - one bad tab must not abort the layout
            panels.append(
                _placeholder(entry, MISSING_PLOT_TEXT.format(name=project.name, tab=entry.tab_name))
            )
            message = f"面板 {index + 1} 无法恢复：{project.name}（{exc}）"
            if message not in warnings:
                warnings.append(message)
            continue
        panels.append(CollagePanel(source=source, label=entry.label.copy()))
        if fallback:
            message = (
                f"{project.name}：标签页「{entry.tab_name or entry.plot_kind}」"
                f"位置已变化，按类型和名称重新匹配"
            )
            if message not in warnings:
                warnings.append(message)

    baseline_index: int | None = None
    if loaded.baseline_index is not None and 0 <= loaded.baseline_index < len(panels):
        if panels[loaded.baseline_index].source is not None:
            baseline_index = loaded.baseline_index
        else:
            message = "排版的基准面板缺失，已改用第一个可用面板作为基准"
            if message not in warnings:
                warnings.append(message)
    if baseline_index is None:
        baseline_index = next(
            (index for index, panel in enumerate(panels) if panel.source is not None),
            None,
        )
    return panels, baseline_index, warnings


__all__ = [
    "COLLAGE_LAYOUT_FORMAT",
    "COLLAGE_LAYOUT_SUFFIX",
    "COLLAGE_LAYOUT_VERSION",
    "CollageLayoutFile",
    "LayoutIssue",
    "LayoutPanelEntry",
    "MAX_LAYOUT_PANELS",
    "inspect_layout_files",
    "label_from_dict",
    "label_to_dict",
    "layout_from_dict",
    "layout_to_dict",
    "load_collage_layout",
    "resolve_layout_panels",
    "save_collage_layout",
]
