# -*- coding: utf-8 -*-
"""Main v2 workspace window."""

from __future__ import annotations

import copy
import logging
import math
import os
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, QModelIndex, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QApplication,
    QAbstractButton,
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDockWidget,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QSplitter,
    QStyle,
    QTabWidget,
    QToolBar,
    QToolButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from cvanalysis.appearance import normalize_theme
from cvanalysis.analysis.cp import CPRunSummary, analyze_cp_run
from cvanalysis.analysis.cp_series import normalize_cp_concat_config
from cvanalysis.analysis.eis import metrics_from_fit
from cvanalysis.analysis.fitting import EISFitResult
from cvanalysis.domain.models import CPRun, CVRun, Dataset, EISRun, SweepRun, ElectrodeParams, abbreviate_name
from cvanalysis.domain.units import CURRENT, format_with_unit
from cvanalysis.plotting.legend import (
    dataset_file_numbers,
    default_filename_label,
    preview_label,
    resolve_legend_labels,
)
from cvanalysis.plotting.presets import BUILTIN_PRESETS, preset_label, preset_names, resolve_preset
from cvanalysis.plotting.spec import PLOT_KINDS, PlotSpec
from cvanalysis.services.dataset_service import (
    AnalysisSettings,
    apply_params,
    fit_eis_runs,
    refresh_analysis,
)
from cvanalysis.plotting.collage import CollagePanel
from cvanalysis.services.collage_layout_service import resolve_layout_panels
from cvanalysis.services.collage_service import duplicate_basenames, load_collage_projects
from cvanalysis.services.export_service import export_analysis_csv
from cvanalysis.services.project_service import load_project, save_project as save_project_file
from cvanalysis.ui.dialogs.collage_editor_dialog import CollageEditorDialog
from cvanalysis.ui.dialogs.collage_entry_dialog import CollageEntryDialog
from cvanalysis.ui.dialogs.collage_selection_dialog import CollageSelectionDialog
from cvanalysis.ui.dialogs.dunn_basis import choose_dunn_basis
from cvanalysis.services.settings_service import (
    BOTTOM_LAYOUT_VERSION,
    SettingsService,
    app_data_dir,
)
from cvanalysis.ui.dialogs.legend_dialog import LegendAliasDialog, LegendTemplateDialog
from cvanalysis.ui.dialogs.cp_concat_dialog import CPConcatDialog
from cvanalysis.ui.dialogs.plot_data_dialog import PlotDataDialog
from cvanalysis.ui.dialogs.preset_manager_dialog import PresetManagerDialog
from cvanalysis.ui.dialogs.quick_style_dialog import QuickStyleDialog
from cvanalysis.ui.dialogs.settings_dialog import SettingsDialog
from cvanalysis.ui.dialogs.style_dialog import StyleEditorDialog
from cvanalysis.ui.layout import WorkspaceColumnAlignment, fit_dialog, initial_window_size
from cvanalysis.ui.logging_utils import QtLogHandler, configure_logging
from cvanalysis.ui.models.dataset_model import ALIAS_COLUMN, DatasetTreeModel, run_kind
from cvanalysis.ui.theme import apply_button_role, apply_theme_role, application_stylesheet, theme_color
from cvanalysis.ui.tokens import FONT_FAMILIES, UiTokens
from cvanalysis.ui.widgets.analysis_panel import AnalysisPanel
from cvanalysis.ui.widgets.plot_tab import PlotTab
from cvanalysis.ui.widgets.view_columns import ViewColumns
from cvanalysis.ui.workers import ImportThread, TaskThread
from cvanalysis.ui.widgets.analysis_options_panel import AnalysisOptionsPanel
from cvanalysis.ui.widgets.results_panel import ResultsPanel
from cvanalysis.ui.widgets.wheel_guard import install_wheel_guard
from cvanalysis.ui.glass.surfaces import GlassBacking, MaterialManager, effective_mode
from cvanalysis.ui.glass.controls import LiquidButtonGroups, LiquidComboRegistry, LiquidTabs, PointerLights
from cvanalysis.ui.glass.popups import wrap_menu
from cvanalysis.ui.glass.menubar import LiquidMenuBar
from cvanalysis.ui.glass.tooltips import LiquidTooltipFilter


BASE_WINDOW_TITLE = "CVAnalysis v2 — 电化学数据分析工作区"


def _safe_ui_scale(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(number):
        return 1.0
    return max(0.8, min(1.6, number))


class MainWindow(QMainWindow):
    def __init__(self, *, settings_path: str | Path | None = None, parent=None):
        super().__init__(parent)
        # A closed workspace owns many Qt effects, timers and popup views.
        # Release the QObject tree after an accepted close instead of keeping
        # hidden windows alive through signal and event-filter references.
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.settings_service = SettingsService(settings_path)
        self._project_analysis = None
        self._project_styles = {}
        self._project_active_preset = None
        self._dirty = False
        self._loading_project = False
        self._resetting_project = False
        self._ui_scale = _safe_ui_scale(self.settings_service.ui_state.get("scale", 1.0))
        self._ui_theme = normalize_theme(
            self.settings_service.ui_state.get("theme", "default"),
            self.settings_service.theme_ids(),
        )
        self.glass_manager = MaterialManager(
            self, effective_mode(self.settings_service.ui_state.get("material", "liquid_glass")),
            self.settings_service.ui_state.get("animations", True),
        )
        self.dataset = Dataset()
        self.dataset_model = DatasetTreeModel(self)
        self._workspace_checks: dict[str, bool] = {}
        self._workspace_cycles: dict[str, list[int]] = {}
        self.fits: dict[str, EISFitResult] = {}
        self.metrics: dict = {}
        self._tasks = []
        self.import_thread: ImportThread | None = None
        self._progress: QProgressDialog | None = None
        self._plot_warning_box: QMessageBox | None = None
        self._collage_progress: QProgressDialog | None = None
        self._collage_editor = None
        self._redraw_timer = QTimer(self)
        self._redraw_timer.setSingleShot(True)
        self._redraw_timer.setInterval(80)
        self._pending_redraw_tabs: list[PlotTab] = []
        self._redraw_timer.timeout.connect(self._flush_pending_tabs)

        self._apply_ui_scale()
        install_wheel_guard(QApplication.instance())
        self.logger, self.log_handler = self._setup_logging()
        if self.settings_service.migrated_from_v1:
            self.logger.info("已迁移 v1 config.json，旧版备份为 config.json.v1.bak")
        self._build_ui()
        self._build_actions()
        self._connect_signals()
        for warning in self.settings_service.load_warnings:
            self.logger.warning("配置: %s", warning)
        self._show_warning_popup("配置", self.settings_service.load_warnings)
        self._install_glass_controls()
        self._restore_ui_state()
        self.column_alignment = WorkspaceColumnAlignment(self)
        ui = self.settings_service.ui_state
        if not ui.get("dataset_splitter"):
            QTimer.singleShot(0, self._apply_default_splitters)
        self._refresh_preset_combo()
        self.analysis_panel.set_options(
            {
                "normalization": self.active_analysis.get("default_normalization", "none"),
                "fit_model": self.settings_service.eis.get("fit_model", "auto"),
                "frequency_low": None,
                "frequency_high": None,
            }
        )
        self._update_tab_actions()
        self._update_project_actions()
        self.statusBar().showMessage("就绪")

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _setup_logging(self):
        logger = logging.getLogger("cvanalysis")
        handler = next((item for item in logger.handlers if isinstance(item, QtLogHandler)), None)
        if handler is not None:
            return logger, handler
        try:
            handler = configure_logging(app_data_dir() / "logs" / "cvanalysis.log")
        except Exception:
            handler = QtLogHandler()
            logger.setLevel(logging.INFO)
            logger.addHandler(handler)
        return logger, handler

    @property
    def active_analysis(self):
        if isinstance(self._project_analysis, dict):
            return self._project_analysis
        return self.settings_service.analysis

    def _available_plot_presets(self):
        # A project carries a snapshot of its presets; it must not silently
        # acquire different values from a same-named local user preset.
        return {**self.settings_service.user_presets, **self._project_styles}

    def _resolve_plot_style(self, name):
        return resolve_preset(name, self._available_plot_presets())

    def _set_active_plot_preset(self, name):
        if name in self._project_styles and name not in preset_names(self.settings_service.user_presets):
            self._project_active_preset = name
        else:
            self._project_active_preset = None
            self.settings_service.set_active_preset(name)

    def _apply_ui_scale(self) -> None:
        app = QApplication.instance()
        if app is not None:
            tokens = UiTokens.from_scale(self._ui_scale)
            font = app.font()
            font.setFamilies(list(FONT_FAMILIES))
            font.setPointSizeF(tokens.font_size_pt)
            app.setFont(font)
            app.setStyleSheet(
                application_stylesheet(
                    self._ui_scale,
                    self._ui_theme,
                    themes_path=self.settings_service.theme_path,
                )
            )

    def _build_ui(self) -> None:
        self.setWindowTitle(BASE_WINDOW_TITLE)
        self.setStyleSheet(self._window_stylesheet())
        width, height = initial_window_size()
        self.resize(width, height)
        self.setMinimumSize(900, 600)
        self.setDockNestingEnabled(True)

        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.setElideMode(Qt.ElideRight)
        self.tabs.setUsesScrollButtons(True)
        self.setCentralWidget(self.tabs)

        self.tree = QTreeView()
        self.tree.setProperty("structuralView", True)
        self.tree.setModel(self.dataset_model)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tree.setDragDropMode(QAbstractItemView.InternalMove)
        self.tree.setDefaultDropAction(Qt.MoveAction)
        self.tree.setDragDropOverwriteMode(False)
        self.tree.setDropIndicatorShown(True)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.setUniformRowHeights(True)
        self.dataset_columns = ViewColumns(
            self.tree,
            default_widths={"图例/别名": 160},
            minimum_widths={"图例/别名": 120},
        )
        self.tree.doubleClicked.connect(self._on_tree_double_clicked)
        self.tree.customContextMenuRequested.connect(self._on_tree_context_menu)

        tree_widget = QWidget()
        tree_layout = QVBoxLayout(tree_widget)
        tree_layout.setContentsMargins(4, 4, 4, 4)
        tree_layout.setSpacing(4)
        self.dataset_hint = QLabel("勾选文件或循环以新建图")
        self.dataset_hint.setToolTip(
            "勾选文件或循环会更新当前图。点击文件行可查看详情，右键可快速新建对应类型的图。"
            "拖动文件可调整工作区顺序。"
        )
        self.dataset_hint.setWordWrap(True)
        apply_theme_role(self.dataset_hint, "hint")
        tree_layout.addWidget(self.dataset_hint)
        action_row = QHBoxLayout()
        select_all_btn = QPushButton("全选")
        select_all_btn.setProperty("secondary", True)
        select_all_btn.setToolTip("选中所有文件；Ctrl/Shift 可继续多选")
        select_all_btn.clicked.connect(self._select_all_runs)
        clear_selection_btn = QPushButton("取消选择")
        clear_selection_btn.setProperty("secondary", True)
        clear_selection_btn.clicked.connect(self._clear_tree_selection)
        delete_selected_btn = QPushButton("删除选中")
        delete_selected_btn.setProperty("secondary", True)
        delete_selected_btn.clicked.connect(self._delete_selected_runs)
        clear_all_btn = QPushButton("清空数据")
        clear_all_btn.setProperty("secondary", True)
        clear_all_btn.clicked.connect(self.clear_dataset)
        for button in (select_all_btn, clear_selection_btn, delete_selected_btn, clear_all_btn):
            action_row.addWidget(button)
        apply_button_role(select_all_btn, "secondary")
        apply_button_role(clear_selection_btn, "secondary")
        apply_button_role(delete_selected_btn, "danger")
        apply_button_role(clear_all_btn, "danger")
        tree_layout.addLayout(action_row)
        self.file_detail_label = QLabel("未选择文件")
        self.file_detail_label.setWordWrap(True)
        self.file_detail_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        apply_theme_role(self.file_detail_label, "muted")
        self.file_detail_label.setMinimumHeight(54)
        self.dataset_splitter = QSplitter(Qt.Vertical)
        self.dataset_splitter.setChildrenCollapsible(False)
        self.dataset_splitter.addWidget(self.tree)
        self.dataset_splitter.addWidget(self.file_detail_label)
        self.dataset_splitter.setStretchFactor(0, 1)
        self.dataset_splitter.setStretchFactor(1, 0)
        self.dataset_splitter.setSizes([640, 120])
        tree_layout.addWidget(self.dataset_splitter, 1)
        self.dataset_dock = QDockWidget("数据集", self)
        self.dataset_dock.setObjectName("dataset_dock")
        self.dataset_dock.setWidget(tree_widget)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.dataset_dock)

        self.analysis_panel = AnalysisPanel()
        self.analysis_dock = QDockWidget("分析与参数", self)
        self.analysis_dock.setObjectName("analysis_dock")
        self.analysis_dock.setWidget(self.analysis_panel)
        self.addDockWidget(Qt.RightDockWidgetArea, self.analysis_dock)
        self.analysis_tooltip_filter = LiquidTooltipFilter(
            self.analysis_panel, self.glass_manager, self
        )

        self.results_panel = ResultsPanel()
        self.log_view = QPlainTextEdit()
        self.log_view.setProperty("structuralView", True)
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(3000)
        self.log_title = QLabel("日志")
        apply_theme_role(self.log_title, "log-title")
        log_container = QWidget()
        log_layout = QVBoxLayout(log_container)
        log_layout.setContentsMargins(0, 0, 0, 0)
        log_layout.setSpacing(3)
        log_layout.addWidget(self.log_title)
        log_layout.addWidget(self.log_view, 1)

        self.log_dock = QDockWidget("结果、日志与当前图设置", self)
        self.log_dock.setObjectName("log_dock")
        self.options_panel = AnalysisOptionsPanel()
        self.options_panel.applied.connect(self._on_analysis_options_applied)
        self.options_panel.detach_requested.connect(self._detach_options_panel)
        self.options_panel.tab_bar_changed.connect(self._refresh_options_tab_bar)
        self._options_dialog = None
        self._options_shell = None
        self._options_placeholder = None
        self._options_saved_sizes = None
        self.options_panel.setMinimumWidth(225)
        self.bottom_splitter = QSplitter(Qt.Horizontal)
        self.bottom_splitter.setChildrenCollapsible(False)
        self.bottom_splitter.addWidget(self.results_panel)
        self.bottom_splitter.addWidget(log_container)
        self.bottom_splitter.addWidget(self.options_panel)
        self.bottom_splitter.setStretchFactor(0, 0)
        self.bottom_splitter.setStretchFactor(1, 1)
        self.bottom_splitter.setStretchFactor(2, 0)
        self.bottom_splitter.setSizes([400, 900, 460])
        self.log_dock.setWidget(self.bottom_splitter)
        self.log_dock.setTitleBarWidget(QWidget(self))
        self.log_dock.setFeatures(QDockWidget.NoDockWidgetFeatures)
        self.log_dock.setAllowedAreas(Qt.BottomDockWidgetArea)
        self.setCorner(Qt.BottomLeftCorner, Qt.BottomDockWidgetArea)
        self.setCorner(Qt.BottomRightCorner, Qt.BottomDockWidgetArea)
        self.addDockWidget(Qt.BottomDockWidgetArea, self.log_dock)
        self.resizeDocks([self.dataset_dock, self.analysis_dock], [380, 380], Qt.Horizontal)
        bottom_height = max(220, min(320, int(self.height() * 0.30)))
        self.resizeDocks([self.log_dock], [bottom_height], Qt.Vertical)

        self.preset_combo = QComboBox()
        self.preset_combo.setMinimumWidth(150)
        self.apply_preset_all_btn = QPushButton("应用到全部")
        apply_button_role(self.apply_preset_all_btn, "secondary")
        self.edit_style_btn = QPushButton("微调当前图")
        apply_button_role(self.edit_style_btn, "secondary")

    def _build_actions(self) -> None:
        self.open_action = QAction("导入数据文件...", self)
        self.open_action.setShortcut(QKeySequence.Open)
        self.open_action.triggered.connect(self.import_files)
        self.clear_action = QAction("清空数据", self)
        self.clear_action.triggered.connect(self.clear_dataset)
        self.open_project_action = QAction("打开项目...", self)
        self.open_project_action.setShortcut(QKeySequence("Ctrl+Shift+O"))
        self.open_project_action.triggered.connect(self.open_project)
        self.save_project_action = QAction("保存", self)
        self.save_project_action.setShortcut(QKeySequence.Save)
        self.save_project_action.setToolTip("保存当前项目（Ctrl+S）；新项目首次保存会打开另存为")
        self.save_project_action.setIcon(
            self.style().standardIcon(QStyle.StandardPixmap.SP_DialogSaveButton)
        )
        self.save_project_action.triggered.connect(self.save_project)
        self.save_project_as_action = QAction("项目另存为...", self)
        self.save_project_as_action.setShortcut(QKeySequence.SaveAs)
        self.save_project_as_action.setToolTip("将当前项目保存到新文件（Ctrl+Shift+S）")
        self.save_project_as_action.triggered.connect(self.save_project_as)
        self.close_project_action = QAction("关闭当前项目", self)
        self.close_project_action.setShortcut(QKeySequence("Ctrl+Shift+W"))
        self.close_project_action.setShortcutContext(Qt.WindowShortcut)
        self.close_project_action.setToolTip(
            "关闭当前项目并返回空白工作区；有可保存的未保存修改时会提示保存（Ctrl+Shift+W）"
        )
        self.close_project_action.setEnabled(False)
        self.close_project_action.triggered.connect(self.close_project)
        self.export_action = QAction("导出当前图...", self)
        self.export_action.setShortcut(QKeySequence("Ctrl+E"))
        self.export_action.triggered.connect(self.export_current_plot)
        self.export_csv_action = QAction("导出分析数据 CSV...", self)
        self.export_csv_action.triggered.connect(self.export_analysis_csv)
        self.quit_action = QAction("退出", self)
        self.quit_action.setShortcut(QKeySequence.Quit)
        self.quit_action.triggered.connect(self.close)

        self.settings_action = QAction("设置...", self)
        self.settings_action.triggered.connect(self.open_settings)
        self.preset_manager_action = QAction("预设管理...", self)
        self.preset_manager_action.triggered.connect(self.open_preset_manager)
        self.quick_style_action = QAction("微调当前图...", self)
        self.quick_style_action.triggered.connect(self.edit_current_plot_style)
        self.plot_data_action = QAction("当前图数据与图例...", self)
        self.plot_data_action.triggered.connect(lambda: self._edit_plot_data(self._active_plot_tab()))
        self.save_style_preset_action = QAction("保存当前样式为预设...", self)
        self.save_style_preset_action.triggered.connect(self.edit_current_style)
        self.edit_legend_action = QAction("设置数据图例模板...", self)
        self.edit_legend_action.setToolTip("为选中数据设置默认图例模板，例如 {CV_Voltage}-{Cycle_Number}")
        self.edit_legend_action.triggered.connect(self._edit_legend_template_for_selection)
        self.edit_alias_action = QAction("设置图例/别名...", self)
        self.edit_alias_action.setToolTip("为单个数据设置图例显示名称；留空恢复自动规则")
        self.edit_alias_action.triggered.connect(self._edit_legend_alias_for_selection)
        self.collage_action = QAction("多项目拼图...", self)
        self.collage_action.setToolTip("从多个 .cvproj 项目中选择图标签页，排成统一坐标框阵列")
        self.collage_action.triggered.connect(self.open_collage)
        self.about_action = QAction("关于", self)
        self.about_action.triggered.connect(self.show_about)

        self.cv_overlay_action = QAction("CV 叠加图", self)
        self.cv_overlay_action.triggered.connect(lambda: self._request_plot("cv_overlay"))
        self.lsv_action = QAction("LSV 电流-电位", self)
        self.lsv_action.triggered.connect(lambda: self._request_plot("lsv_curve"))
        self.it_action = QAction("I-T 电流-时间", self)
        self.it_action.triggered.connect(lambda: self._request_plot("it_curve"))
        self.cv_cap_scan_action = QAction("电容-扫速", self)
        self.cv_cap_scan_action.triggered.connect(lambda: self._request_plot("cv_cap_scan"))
        self.cv_current_scan_action = QAction("固定电位电流-扫速", self)
        self.cv_current_scan_action.triggered.connect(lambda: self._request_plot("cv_current_scan"))
        self.cv_bvalue_action = QAction("b 值分析", self)
        self.cv_bvalue_action.triggered.connect(lambda: self._request_plot("cv_bvalue"))
        self.cv_contribution_action = QAction("Dunn 电流分解", self)
        self.cv_contribution_action.triggered.connect(lambda: self._request_plot("cv_contribution"))
        self.cv_contribution_vs_rate_action = QAction("贡献占比-扫速", self)
        self.cv_contribution_vs_rate_action.triggered.connect(
            lambda: self._request_plot("cv_contribution_vs_rate")
        )
        self.cv_trasatti_action = QAction("Trasatti 电荷分解", self)
        self.cv_trasatti_action.triggered.connect(lambda: self._request_plot("cv_trasatti"))
        self.eis_nyquist_action = QAction("EIS Nyquist", self)
        self.eis_nyquist_action.triggered.connect(lambda: self._request_plot("eis_nyquist"))
        self.eis_bode_action = QAction("EIS Bode", self)
        self.eis_bode_action.triggered.connect(lambda: self._request_plot("eis_bode"))
        self.eis_fit_action = QAction("EIS 拟合", self)
        self.eis_fit_action.triggered.connect(self.fit_selected_eis)
        self.cp_gcd_action = QAction("GCD 电位-时间曲线", self)
        self.cp_gcd_action.triggered.connect(lambda: self._request_plot("cp_gcd"))
        self.cp_capacity_action = QAction("GCD 容量-循环 + 库伦效率", self)
        self.cp_capacity_action.triggered.connect(lambda: self._request_plot("cp_capacity"))
        self.cp_concat_existing_action = QAction("拼接已加载 CP 容量-循环", self)
        self.cp_concat_existing_action.setToolTip(
            "直接使用工作区中已选中或已勾选的多个 CP 数据创建拼接容量-循环图，不重新导入文件"
        )
        self.cp_concat_existing_action.setStatusTip(
            "拼接至少需要 2 个 CP 数据"
        )
        self.cp_concat_existing_action.setEnabled(False)
        self.cp_concat_existing_action.triggered.connect(self.concat_existing_cp)
        self.close_tab_action = QAction("关闭当前标签页", self)
        self.close_tab_action.setShortcut(QKeySequence("Ctrl+W"))
        self.close_tab_action.setShortcutContext(Qt.WindowShortcut)
        self.close_tab_action.setToolTip("关闭当前图标签页，不关闭当前项目（Ctrl+W）")
        self.close_tab_action.setEnabled(False)
        self.close_tab_action.triggered.connect(self._close_current_tab)
        self.close_plots_action = QAction("关闭所有图", self)
        self.close_plots_action.triggered.connect(self.close_all_plots)
        self.close_plots_action.setEnabled(False)
        self.reset_layout_action = QAction("重置布局", self)
        self.reset_layout_action.triggered.connect(self.reset_layout)

        cv_actions = (
            self.cv_overlay_action,
            self.cv_cap_scan_action,
            self.cv_current_scan_action,
            self.cv_bvalue_action,
            self.cv_contribution_action,
            self.cv_contribution_vs_rate_action,
            self.cv_trasatti_action,
        )
        eis_actions = (self.eis_nyquist_action, self.eis_bode_action, self.eis_fit_action)
        cp_actions = (
            self.cp_gcd_action,
            self.cp_capacity_action,
            self.cp_concat_existing_action,
        )

        def make_submenu(title: str, actions) -> QMenu:
            submenu = QMenu(title, self)
            submenu.setToolTipsVisible(True)
            for action in actions:
                submenu.addAction(action)
            return submenu

        menu = LiquidMenuBar(self, self.glass_manager)
        self.setMenuBar(menu)
        file_menu = menu.addMenu("文件(&F)")
        file_menu.addAction(self.open_action)
        file_menu.addAction(self.open_project_action)
        file_menu.addAction(self.save_project_action)
        file_menu.addAction(self.save_project_as_action)
        file_menu.addAction(self.close_project_action)
        file_menu.addSeparator()
        file_menu.addAction(self.export_action)
        file_menu.addAction(self.export_csv_action)
        file_menu.addAction(self.clear_action)
        file_menu.addSeparator()
        file_menu.addAction(self.quit_action)

        analysis_menu = menu.addMenu("分析(&A)")
        analysis_menu.addMenu(make_submenu("CV 分析", cv_actions))
        analysis_menu.addMenu(make_submenu("EIS 分析", eis_actions))
        analysis_menu.addMenu(make_submenu("CP / GCD 分析", cp_actions))
        analysis_menu.addAction(self.lsv_action)
        analysis_menu.addAction(self.it_action)

        view_menu = menu.addMenu("视图(&V)")
        view_menu.addAction(self.dataset_dock.toggleViewAction())
        view_menu.addAction(self.analysis_dock.toggleViewAction())
        view_menu.addAction(self.log_dock.toggleViewAction())
        view_menu.addSeparator()
        view_menu.addAction(self.close_tab_action)
        view_menu.addAction(self.close_plots_action)
        view_menu.addAction(self.reset_layout_action)

        tools_menu = menu.addMenu("工具(&T)")
        tools_menu.addAction(self.plot_data_action)
        tools_menu.addAction(self.quick_style_action)
        tools_menu.addAction(self.save_style_preset_action)
        tools_menu.addSeparator()
        tools_menu.addAction(self.collage_action)
        tools_menu.addSeparator()
        tools_menu.addAction(self.settings_action)
        tools_menu.addAction(self.preset_manager_action)
        tools_menu.addAction(self.edit_legend_action)
        tools_menu.addAction(self.edit_alias_action)

        help_menu = menu.addMenu("帮助(&H)")
        help_menu.addAction(self.about_action)

        toolbar = QToolBar("主工具栏")
        self.main_toolbar = toolbar
        toolbar.setObjectName("main_toolbar")
        toolbar.setMovable(False)
        toolbar.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        toolbar.setIconSize(QSize(int(18 * self._ui_scale), int(18 * self._ui_scale)))
        self.addToolBar(toolbar)
        toolbar.addAction(self.open_action)
        toolbar.addAction(self.open_project_action)
        toolbar.addAction(self.save_project_action)
        toolbar.addSeparator()
        self.quick_analysis_buttons = {}
        for title, actions, tooltip in (
            ("CV 分析", cv_actions, "CV 叠加、扫速、b 值、Dunn/Trasatti 分析"),
            ("EIS 分析", eis_actions, "EIS Nyquist/Bode 与等效电路拟合"),
            ("CP / GCD 分析", cp_actions, "恒流充放电 GCD 曲线与容量-循环分析"),
        ):
            button = QToolButton(toolbar)
            button.setText(title)
            button.setMenu(make_submenu(title, actions))
            button.setPopupMode(QToolButton.InstantPopup)
            button.setToolButtonStyle(Qt.ToolButtonTextOnly)
            button.setToolTip(tooltip)
            button.setObjectName("quick_" + title.split()[0].lower())
            toolbar.addWidget(button)
            self.quick_analysis_buttons[title] = button
        toolbar.addAction(self.lsv_action)
        toolbar.addAction(self.it_action)
        toolbar.addSeparator()
        toolbar.addWidget(QLabel("预设:"))
        toolbar.addWidget(self.preset_combo)
        toolbar.addWidget(self.apply_preset_all_btn)
        toolbar.addWidget(self.edit_style_btn)
        toolbar.addSeparator()
        toolbar.addAction(self.export_action)

    def _window_stylesheet(self):
        css = application_stylesheet(self._ui_scale, self._ui_theme,
                                     themes_path=self.settings_service.theme_path)
        if self.glass_manager.mode == "solid":
            return css
        return css + f"""
            QComboBox[liquidControl="true"]:enabled:hover {{ background: {theme_color('surface_alt')}; }}
            QMenuBar[liquidGlassMenuBar="true"] {{ background: transparent; border: none; }}
            QToolBar[liquidDemoPanel="true"] {{ background: transparent; border: none; }}
            QPushButton[liquidGroupMember="true"], QToolButton[liquidGroupMember="true"],
            QComboBox[liquidGroupMember="true"],
            QPushButton[liquidGroupMember="true"]:hover, QPushButton[liquidGroupMember="true"]:pressed,
            QPushButton[liquidGroupMember="true"]:checked,
            QToolButton[liquidGroupMember="true"]:hover, QToolButton[liquidGroupMember="true"]:pressed,
            QToolButton[liquidGroupMember="true"]:checked, QComboBox[liquidGroupMember="true"]:hover,
            QComboBox[liquidGroupMember="true"]:pressed {{ background: transparent; border-color: transparent; }}
        """

    def _install_glass_controls(self):
        toolbar = self.main_toolbar
        toolbar.setProperty("liquidDemoPanel", True)
        backing = GlassBacking(toolbar, self.glass_manager, radius=12)
        backing.setVisible(self.glass_manager.mode != "solid")
        self.pointer_lights = PointerLights(self)
        self.button_groups = LiquidButtonGroups(self, self.glass_manager.mode)
        menu_bar = self.menuBar()
        for action in list(menu_bar.actions()):
            source = action.menu()
            if source is not None:
                menu_bar.removeAction(action)
                menu_bar.addMenu(self._wrap_glass_menu(source, self))
        self.button_groups.add([toolbar.widgetForAction(action) for action in
                                (self.open_action, self.open_project_action, self.save_project_action)])
        self.button_groups.add(list(self.quick_analysis_buttons.values()))
        self.button_groups.add([self.preset_combo, self.apply_preset_all_btn, self.edit_style_btn])
        buttons = self.dataset_dock.widget().findChildren(QAbstractButton, options=Qt.FindDirectChildrenOnly)
        self.button_groups.add(buttons)
        for index in (0, 1, 2, 3, 4):
            page = self.analysis_panel.analysis_page(index)
            buttons = [button for button in page.findChildren(QPushButton, options=Qt.FindDirectChildrenOnly)
                       if button.text() != "重置"]
            self.button_groups.add(buttons, orientation="vertical")
            if len(buttons) == 1:
                buttons[0].setProperty("pill", True)
                buttons[0].setProperty("liquidControl", True)
                self.pointer_lights.attach(buttons[0])
        controls = [child for child in toolbar.children() if isinstance(child, QToolButton)]
        controls.append(self.results_panel.results_tabs.cornerWidget())
        for control in controls:
            if control is not None and not control.property("liquidGroupMember"):
                control.setProperty("liquidControl", True)
                self.pointer_lights.attach(control)
        self.liquid_tab_bars = [
            LiquidTabs(self.results_panel.results_tabs.tabBar(), self.glass_manager),
            LiquidTabs(self.analysis_panel.analysis_tabs.tabBar(), self.glass_manager),
            LiquidTabs(self.options_panel.pages.tabBar(), self.glass_manager),
        ]
        self.combo_registry = LiquidComboRegistry(self, self.glass_manager, self.pointer_lights,
                                                  menu_wrapper=self._wrap_glass_menu)
        self.button_groups.refresh_popups()
        self._refresh_glass_settings()

    def _wrap_glass_menu(self, source, owner):
        result = wrap_menu(source, owner, self.glass_manager)
        if hasattr(self, "button_groups"):
            self.button_groups.schedule_popup_refresh()
        return result

    def _refresh_glass_settings(self):
        mode = effective_mode(self.settings_service.ui_state.get("material", "liquid_glass"))
        self.glass_manager.animations = bool(self.settings_service.ui_state.get("animations", True))
        self.glass_manager.set_mode(mode)
        self.pointer_lights.animations = self.glass_manager.animations
        self.button_groups.animations = self.glass_manager.animations
        self.analysis_panel.set_ui_scale(self._ui_scale)
        self.pointer_lights.set_mode(mode, control_radius=UiTokens.from_scale(self._ui_scale).radius_control)
        self.button_groups.set_mode(mode)
        for surface in self.glass_manager.surfaces:
            if surface is not None:
                surface.setVisible(mode != "solid")
        for tabs in self.liquid_tab_bars:
            if isValid(tabs) and isValid(tabs.bar):
                tabs.reset()
        self.setStyleSheet(self._window_stylesheet())
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if isinstance(tab, PlotTab):
                tab.liquid_toolbar.refresh_mode()
        self.combo_registry.refresh()

    def _connect_signals(self) -> None:
        from cvanalysis.ui.widgets.tab_rename import PlotTabRenamer

        self._tab_renamer = PlotTabRenamer(self)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.dataset_model.selection_changed.connect(self._on_dataset_visibility_changed)
        self.dataset_model.order_changed.connect(self._on_dataset_order_changed)
        self.tree.selectionModel().selectionChanged.connect(self._on_tree_selection_changed)
        self.analysis_panel.plot_requested.connect(self._request_plot)
        self.analysis_panel.fit_requested.connect(self.fit_selected_eis)
        self.analysis_panel.concat_existing_cp_requested.connect(
            self.concat_existing_cp
        )
        self.analysis_panel.options_changed.connect(self._on_options_changed)
        self.options_panel.cp_concat_settings_requested.connect(
            lambda: self._edit_cp_concat(self._active_plot_tab())
        )
        self.preset_combo.currentIndexChanged.connect(self._on_toolbar_preset_changed)
        self.apply_preset_all_btn.clicked.connect(self._apply_preset_to_all)
        self.edit_style_btn.clicked.connect(self.edit_current_plot_style)
        self.log_handler.emitter.message.connect(self._append_log)

    # ------------------------------------------------------------------
    # Import / dataset lifecycle
    # ------------------------------------------------------------------
    def import_files(self) -> None:
        start_dir = self.settings_service.settings.get("app", {}).get("last_directory", "")
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "导入电化学数据文件（可多选）",
            start_dir,
            "文本文件 (*.txt);;所有文件 (*.*)",
        )
        if not paths:
            return
        self.settings_service.settings.setdefault("app", {})["last_directory"] = str(Path(paths[0]).parent)
        self.settings_service.save()
        self._start_import(paths)

    def concat_existing_cp(self) -> None:
        """Create a concatenated CP capacity plot from already-loaded data."""
        runs = self._cp_runs_for_plot()
        if not runs:
            self.statusBar().showMessage(
                "工作区没有可用的 CP 数据；请先导入 CP 文件", 5000
            )
            return
        if len(runs) < 2:
            self.statusBar().showMessage(
                "拼接至少需要 2 个 CP 数据；请在左侧选中或勾选更多 CP 文件",
                8000,
            )
            return
        tab = self._create_concat_cp_tab(runs)
        self._show_analysis_options(tab)
        self.statusBar().showMessage(
            f"已基于工作区中的 {len(runs)} 个 CP 数据创建拼接图", 8000
        )
        QTimer.singleShot(
            0,
            lambda tab=tab: (
                self._edit_cp_concat(tab) if isValid(tab) else None
            ),
        )

    def _start_import(self, paths: list[str]) -> None:
        if self.import_thread is not None and self.import_thread.isRunning():
            QMessageBox.information(self, "正在导入", "请等待当前导入任务完成")
            return
        self.open_action.setEnabled(False)
        self._progress = QProgressDialog("正在读取数据文件...", None, 0, 0, self)
        self._progress.setWindowTitle("导入数据")
        self._progress.setWindowModality(Qt.WindowModal)
        self._progress.setMinimumDuration(0)
        self._progress.show()
        self.import_thread = ImportThread(paths, self, AnalysisSettings(**{k: v for k, v in self.active_analysis.items() if k in AnalysisSettings.__dataclass_fields__}))
        self.import_thread.completed.connect(self._on_import_complete)
        self.import_thread.failed.connect(self._on_import_failed)
        self.import_thread.finished.connect(self._on_import_thread_finished)
        self.import_thread.start()

    def _on_import_thread_finished(self) -> None:
        self.open_action.setEnabled(True)
        if self._progress is not None:
            self._progress.close()
            self._progress = None
        thread = self.import_thread
        if thread is not None:
            self.import_thread = None
            thread.deleteLater()

    def _on_import_failed(self, message: str) -> None:
        self.logger.error("导入失败: %s", message)
        QMessageBox.critical(self, "导入失败", message)

    def _on_import_complete(self, new_dataset: Dataset, issues) -> None:
        try:
            self._handle_import_complete(new_dataset, issues)
        except Exception as exc:  # noqa: BLE001
            self.logger.exception("导入后处理失败")
            QMessageBox.critical(self, "导入后处理失败", str(exc))

    def _handle_import_complete(self, new_dataset: Dataset, issues) -> None:
        for issue in issues:
            self.logger.warning("跳过 %s: %s", issue.path, issue.message)
        for warning in new_dataset.warnings:
            self.logger.warning("导入警告: %s", warning)
        hold_runs = [(run, run.hold_description()) for run in new_dataset.cp_runs if run.hold_description()]
        for run, details in hold_runs:
            self.logger.info("%s：检测到保持段信息：%s", run.display_name, details)
        if new_dataset.is_empty:
            details = "\n".join(f"{issue.path.name}: {issue.message}" for issue in issues[:8])
            QMessageBox.warning(self, "没有数据", "选中的文件没有可用的 CV/EIS/CP 数据\n" + details)
            return
        was_empty = self.dataset.is_empty
        existing_ids = {run.run_id for run in self.dataset.all_runs()}
        added = [run for run in new_dataset.all_runs() if run.run_id not in existing_ids]
        tab_count = self.tabs.count()
        active = self._active_plot_tab()
        for run in added:
            self._workspace_checks[run.run_id] = tab_count < 2
        if tab_count == 1 and active is not None:
            kind = active.spec.kind.split("_", 1)[0]
            active.spec.run_ids.extend(run.run_id for run in added if run_kind(run) == kind)
        self.dataset.merge(new_dataset)
        if was_empty:
            self.dataset.name = new_dataset.name
        defaults = self.active_analysis
        default_params = ElectrodeParams(defaults.get("area_cm2"), defaults.get("mass_mg"))
        for run in new_dataset.all_runs():
            if run.params.area_cm2 is None and run.params.mass_mg is None:
                run.params = default_params.copy()
                if isinstance(run, CVRun) and run.summary is not None:
                    from cvanalysis.analysis.cv import summarize_run
                    run.summary = summarize_run(
                        run,
                        outlier_count=int(defaults.get("outlier_count", 1)),
                        outlier_z=(
                            float(defaults.get("outlier_z", 3.0))
                            if str(defaults.get("outlier_method", "trim")) == "zscore"
                            else None
                        ),
                    )
        analysis_settings = AnalysisSettings(
            outlier_count=int(defaults.get("outlier_count", 1)),
            sensitivity_factor=float(defaults.get("sensitivity_factor", 10.0)),
            segmentation=str(defaults.get("segmentation", "robust")),
            outlier_method=str(defaults.get("outlier_method", "trim")),
            outlier_z=float(defaults.get("outlier_z", 3.0)),
        )
        pending = Dataset(
            cv_runs=[r for r in self.dataset.cv_runs if r.summary is None],
            eis_runs=[r for r in self.dataset.eis_runs if r.summary is None],
            cp_runs=[r for r in self.dataset.cp_runs if r.summary is None],
        )
        warnings = refresh_analysis(pending, analysis_settings)
        self.metrics = {run.run_id: run.summary for run in self.dataset.eis_runs if run.summary is not None}
        for warning in warnings:
            self.logger.warning(warning)
        analysis_failures = list(dict.fromkeys(
            [message for message in new_dataset.warnings if "分析失败" in message]
            + [message for message in warnings if "分析失败" in message]
        ))
        self._refresh_model_and_panel()
        if tab_count == 0:
            for kind, runs in (
                ("cv_overlay", self.dataset.cv_runs), ("eis_nyquist", self.dataset.eis_runs),
                ("cp_gcd", self.dataset.cp_runs), ("lsv_curve", self.dataset.lsv_runs),
                ("it_curve", self.dataset.it_runs),
            ):
                run_ids = [run.run_id for run in runs if self._workspace_run_checked(run.run_id)]
                if run_ids:
                    self._request_plot(kind, run_ids=run_ids)
        else:
            self._prune_tab_specs()
            self._redraw_all_tabs()
        self.statusBar().showMessage(
            f"导入完成：{len(self.dataset.cv_runs)} 个 CV，"
            f"{len(self.dataset.eis_runs)} 个 EIS，{len(self.dataset.cp_runs)} 个 CP，"
            f"{len(self.dataset.lsv_runs)} 个 LSV，{len(self.dataset.it_runs)} 个 I-T"
            + (f"；{len(hold_runs)} 个 CP 含保持段信息" if hold_runs else "")
        )
        self.logger.info(
            "导入完成: %s 个 CV, %s 个 EIS, %s 个 CP, %s 个 LSV, %s 个 I-T",
            len(self.dataset.cv_runs),
            len(self.dataset.eis_runs),
            len(self.dataset.cp_runs),
            len(self.dataset.lsv_runs),
            len(self.dataset.it_runs),
        )
        self._mark_dirty()
        if issues or analysis_failures:
            self._show_import_issues(issues, analysis_failures)
        self._show_warning_popup("导入与分析", [
            message for message in dict.fromkeys([*new_dataset.warnings, *warnings])
            if message not in analysis_failures
        ])

    def _show_import_issues(self, issues, analysis_failures=()) -> None:
        lines = [f"{issue.path}: {issue.message}" for issue in issues[:12]]
        lines.extend(analysis_failures[:12])
        if len(issues) + len(analysis_failures) > 12:
            lines.append(f"…… 共 {len(issues) + len(analysis_failures)} 个文件/数据失败")
        QMessageBox.warning(
            self,
            "部分文件导入或分析失败",
            "以下文件未能导入或分析，其他有效文件已正常载入：\n\n" + "\n".join(lines),
        )

    def _refresh_model_and_panel(self) -> None:
        self.dataset_model.set_dataset(
            self.dataset,
            self._workspace_checks,
            self._workspace_cycles,
            text_values=self.settings_service.resolve_text_preset(),
        )
        self.tree.expandAll()
        self._sync_tree_checks(self._active_plot_tab())
        self._update_plot_contexts()

    def _workspace_run_checked(self, run_id: str) -> bool:
        return self._workspace_checks.get(run_id, True) and self._workspace_cycles.get(run_id) != []

    def _sync_tree_checks(self, tab: PlotTab | None) -> None:
        if tab is None:
            self.dataset_hint.setText("勾选文件或循环以新建图")
            self.dataset_model.set_check_selection(self._workspace_checks, self._workspace_cycles)
        else:
            self.dataset_hint.setText(f"当前图数据 · {tab.spec.label}")
            selected = set(tab.spec.run_ids)
            self.dataset_model.set_check_selection(
                {run.run_id: run.run_id in selected for run in self.dataset.all_runs()},
                tab.spec.cycle_selection,
                kind=tab.spec.kind.split("_", 1)[0],
            )
        self._on_tree_selection_changed()

    def clear_dataset(self) -> None:
        if self.dataset.is_empty:
            return
        if self._background_busy():
            QMessageBox.information(self, "任务进行中", "请等待当前后台任务结束后再清空数据")
            return
        if not self._confirm_discard_changes("清空数据"):
            return
        if QMessageBox.question(self, "确认", "清空当前所有数据？") != QMessageBox.Yes:
            return
        self.dataset.clear()
        self._workspace_checks.clear()
        self._workspace_cycles.clear()
        self.fits.clear()
        self.metrics.clear()
        self._close_all_tabs_silent()
        self.dataset_model.set_dataset(
            self.dataset,
            {},
            {},
            text_values=self.settings_service.resolve_text_preset(),
        )
        self.analysis_panel.update_dataset(self.dataset)
        self.results_panel.update_dataset(self.dataset)
        self._mark_dirty()
        self.statusBar().showMessage("数据已清空")

    # ------------------------------------------------------------------
    # Tree interactions
    # ------------------------------------------------------------------
    def _selected_run_ids(self) -> list[str]:
        selection = self.tree.selectionModel().selection()
        run_ids: list[str] = []
        for index in selection.indexes():
            if index.column() != 0:
                continue
            for run_id in self.dataset_model.run_ids_for_index(index):
                if run_id not in run_ids:
                    run_ids.append(run_id)
        return run_ids

    def _select_all_runs(self) -> None:
        selection = self.tree.selectionModel()
        if selection is None:
            return
        selection.clearSelection()
        self.tree.expandAll()
        for run in self.dataset.all_runs():
            index = self.dataset_model.index_for_run(run.run_id)
            if index.isValid():
                selection.select(index, QItemSelectionModel.Select | QItemSelectionModel.Rows)

    def _clear_tree_selection(self) -> None:
        selection = self.tree.selectionModel()
        if selection is not None:
            selection.clearSelection()

    def _delete_selected_runs(self) -> None:
        run_ids = self._selected_run_ids()
        if not run_ids:
            QMessageBox.information(self, "没有选择", "请先在数据集树中选择要删除的文件")
            return
        self._remove_runs(run_ids)

    def _on_dataset_visibility_changed(self, *args) -> None:
        tab = self._active_plot_tab()
        if tab is None:
            self._workspace_checks = dict(self.dataset_model.visible_runs)
            self._workspace_cycles = copy.deepcopy(self.dataset_model.cycle_selection)
        else:
            kind = tab.spec.kind.split("_", 1)[0]
            tab.spec.run_ids = [
                run.run_id for run in self.dataset.all_runs()
                if run_kind(run) == kind and self.dataset_model.visible_runs.get(run.run_id, True)
            ]
            tab.spec.cycle_selection = copy.deepcopy(self.dataset_model.cycle_selection)
            self._plot_data_changed(tab)
        self._on_tree_selection_changed()
        self._mark_dirty()

    def _on_dataset_order_changed(self) -> None:
        self.dataset_model.refresh_auto_labels(self.settings_service.resolve_text_preset())
        ordered_ids = [run.run_id for run in self.dataset.all_runs()]
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if isinstance(tab, PlotTab):
                selected = set(tab.spec.run_ids)
                tab.spec.run_ids = [run_id for run_id in ordered_ids if run_id in selected]
                self._update_plot_tab_label(tab)
        self._on_tree_selection_changed()
        self._redraw_all_tabs()
        self._mark_dirty()
        self.statusBar().showMessage("文件顺序已更新，图例文件序号已同步")

    def _on_tree_selection_changed(self, *args) -> None:
        selected = self._selected_run_ids()
        self._update_file_details(selected)
        visible_ids = self.dataset_model.visible_run_ids()
        creation_ids = visible_ids
        if self.dataset_model.check_kind is not None:
            creation_ids = [
                *visible_ids,
                *(run.run_id for run in self.dataset.all_runs()
                  if run_kind(run) != self.dataset_model.check_kind and self._workspace_run_checked(run.run_id)),
            ]
        self.analysis_panel.update_dataset(
            self.dataset,
            selected_run_ids=selected,
            visible_run_ids=creation_ids,
        )
        self.results_panel.update_dataset(
            self.dataset,
            selected_run_ids=selected,
            visible_run_ids=creation_ids,
        )
        self._update_cp_concat_actions()

    def _update_cp_concat_actions(self) -> None:
        """Enable direct concat only when the current tree scope has 2+ CP runs."""
        runs = self._cp_runs_for_plot()
        count = len(runs)
        total = len(self.dataset.cp_runs)
        enabled = count >= 2
        if total == 0:
            tooltip = "工作区尚未加载 CP 数据；请先用“导入数据文件”导入 CP 文件"
        elif count < 2:
            tooltip = (
                f"当前选中/勾选 {count} 个 CP 数据；拼接至少需要 2 个"
                f"（工作区共 {total} 个 CP 数据）"
            )
        else:
            tooltip = (
                f"使用当前选中/勾选的 {count} 个 CP 数据创建拼接容量-循环图，"
                "不重新导入文件"
            )
        self.cp_concat_existing_action.setEnabled(enabled)
        self.cp_concat_existing_action.setToolTip(tooltip)
        self.cp_concat_existing_action.setStatusTip(tooltip)
        self.analysis_panel.set_concat_existing_enabled(enabled, tooltip)

    def _update_file_details(self, selected_run_ids: list[str]) -> None:
        if not selected_run_ids:
            cv_count = len(self.dataset.cv_runs)
            eis_count = len(self.dataset.eis_runs)
            cp_count = len(self.dataset.cp_runs)
            lsv_count, it_count = len(self.dataset.lsv_runs), len(self.dataset.it_runs)
            if cv_count or eis_count or cp_count or lsv_count or it_count:
                self.file_detail_label.setText(
                    f"已加载 {cv_count} CV / {eis_count} EIS / {cp_count} CP / {lsv_count} LSV / {it_count} I-T"
                )
            else:
                self.file_detail_label.setText("未选择文件")
            return
        if len(selected_run_ids) > 1:
            names = []
            for run_id in selected_run_ids[:4]:
                run = self.dataset.find_run(run_id)
                if run is not None:
                    names.append(run.display_short_name)
            suffix = " …" if len(selected_run_ids) > 4 else ""
            self.file_detail_label.setText(f"已选择 {len(selected_run_ids)} 个文件：" + "；".join(names) + suffix)
            return
        run = self.dataset.find_run(selected_run_ids[0])
        if run is None:
            self.file_detail_label.setText("未选择文件")
            return
        lines = [f"<b>{run.display_name}</b>"]
        if run.source:
            lines.append(str(run.source))
        if isinstance(run, CVRun):
            if run.scan_rate and run.voltage_window:
                lines.append(f"扫速 {run.scan_rate:g} V/s · 窗口 {run.voltage_window:g} V · {len(run.cycles)} 循环")
            else:
                lines.append(f"{len(run.cycles)} 循环")
        elif isinstance(run, EISRun):
            if run.metadata.low_freq and run.metadata.high_freq:
                lines.append(f"{run.metadata.low_freq:.3g}–{run.metadata.high_freq:.3g} Hz · {len(run.freq)} 点")
            else:
                lines.append(f"{len(run.freq)} 点")
        elif isinstance(run, CPRun):
            current_text = format_with_unit(run.applied_current_A, CURRENT, digits=3)
            hold_text = run.hold_description()
            lines.append(f"CP · 电流 {current_text} · 窗口 {run.voltage_window or 0:.3g} V" + (f" · {hold_text}" if hold_text else ""))
        elif isinstance(run, SweepRun):
            lines.append(f"{run.kind.upper()} · {len(run.x)} 点")
        params = []
        if run.params.area_cm2:
            params.append(f"面积 {run.params.area_cm2:g} cm²")
        if run.params.mass_mg:
            params.append(f"质量 {run.params.mass_mg:g} mg")
        if params:
            lines.append(" · ".join(params))
        alias = run.legend_alias.strip()
        decision = self.dataset_model._auto_labels.get(run.run_id)
        if alias:
            lines.append(f"图例别名: {alias}")
        elif decision is not None and decision.auto:
            lines.append(f"自动图例: {decision.label}")
        template = (run.legend_template or "").strip()
        fallback_label = (
            decision.label
            if decision is not None and decision.auto
            else run.legend_name
        )
        if template:
            cycle = run.cycles[0] if isinstance(run, CVRun) and run.cycles else None
            label, unknown = preview_label(
                run,
                template,
                cycle=cycle,
                cycle_number=cycle.index if cycle is not None else None,
                file_number=dataset_file_numbers(self.dataset).get(run.run_id),
                fallback=fallback_label,
            )
            legend_text = f"图例: {label or fallback_label}"
            if unknown:
                legend_text += "（未知字段: " + "、".join("{" + token + "}" for token in unknown) + "）"
            lines.append(legend_text)
        else:
            if decision is not None and decision.auto:
                lines.append(f"图例: 自动（{fallback_label}）")
            else:
                default_text = (
                    "图例: 默认（文件名 / Cycle）"
                    if isinstance(run, CVRun)
                    else "图例: 默认（文件名）"
                )
                lines.append(default_text)
        self.file_detail_label.setText("<br>".join(lines))

    def _on_tree_double_clicked(self, index: QModelIndex) -> None:
        node = self.dataset_model._node(index)
        if node is None:
            return
        run = node.run
        if index.column() == ALIAS_COLUMN and node.kind == "run" and run is not None:
            self.tree.selectionModel().select(
                index, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows
            )
            self._edit_legend_alias([run.run_id])
            return
        if isinstance(run, CVRun):
            self.tree.selectionModel().select(
                index, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows
            )
            self._request_plot("cv_overlay", run_ids=[run.run_id])
        elif isinstance(run, EISRun):
            self.tree.selectionModel().select(
                index, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows
            )
            self._request_plot("eis_nyquist", run_ids=[run.run_id])
        elif isinstance(run, CPRun):
            self.tree.selectionModel().select(
                index, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows
            )
            self._request_plot("cp_gcd", run_ids=[run.run_id])
        elif isinstance(run, SweepRun):
            self.tree.selectionModel().select(index, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
            self._request_plot("lsv_curve" if run.kind == "lsv" else "it_curve", run_ids=[run.run_id])

    def _on_tree_context_menu(self, position) -> None:
        index = self.tree.indexAt(position)
        if not index.isValid():
            return
        run_ids = self.dataset_model.run_ids_for_index(index)
        runs = [self.dataset.find_run(run_id) for run_id in run_ids]
        menu = QMenu(self)
        params_action = menu.addAction("设置电极面积/质量...")
        legend_action = menu.addAction("设置数据图例模板...")
        alias_action = menu.addAction("设置图例/别名...")
        alias_action.setEnabled(len(run_ids) == 1)
        plot_action = menu.addAction("绘制 CV 叠加图")
        eis_action = menu.addAction("绘制 EIS Nyquist")
        cp_action = menu.addAction("绘制 CP / GCD 曲线")
        lsv_action = menu.addAction("绘制 LSV 曲线")
        it_action = menu.addAction("绘制 I-T 曲线")
        plot_action.setEnabled(any(isinstance(run, CVRun) for run in runs))
        eis_action.setEnabled(any(isinstance(run, EISRun) for run in runs))
        cp_action.setEnabled(any(isinstance(run, CPRun) for run in runs))
        lsv_action.setEnabled(any(isinstance(run, SweepRun) and run.kind == "lsv" for run in runs))
        it_action.setEnabled(any(isinstance(run, SweepRun) and run.kind == "it" for run in runs))
        remove_action = menu.addAction("删除选中数据")
        menu = self._wrap_glass_menu(menu, self.tree.viewport())
        try:
            action = menu.exec(self.tree.viewport().mapToGlobal(position))
        finally:
            if isValid(menu):
                menu.deleteLater()
        if not isValid(self):
            return
        if action == params_action:
            self._edit_params(run_ids)
        elif action == legend_action:
            selected = self._selected_run_ids()
            legend_ids = selected if set(run_ids).issubset(set(selected)) else run_ids
            self._edit_legend_template(legend_ids or run_ids)
        elif action == alias_action:
            self._edit_legend_alias(run_ids)
        elif action == plot_action:
            self._select_run_ids(run_ids)
            self._request_plot("cv_overlay", run_ids=run_ids)
        elif action == eis_action:
            self._select_run_ids(run_ids)
            self._request_plot("eis_nyquist", run_ids=run_ids)
        elif action == cp_action:
            self._select_run_ids(run_ids)
            self._request_plot("cp_gcd", run_ids=run_ids)
        elif action == lsv_action:
            self._select_run_ids(run_ids)
            self._request_plot("lsv_curve", run_ids=run_ids)
        elif action == it_action:
            self._select_run_ids(run_ids)
            self._request_plot("it_curve", run_ids=run_ids)
        elif action == remove_action:
            self._remove_runs(run_ids)

    def _select_run_ids(self, run_ids: list[str]) -> None:
        selection_model = self.tree.selectionModel()
        selection_model.clearSelection()
        for run_id in run_ids:
            index = self.dataset_model.index_for_run(run_id)
            if index.isValid():
                selection_model.select(index, QItemSelectionModel.Select | QItemSelectionModel.Rows)

    def _edit_params(self, run_ids: list[str]) -> None:
        if not run_ids:
            return
        first = self.dataset.find_run(run_ids[0])
        dialog = QDialog(self)
        dialog.setWindowTitle("设置电极参数")
        from PySide6.QtWidgets import QDialogButtonBox, QDoubleSpinBox, QFormLayout, QVBoxLayout

        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        area = QDoubleSpinBox()
        area.setRange(0, 1e9)
        area.setDecimals(6)
        area.setSuffix(" cm²")
        area.setSpecialValueText("未设置")
        initial_area = (first.params.area_cm2 or 0.0) if first else 0.0
        area.setValue(initial_area)
        mass = QDoubleSpinBox()
        mass.setRange(0, 1e12)
        mass.setDecimals(6)
        mass.setSuffix(" mg")
        mass.setSpecialValueText("未设置")
        initial_mass = (first.params.mass_mg or 0.0) if first else 0.0
        mass.setValue(initial_mass)
        form.addRow("电极面积:", area)
        form.addRow("活性物质质量:", mass)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        params = ElectrodeParams(area.value() or None, mass.value() or None)
        # Only selected runs need their normalized summaries refreshed.  EIS
        # metrics do not depend on area/mass and must not be recomputed here.
        analysis_settings = AnalysisSettings(
            outlier_count=int(self.active_analysis.get("outlier_count", 1)),
            sensitivity_factor=float(self.active_analysis.get("sensitivity_factor", 10.0)),
            segmentation=str(self.active_analysis.get("segmentation", "robust")),
            outlier_method=str(self.active_analysis.get("outlier_method", "trim")),
            outlier_z=float(self.active_analysis.get("outlier_z", 3.0)),
        )
        apply_params(
            self.dataset,
            params,
            run_ids=run_ids,
            settings=analysis_settings,
        )
        self._refresh_model_and_panel()
        self._redraw_all_tabs()
        self._mark_dirty()
        self.statusBar().showMessage("电极参数已更新")

    def _edit_legend_template_for_selection(self) -> None:
        run_ids = self._selected_run_ids()
        if not run_ids:
            run_ids = self.dataset_model.visible_run_ids()
        if not run_ids:
            QMessageBox.information(
                self,
                "没有可用数据",
                "请先导入数据，或勾选/选择要设置图例模板的数据",
            )
            return
        self._edit_legend_template(run_ids)

    def _edit_legend_alias_for_selection(self) -> None:
        run_ids = self._selected_run_ids()
        if not run_ids:
            QMessageBox.information(
                self,
                "没有选择",
                "请先在数据集树中选择一个要设置别名的数据",
            )
            return
        self._edit_legend_alias(run_ids)

    def _edit_legend_alias(self, run_ids: list[str]) -> None:
        runs = [run for run in self.dataset.all_runs() if run.run_id in set(run_ids)]
        if len(runs) != 1:
            QMessageBox.information(self, "请选择一个数据", "图例/别名只能为单个数据设置")
            return
        run = runs[0]
        file_numbers = dataset_file_numbers(self.dataset)
        resolved = resolve_legend_labels(
            self.dataset.all_runs(),
            file_numbers=file_numbers,
            text_values=self.settings_service.resolve_text_preset(),
        ).get(run.run_id)
        auto_label = resolved.label if resolved is not None and resolved.auto else ""
        dialog = LegendAliasDialog(
            run,
            parent=self,
            default_label=default_filename_label(run),
            auto_label=auto_label,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        run.legend_alias = dialog.alias()
        self.dataset_model.refresh_auto_labels(self.settings_service.resolve_text_preset())
        self._update_file_details(self._selected_run_ids())
        self._redraw_all_tabs()
        self._mark_dirty()
        self.statusBar().showMessage(
            "图例别名已更新" if run.legend_alias else "图例别名已清除，恢复自动规则"
        )

    def _edit_legend_template(self, run_ids: list[str]) -> None:
        runs = [run for run in self.dataset.all_runs() if run.run_id in set(run_ids)]
        if not runs:
            return
        dialog = LegendTemplateDialog(
            runs,
            parent=self,
            file_numbers=dataset_file_numbers(self.dataset),
        )
        if hasattr(dialog, "set_context_runs"):
            dialog.set_context_runs(self.dataset.all_runs())
        if dialog.exec() != QDialog.Accepted:
            return
        template = dialog.template()
        for run in runs:
            run.legend_template = template
        self._update_file_details(self._selected_run_ids())
        self._redraw_all_tabs()
        self._mark_dirty()
        self.statusBar().showMessage(
            f"已更新 {len(runs)} 个数据的默认图例模板"
            + ("" if template else "（已恢复默认）")
        )

    def _edit_plot_data(self, tab: PlotTab) -> None:
        if not isinstance(tab, PlotTab):
            return
        dialog = PlotDataDialog(
            self.dataset,
            tab.spec,
            tab.spec.kind,
            parent=self,
            text_values=self.settings_service.resolve_text_preset(),
        )
        if dialog.exec() != QDialog.Accepted:
            return
        run_ids = dialog.selected_run_ids()
        cycle_selection = dialog.cycle_selection()
        tab.spec.run_ids = run_ids
        tab.spec.cycle_selection = cycle_selection
        # Keep per-file overrides while a run is temporarily absent.
        for run_id in run_ids:
            tab.spec.legend_templates.pop(run_id, None)
        tab.spec.legend_templates.update(dialog.legend_templates())
        if tab is self._active_plot_tab():
            self._sync_tree_checks(tab)
        self._plot_data_changed(tab)
        self._mark_dirty()
        self.statusBar().showMessage(f"当前图已选择 {len(tab.spec.run_ids)} 个数据")

    def _plot_data_changed(self, tab: PlotTab) -> None:
        self._update_plot_tab_label(tab)
        if self.options_panel.tab is tab:
            self.options_panel.refresh_cp_concat_controls()
        self._mark_tab_dirty(tab)
        self._redraw_timer.start()

    def _remove_runs(self, run_ids: list[str]) -> None:
        if not run_ids:
            return
        if QMessageBox.question(self, "确认", f"删除 {len(run_ids)} 个数据？") != QMessageBox.Yes:
            return
        for run_id in run_ids:
            self.dataset.remove_run(run_id)
            self.fits.pop(run_id, None)
            self.metrics.pop(run_id, None)
            self._workspace_checks.pop(run_id, None)
            self._workspace_cycles.pop(run_id, None)
        self._refresh_model_and_panel()
        if self.dataset.is_empty:
            self._close_all_tabs_silent()
        else:
            self._prune_tab_specs()
            self._redraw_all_tabs()
        self._mark_dirty()
        self.statusBar().showMessage("数据已删除")

    # ------------------------------------------------------------------
    # Analysis / plotting
    # ------------------------------------------------------------------
    def _request_plot(self, kind: str, run_ids: list[str] | None = None) -> None:
        if kind.startswith("eis_") and not self.analysis_panel.validate_frequency():
            self.analysis_panel.analysis_tabs.setCurrentIndex(1)
            return
        if kind.startswith("cv_"):
            runs = self._cv_runs_for_plot(run_ids)
            if not runs:
                self.statusBar().showMessage(
                    "没有可绘制的 CV 数据；请先勾选或选中 CV 文件", 5000
                )
                return
        elif kind.startswith("cp_"):
            runs = self._cp_runs_for_plot(run_ids)
            if not runs:
                self.statusBar().showMessage(
                    "没有可绘制的 CP 数据；请先勾选或选中 CP 文件", 5000
                )
                return
        elif kind in {"lsv_curve", "it_curve"}:
            group = "lsv" if kind == "lsv_curve" else "it"
            runs = self._runs_for_plot(self.dataset.lsv_runs if group == "lsv" else self.dataset.it_runs, run_ids, group)
            if not runs:
                self.statusBar().showMessage(
                    f"没有可绘制的 {group.upper()} 数据；请先勾选或选中文件",
                    5000,
                )
                return
        else:
            runs = self._eis_runs_for_plot(run_ids)
            if not runs:
                self.statusBar().showMessage(
                    "没有可绘制的 EIS 数据；请先勾选或选中 EIS 文件", 5000
                )
                return
        options = self.analysis_panel.options()
        selected_run_ids = [run.run_id for run in runs]
        cycle_selection = {}
        active = self._active_plot_tab()
        for run in runs:
            if isinstance(run, CVRun):
                if active and run.run_id in active.spec.run_ids:
                    selected = active.spec.cycle_selection.get(run.run_id)
                else:
                    selected = self._workspace_cycles.get(run.run_id) or None
                if selected is not None:
                    cycle_selection[run.run_id] = list(selected)
        spec = PlotSpec(
            kind=kind,
            run_ids=selected_run_ids,
            cycle_selection=cycle_selection,
            normalization=options["normalization"],
            target_voltage=options["target_voltage"],
            selected_scan_rate=options["selected_scan_rate"],
            fit_model=options["fit_model"],
            fit_enabled=bool(self.fits) and kind.startswith("eis_"),
            frequency_low=options["frequency_low"],
            frequency_high=options["frequency_high"],
            preset=self._project_active_preset or self.settings_service.active_preset,
            renumber_cycles=options.get("renumber_cycles", False),
            show_legend=options.get("show_legend", True),
            show_axes=options.get("show_axes", True),
            annotations=options.get("annotations", True),
            analysis_options=(
                {
                    "complete_holds": bool(options.get("complete_holds", True)),
                    "include_holds": bool(options.get("include_holds", False)),
                }
                if kind.startswith("cp_")
                else {}
            ),
        )
        if kind in {"lsv_curve", "it_curve"}:
            spec.analysis_options["unit_overrides"] = {"current": "auto"}
            if kind == "it_curve":
                spec.analysis_options["it_reference_current_unit"] = "axis"
        if kind in {"cv_contribution", "cv_contribution_vs_rate"}:
            basis = choose_dunn_basis(self)
            if basis is None:
                return
            spec.analysis_options["dunn_fraction_basis"] = basis
        if kind == "cv_bvalue":
            spec.analysis_options["b_current_mode"] = "up"
        if kind == "cp_capacity":
            spec.analysis_options["cp_display_unit"] = "auto"
        tab = self._add_plot_tab(spec)
        if kind in {"lsv_curve", "it_curve"}:
            self.analysis_panel.analysis_tabs.setCurrentIndex(3 if kind == "lsv_curve" else 4)
        self._show_analysis_options(tab)

    @staticmethod
    def _cp_run_summary(run: CPRun) -> CPRunSummary:
        return (
            run.summary
            if isinstance(run.summary, CPRunSummary)
            else analyze_cp_run(run)
        )

    def _cp_summaries(self, runs) -> dict[str, CPRunSummary]:
        return {
            run.run_id: self._cp_run_summary(run)
            for run in runs
        }

    def _create_concat_cp_tab(self, runs) -> PlotTab:
        runs = list(runs)
        options = self.analysis_panel.options()
        summaries = self._cp_summaries(runs)
        order, ranges = normalize_cp_concat_config(
            runs,
            summaries,
            order=[run.run_id for run in runs],
        )
        spec = PlotSpec(
            kind="cp_capacity",
            run_ids=order,
            normalization=options["normalization"],
            target_voltage=options["target_voltage"],
            selected_scan_rate=options["selected_scan_rate"],
            fit_model=options["fit_model"],
            preset=self._project_active_preset
            or self.settings_service.active_preset,
            renumber_cycles=options.get("renumber_cycles", False),
            show_legend=options.get("show_legend", True),
            show_axes=options.get("show_axes", True),
            annotations=options.get("annotations", True),
            analysis_options={
                "complete_holds": bool(options.get("complete_holds", True)),
                "include_holds": bool(options.get("include_holds", False)),
                "cp_display_unit": "auto",
                "cp_concat_enabled": True,
                "cp_concat_order": order,
                "cp_concat_ranges": ranges,
                "cp_concat_cycle_mode": "sequential",
            },
        )
        return self._add_plot_tab(spec)

    def _sync_cp_concat_spec(self, spec: PlotSpec) -> None:
        """Prune deleted files while keeping settings for temporarily hidden runs."""
        if spec.kind != "cp_capacity":
            return
        options = spec.analysis_options
        reference_run_id = options.get("capacity_percent_reference_run_id")
        configured = set(spec.run_ids)
        configured.update(options.get("cp_concat_order") or ())
        configured.update(options.get("cp_concat_ranges") or {})
        runs = [
            run for run in self.dataset.cp_runs if run.run_id in configured
        ]
        summaries = self._cp_summaries(runs)
        order, ranges = normalize_cp_concat_config(
            runs,
            summaries,
            order=spec.analysis_options.get("cp_concat_order"),
            ranges=spec.analysis_options.get("cp_concat_ranges"),
        )
        options["cp_concat_order"] = order
        options["cp_concat_ranges"] = ranges
        if reference_run_id and self.dataset.find_cp(reference_run_id) is None:
            options["capacity_percent_reference_run_id"] = ""
            options["capacity_percent_reference_cycle"] = None

    def _edit_cp_concat(self, tab=None):
        tab = tab if tab is not None else self._active_plot_tab()
        if not isinstance(tab, PlotTab) or tab.spec.kind != "cp_capacity":
            self.statusBar().showMessage(
                "请先打开一个 GCD 容量-循环图，再设置跨文件拼接", 5000
            )
            return
        by_id = {run.run_id: run for run in self.dataset.cp_runs}
        runs = [
            by_id[run_id]
            for run_id in tab.spec.run_ids
            if run_id in by_id
        ]
        if not runs:
            self.statusBar().showMessage(
                "当前图没有可用于拼接的 CP 数据", 5000
            )
            return
        dialog = CPConcatDialog(
            runs,
            order=tab.spec.analysis_options.get("cp_concat_order"),
            ranges=tab.spec.analysis_options.get("cp_concat_ranges"),
            parent=self,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        order = dialog.order()
        ranges = dialog.ranges()
        options = tab.spec.analysis_options
        ordered_runs = iter(order)
        edited = set(order)
        prior_order = dict.fromkeys(options.get("cp_concat_order") or [])
        kept_order = [next(ordered_runs) if run_id in edited else run_id for run_id in prior_order]
        options["cp_concat_order"] = [*kept_order, *ordered_runs]
        options["cp_concat_ranges"] = {**(options.get("cp_concat_ranges") or {}), **ranges}
        message = "CP 拼接设置已更新"
        if options.get("capacity_percent_mode") == "unified":
            reference_run_id = str(
                options.get("capacity_percent_reference_run_id") or ""
            )
            reference_cycle = options.get(
                "capacity_percent_reference_cycle"
            )
            if reference_run_id:
                reference_run = by_id.get(reference_run_id)
                bounds = ranges.get(reference_run_id)
                if reference_run is None:
                    options["capacity_percent_reference_run_id"] = ""
                    options["capacity_percent_reference_cycle"] = None
                    message = (
                        "统一 100% 参考文件已从项目删除，参考设置已清除"
                    )
                elif bounds is not None:
                    try:
                        cycle_index = int(reference_cycle)
                    except (TypeError, ValueError, OverflowError):
                        cycle_index = None
                    if (
                        cycle_index is None
                        or not bounds["start"] <= cycle_index <= bounds["end"]
                    ):
                        summary = self._cp_run_summary(reference_run)
                        first = next(
                            (
                                cycle.index
                                for cycle in summary.cycles
                                if bounds["start"]
                                <= cycle.index
                                <= bounds["end"]
                            ),
                            None,
                        )
                        options["capacity_percent_reference_cycle"] = first
                        if first is not None:
                            message = (
                                "统一 100% 参考循环已调整为新范围内"
                                "的第一个循环"
                            )
                        else:
                            message = (
                                "统一 100% 参考文件在新范围内没有循环，"
                                "参考循环已清除"
                            )
        tab.redraw()
        if self.options_panel.tab is tab:
            self.options_panel.refresh_cp_concat_controls()
            concat_checkbox = self.options_panel.controls.get(
                "cp_concat_enabled"
            )
            if concat_checkbox is not None and not concat_checkbox.isChecked():
                concat_checkbox.setChecked(True)
        self._mark_dirty()
        if message.startswith("统一"):
            self.statusBar().showMessage(message, 8000)
        else:
            self.statusBar().showMessage(message)

    def _show_analysis_options(self, tab):
        self._bind_options_panel(tab)
        self.log_dock.show()

    def _detach_options_panel(self):
        if self._options_dialog is not None:
            self._options_dialog.raise_()
            self._options_dialog.activateWindow()
            return
        self._options_saved_sizes = self.bottom_splitter.sizes()
        placeholder = QWidget()
        placeholder.setMinimumWidth(self.options_panel.minimumWidth())
        layout = QVBoxLayout(placeholder)
        hint = QLabel("当前图选项已在独立窗口中打开")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        back = QPushButton("返回工作区")
        back.setProperty("secondary", True)
        layout.addWidget(back)
        layout.addStretch(1)
        self.bottom_splitter.replaceWidget(2, placeholder)
        self._options_placeholder = placeholder
        dialog = self._options_shell
        if dialog is None:
            dialog = QDialog(self, Qt.Window)
            dialog.setWindowTitle("当前图选项")
            fit_dialog(dialog, 620, 720, min_width=400, min_height=350)
            dialog_layout = QVBoxLayout(dialog)
            dialog_layout.setContentsMargins(0, 0, 0, 0)
            dialog.finished.connect(self._restore_options_panel)
            self._options_shell = dialog
        dialog_layout = dialog.layout()
        dialog_layout.addWidget(self.options_panel)
        self.options_panel.show()
        self._options_dialog = dialog
        back.clicked.connect(dialog.close)
        dialog.show()
        self._refresh_options_tab_bar()
        QTimer.singleShot(0, lambda: self._refresh_options_tab_bar() if isValid(self) else None)

    def _refresh_options_tab_bar(self):
        if not isValid(self.options_panel):
            return
        bar = self.options_panel.pages.tabBar()
        self.options_panel.refresh_detach_tab_bar()
        previous = self.liquid_tab_bars[2]
        if not isValid(previous) or not isValid(previous.bar) or previous.bar is not bar:
            if isValid(previous):
                previous.animation.stop()
                previous.deleteLater()
            self.liquid_tab_bars[2] = LiquidTabs(bar, self.glass_manager)
        self.combo_registry.watch(self.options_panel)

    def _restore_options_panel(self, *_):
        dialog = self._options_dialog
        if dialog is None:
            return
        self._options_dialog = None
        dialog.layout().removeWidget(self.options_panel)
        placeholder = self.bottom_splitter.replaceWidget(2, self.options_panel)
        self.options_panel.show()
        if placeholder is not None:
            placeholder.deleteLater()
        self._options_placeholder = None
        if self._options_saved_sizes:
            self.bottom_splitter.setSizes(self._options_saved_sizes)
        self._options_saved_sizes = None
        self._refresh_options_tab_bar()
        QTimer.singleShot(0, lambda: self._refresh_options_tab_bar() if isValid(self) else None)

    def _bind_options_panel(self, tab):
        self.options_panel.bind(tab)
        registry = getattr(self, "combo_registry", None)
        if registry is not None:
            # bind() rebuilds some fields synchronously; register them after
            # construction rather than waiting for a later ChildAdded scan.
            registry.watch(self.options_panel)

    def _on_analysis_options_applied(self, tab):
        options = {
            key: getattr(tab.spec, key)
            for key in (
                "target_voltage",
                "selected_scan_rate",
                "frequency_low",
                "frequency_high",
                "show_legend",
                "show_axes",
                "annotations",
            )
        }
        for key in ("complete_holds", "include_holds"):
            if key in tab.spec.analysis_options:
                options[key] = tab.spec.analysis_options[key]
        self.analysis_panel.set_options(options)
        self._mark_dirty()

    def _runs_for_plot(self, all_runs, run_ids: list[str] | None, kind: str):
        if run_ids is not None:
            selected = set(run_ids)
            return [run for run in all_runs if run.run_id in selected]
        selected_rows = set(self._selected_run_ids())
        if selected_rows:
            selected = [run for run in all_runs if run.run_id in selected_rows]
            if selected:
                return selected
        if self.dataset_model.check_kind == kind:
            visible = set(self.dataset_model.visible_run_ids(kind))
            return [run for run in all_runs if run.run_id in visible]
        return [run for run in all_runs if self._workspace_run_checked(run.run_id)]

    def _cv_runs_for_plot(self, run_ids: list[str] | None = None) -> list[CVRun]:
        return self._runs_for_plot(self.dataset.cv_runs, run_ids, "cv")

    def _eis_runs_for_plot(self, run_ids: list[str] | None = None) -> list[EISRun]:
        return self._runs_for_plot(self.dataset.eis_runs, run_ids, "eis")

    def _cp_runs_for_plot(self, run_ids: list[str] | None = None) -> list[CPRun]:
        return self._runs_for_plot(self.dataset.cp_runs, run_ids, "cp")

    def _eis_runs_for_fit(self) -> list[EISRun]:
        selected = [run for run in self.dataset.eis_runs if run.run_id in set(self._selected_run_ids())]
        if selected:
            return selected
        return self._eis_runs_for_plot()

    def _add_plot_tab(self, spec: PlotSpec) -> PlotTab:
        style = self._resolve_plot_style(spec.preset)
        tab = PlotTab(
            spec,
            style,
            self.dataset,
            fits=self.fits,
            metrics=self.metrics,
            color_config=self.settings_service.color_config,
            user_presets=self._available_plot_presets(),
            text_values=self.settings_service.resolve_text_preset(),
            glass_manager=self.glass_manager,
        )
        tab.message.connect(self.statusBar().showMessage)
        tab.rendered.connect(self._on_plot_rendered)
        tab.warning_reported.connect(self._report_plot_warnings)
        tab.preset_changed.connect(self._on_tab_preset_changed)
        tab.data_requested.connect(self._edit_plot_data)
        tab.plot_changed.connect(lambda *_: self._mark_dirty())
        index = self.tabs.addTab(tab, self._plot_tab_title(spec))
        self.tabs.setTabToolTip(index, self._plot_tab_tooltip(spec))
        self.tabs.setCurrentIndex(index)
        self._update_tab_actions()
        self._update_plot_contexts()
        self._refresh_preset_combo()
        self._mark_dirty()
        self._report_plot_warnings(tab)
        return tab

    def _update_plot_tab_label(self, tab: PlotTab) -> None:
        index = self.tabs.indexOf(tab)
        if index >= 0:
            self.tabs.setTabText(index, self._plot_tab_title(tab.spec))
            self.tabs.setTabToolTip(index, self._plot_tab_tooltip(tab.spec))
            self._tab_renamer._schedule_position()

    def _plot_tab_title(self, spec: PlotSpec) -> str:
        if spec.tab_name:
            return spec.tab_name
        runs = [self.dataset.find_run(run_id) for run_id in spec.run_ids]
        runs = [run for run in runs if run is not None]
        if len(runs) == 1:
            return f"{spec.label} · {abbreviate_name(runs[0].display_short_name, 22)}"
        if runs:
            first = abbreviate_name(runs[0].display_short_name, 16)
            return f"{spec.label} · {first} +{len(runs) - 1}"
        return spec.label

    def _plot_tab_tooltip(self, spec: PlotSpec) -> str:
        runs = [self.dataset.find_run(run_id) for run_id in spec.run_ids]
        names = [run.display_name for run in runs if run is not None]
        heading = f"{spec.tab_name}\n{spec.label}" if spec.tab_name else spec.label
        if not names:
            return heading
        visible = "；".join(names[:8])
        return f"{heading}\n{visible}" + (" …" if len(names) > 8 else "")

    def _active_plot_tab(self) -> PlotTab | None:
        widget = self.tabs.currentWidget()
        return widget if isinstance(widget, PlotTab) else None

    def _on_plot_rendered(self, tab: PlotTab) -> None:
        self._report_plot_warnings(tab)
        if tab is self._active_plot_tab():
            self.options_panel.refresh_axis_scale_labels()
            if self.options_panel.tab is tab:
                self.options_panel.refresh_axis_units()
                self.options_panel.refresh_unit_choices()
                self.options_panel.refresh_dynamic_units()
                registry = getattr(self, "combo_registry", None)
                if registry is not None:
                    # Unit/concatenation combos are recreated during redraw;
                    # install their opaque popup skin before the next open.
                    registry.watch(self.options_panel)

    def _report_plot_warnings(self, tab: PlotTab, extra: list[str] | None = None) -> None:
        current = dict.fromkeys([*tab.warnings, *(extra or ())])
        new = [message for message in current if message not in tab.reported_warnings]
        tab.reported_warnings = set(current)
        if not new:
            return
        title = self._plot_tab_title(tab.spec)
        for message in new:
            self.logger.warning("%s · %s", title, message)
        self._show_warning_popup(title, new)

    def _show_warning_popup(self, title: str, messages: list[str]) -> None:
        if not messages:
            return
        box = self._plot_warning_box
        if box is None:
            box = QMessageBox(QMessageBox.Icon.Warning, "分析与绘图警告", "", QMessageBox.StandardButton.Ok, self)
            box.setWindowModality(Qt.WindowModality.NonModal)
            box.setTextFormat(Qt.TextFormat.PlainText)
            self._plot_warning_box = box
        text = title + "\n" + "\n".join(messages)
        if box.isVisible():
            text = (box.detailedText() or box.text()) + "\n\n" + text
        lines = text.splitlines()
        box.setText("\n".join(lines[:10]) + ("\n其余警告见详细信息和底部日志。" if len(lines) > 10 else ""))
        box.setDetailedText(text if len(lines) > 10 else "")
        if not box.isVisible():
            box.show()

    def _close_tab(self, index: int) -> None:
        widget = self.tabs.widget(index)
        self._tab_renamer.cancel_for(widget)
        was_active = widget is not None and widget is self._active_plot_tab()
        self.tabs.removeTab(index)
        if was_active:
            self._bind_options_panel(self._active_plot_tab())
        if isinstance(widget, PlotTab) and widget in self._pending_redraw_tabs:
            self._pending_redraw_tabs.remove(widget)
        if widget is not None:
            widget.deleteLater()
            self._mark_dirty()
        self._update_tab_actions()

    def _close_current_tab(self) -> None:
        tab = self._active_plot_tab()
        if tab is None:
            return
        index = self.tabs.indexOf(tab)
        if index >= 0:
            self._close_tab(index)

    def _close_all_tabs_silent(self) -> None:
        self._tab_renamer.cancel_for()
        if self._plot_warning_box is not None:
            self._plot_warning_box.close()
        self._bind_options_panel(None)
        self._pending_redraw_tabs.clear()
        previous = self.tabs.blockSignals(True)
        try:
            while self.tabs.count():
                widget = self.tabs.widget(0)
                self.tabs.removeTab(0)
                if widget is not None:
                    widget.deleteLater()
        finally:
            self.tabs.blockSignals(previous)
        self._sync_tree_checks(None)
        self._update_tab_actions()

    def _update_tab_actions(self) -> None:
        self.close_tab_action.setEnabled(self._active_plot_tab() is not None)
        self.close_plots_action.setEnabled(self.tabs.count() > 0)
        self.plot_data_action.setEnabled(self._active_plot_tab() is not None)

    def close_all_plots(self) -> None:
        had_tabs = self.tabs.count() > 0
        self._close_all_tabs_silent()
        if had_tabs:
            self._mark_dirty()

    def _on_tab_changed(self, index: int) -> None:
        active = self._active_plot_tab()
        self._sync_tree_checks(active)
        self._bind_options_panel(active)
        self._update_tab_actions()
        tab = self.tabs.widget(index)
        if not isinstance(tab, PlotTab):
            self._refresh_preset_combo()
            return
        self._refresh_preset_combo()
        self.analysis_panel.set_options(
            {
                "normalization": tab.spec.normalization,
                "target_voltage": tab.spec.target_voltage,
                "selected_scan_rate": tab.spec.selected_scan_rate,
                "frequency_low": tab.spec.frequency_low,
                "frequency_high": tab.spec.frequency_high,
                "fit_model": tab.spec.fit_model,
                "renumber_cycles": tab.spec.renumber_cycles,
                "show_legend": tab.spec.show_legend,
                "show_axes": tab.spec.show_axes,
                "annotations": tab.spec.annotations,
                "complete_holds": tab.spec.analysis_options.get("complete_holds", True),
                "include_holds": tab.spec.analysis_options.get("include_holds", False),
            }
        )
        if tab.dirty:
            self._redraw_tab(tab)

    def _apply_plot_context(self, tab: PlotTab) -> None:
        tab.update_context(
            self.dataset,
            fits=self.fits,
            metrics=self.metrics,
            color_config=self.settings_service.color_config,
            user_presets=self._available_plot_presets(),
            text_values=self.settings_service.resolve_text_preset(),
        )

    def _tab_is_open(self, tab: PlotTab) -> bool:
        return any(self.tabs.widget(index) is tab for index in range(self.tabs.count()))

    def _mark_tab_dirty(self, tab: PlotTab) -> None:
        tab.mark_dirty()
        if tab not in self._pending_redraw_tabs:
            self._pending_redraw_tabs.append(tab)

    def _mark_all_tabs_dirty(self) -> None:
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if isinstance(tab, PlotTab):
                self._mark_tab_dirty(tab)

    def _redraw_tab(self, tab: PlotTab) -> None:
        if not self._tab_is_open(tab):
            if tab in self._pending_redraw_tabs:
                self._pending_redraw_tabs.remove(tab)
            return
        self._apply_plot_context(tab)
        tab.redraw()
        if tab in self._pending_redraw_tabs:
            self._pending_redraw_tabs.remove(tab)

    def _flush_pending_tabs(self) -> None:
        """Draw only the visible tab; hidden dirty tabs wait for activation."""
        current = self._active_plot_tab()
        for tab in list(self._pending_redraw_tabs):
            if not self._tab_is_open(tab):
                self._pending_redraw_tabs.remove(tab)
                continue
            if tab is current:
                self._redraw_tab(tab)

    def _redraw_all_tabs(self) -> None:
        """Mark every tab stale and immediately draw the visible one."""
        self._mark_all_tabs_dirty()
        self._flush_pending_tabs()

    def _update_plot_contexts(self) -> None:
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if isinstance(tab, PlotTab):
                self._apply_plot_context(tab)

    def _prune_tab_specs(self) -> None:
        """Drop removed runs from existing plot tabs without changing selection."""
        valid = {run.run_id for run in self.dataset.all_runs()}
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if not isinstance(tab, PlotTab):
                continue
            tab.spec.run_ids = [run_id for run_id in tab.spec.run_ids if run_id in valid]
            tab.spec.cycle_selection = {
                run_id: list(cycles)
                for run_id, cycles in tab.spec.cycle_selection.items()
                if run_id in valid
            }
            tab.spec.legend_templates = {
                run_id: template
                for run_id, template in tab.spec.legend_templates.items()
                if run_id in valid
            }
            self._sync_cp_concat_spec(tab.spec)
            self._update_plot_tab_label(tab)
        active = self._active_plot_tab()
        if active is not None and self.options_panel.tab is active:
            self.options_panel.refresh_cp_concat_controls()

    def _on_options_changed(self) -> None:
        tab = self._active_plot_tab()
        if tab is None:
            return
        options = self.analysis_panel.options()
        tab.spec.normalization = options["normalization"]
        tab.spec.target_voltage = options["target_voltage"]
        tab.spec.selected_scan_rate = options["selected_scan_rate"]
        tab.spec.frequency_low = options["frequency_low"]
        tab.spec.frequency_high = options["frequency_high"]
        tab.spec.fit_model = options["fit_model"]
        tab.spec.renumber_cycles = bool(options.get("renumber_cycles", False))
        tab.spec.show_legend = bool(options.get("show_legend", True))
        tab.spec.show_axes = bool(options.get("show_axes", True))
        tab.spec.annotations = bool(options.get("annotations", True))
        if tab.spec.kind.startswith("cp_"):
            tab.spec.analysis_options["complete_holds"] = bool(
                options.get("complete_holds", True)
            )
            tab.spec.analysis_options["include_holds"] = bool(
                options.get("include_holds", False)
            )
        if tab.spec.kind.startswith("eis_") and self.fits:
            tab.spec.fit_enabled = True
        self._mark_tab_dirty(tab)
        self._mark_dirty()
        self._redraw_timer.start()

    def fit_selected_eis(self) -> None:
        if getattr(self, "_fitting", False) or not self.analysis_panel.validate_frequency():
            return
        runs = self._eis_runs_for_fit()
        if not runs:
            QMessageBox.information(self, "没有 EIS 数据", "请先导入或勾选 EIS 数据")
            return
        options = self.analysis_panel.options()
        snapshot = copy.deepcopy(self.dataset)
        self._fitting = True
        self.statusBar().showMessage("正在后台拟合，可继续查看图表…")
        run_ids = [run.run_id for run in runs]
        self.eis_fit_action.setEnabled(False)
        self._run_task(lambda: fit_eis_runs(snapshot, run_ids, model=options["fit_model"],
                       frequency_low=options["frequency_low"], frequency_high=options["frequency_high"]),
                       lambda computed: self._apply_fits(computed, run_ids, options),
                       cleanup=self._finish_fitting)

    def _finish_fitting(self):
        self._fitting = False
        self.eis_fit_action.setEnabled(True)

    def _apply_fits(self, computed, run_ids, options):
        runs = [run for run in self.dataset.eis_runs if run.run_id in run_ids]
        computed = {key: fit for key, fit in computed.items() if self.dataset.find_eis(key)}
        errors = []
        if not computed:
            QMessageBox.critical(self, "拟合失败", "\n".join(errors) or "没有可用的拟合结果")
            return
        for run_id, fit in computed.items():
            self.fits[run_id] = fit
            run = self.dataset.find_eis(run_id)
            if run is not None:
                run.summary = metrics_from_fit(run, fit, run.summary)
                self.metrics[run_id] = run.summary
        self._refresh_model_and_panel()
        self._update_plot_contexts()
        # Create or refresh a fit plot.
        fit_tab = next(
            (self.tabs.widget(i) for i in range(self.tabs.count())
             if isinstance(self.tabs.widget(i), PlotTab) and self.tabs.widget(i).spec.kind == "eis_fit"),
            None,
        )
        if fit_tab is None:
            spec = PlotSpec(
                kind="eis_fit",
                run_ids=[run.run_id for run in runs],
                normalization=options["normalization"],
                fit_model=options["fit_model"],
                fit_enabled=True,
                frequency_low=options["frequency_low"],
                frequency_high=options["frequency_high"],
                preset=self._project_active_preset or self.settings_service.active_preset,
            )
            self._add_plot_tab(spec)
        else:
            fit_tab.spec.run_ids = [run.run_id for run in runs]
            fit_tab.spec.normalization = options["normalization"]
            fit_tab.spec.frequency_low = options["frequency_low"]
            fit_tab.spec.frequency_high = options["frequency_high"]
            self._update_plot_tab_label(fit_tab)
            fit_tab.redraw()
            self.tabs.setCurrentWidget(fit_tab)
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if isinstance(tab, PlotTab) and tab.spec.kind.startswith("eis_"):
                tab.spec.fit_enabled = True
        self._redraw_all_tabs()
        self._mark_dirty()
        self.statusBar().showMessage(f"EIS 拟合完成：{len(computed)} 个数据")

    # ------------------------------------------------------------------
    # Presets
    # ------------------------------------------------------------------
    def _refresh_preset_combo(self) -> None:
        self.preset_combo.blockSignals(True)
        current = self._project_active_preset or self.settings_service.active_preset
        tab = self._active_plot_tab()
        if tab is not None:
            current = tab.spec.preset
        self.preset_combo.clear()
        presets = self._available_plot_presets()
        for name in preset_names(presets):
            label = preset_label(name, presets)
            self.preset_combo.addItem(label, name)
            self.preset_combo.setItemData(self.preset_combo.count() - 1, label, Qt.ToolTipRole)
        index = self.preset_combo.findData(current)
        if index >= 0:
            self.preset_combo.setCurrentIndex(index)
        self.preset_combo.setToolTip(preset_label(current, presets))
        self.preset_combo.blockSignals(False)

    def _on_toolbar_preset_changed(self, index: int) -> None:
        name = self.preset_combo.itemData(index)
        if not name:
            return
        self.preset_combo.setToolTip(preset_label(name, self._available_plot_presets()))
        style = self._resolve_plot_style(name)
        tab = self._active_plot_tab()
        self._set_active_plot_preset(name)
        if tab is not None:
            tab.set_style(style, clear_overrides=False)
            self._mark_dirty()
        applied_name = tab.spec.preset if tab is not None else name
        self.statusBar().showMessage(
            f"已应用预设: {preset_label(applied_name, self._available_plot_presets())}"
        )

    def _on_tab_preset_changed(self, tab: PlotTab, name: str) -> None:
        style = self._resolve_plot_style(name)
        tab.set_style(style, clear_overrides=False)
        self._set_active_plot_preset(name)
        self._refresh_preset_combo()
        self._mark_dirty()
        self.statusBar().showMessage(
            f"已应用预设: {preset_label(tab.spec.preset, self._available_plot_presets())}"
        )

    def edit_current_plot_style(self) -> None:
        """Open the non-destructive quick editor for the active plot only."""
        tab = self._active_plot_tab()
        if tab is None:
            self.statusBar().showMessage("请先打开一个图")
            return
        seed_style = tab.base_style.with_overrides(tab.spec.overrides)
        dialog = QuickStyleDialog(
            seed_style,
            preset_label(tab.spec.preset, self._available_plot_presets()),
            self,
            base_style=tab.base_style,
        )
        if hasattr(dialog, "set_plot_flags"):
            dialog.set_plot_flags(tab.spec.show_legend, tab.spec.annotations)
        dialog.apply_requested.connect(
            lambda overrides, target=tab: self._apply_quick_overrides(target, overrides)
        )
        dialog.save_requested.connect(
            lambda overrides, target=tab, dlg=dialog: self._save_quick_overrides(target, overrides, dlg)
        )
        dialog.exec()

    def _apply_quick_overrides(self, tab: PlotTab, overrides: dict) -> None:
        tab.apply_overrides(overrides)
        self._mark_dirty()
        self.statusBar().showMessage("已应用到当前图（未写入配置）")

    def _save_quick_overrides(self, tab: PlotTab, overrides: dict, dialog: QuickStyleDialog) -> None:
        self._apply_quick_overrides(tab, overrides)
        style = tab.base_style.with_overrides(tab.spec.overrides)
        current_name = tab.spec.preset
        current_label = preset_label(current_name, self._available_plot_presets())
        user_presets = self.settings_service.user_presets

        box = QMessageBox(self)
        box.setWindowTitle("保存绘图预设")
        box.setText(f"当前预设：{current_label}\n请选择覆盖当前预设，或另存为新预设。")
        overwrite_button = box.addButton("覆盖当前预设", QMessageBox.ButtonRole.AcceptRole)
        save_as_button = box.addButton("另存为新预设...", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is None or (clicked is not overwrite_button and clicked is not save_as_button):
            return

        if clicked is overwrite_button:
            if current_name in BUILTIN_PRESETS and current_name not in user_presets:
                answer = QMessageBox.question(
                    self,
                    "覆盖内置预设",
                    "这会创建一个同名用户覆盖，不会修改代码中的内置默认值。\n"
                    "删除该用户覆盖后会恢复内置样式，是否继续？",
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
                label = f"{current_label}（用户覆盖）"
            else:
                answer = QMessageBox.question(
                    self,
                    "确认覆盖",
                    f"确定覆盖预设“{current_label}”？",
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
                label = user_presets.get(current_name, {}).get("label", current_label)
            self.settings_service.save_preset(current_name, style, label)
            saved_name = current_name
        else:
            default_name = f"{current_name}-custom" if current_name in BUILTIN_PRESETS else f"{current_name}-copy"
            name, ok = QInputDialog.getText(self, "另存为新预设", "预设名称:", text=default_name)
            if not ok or not name.strip():
                return
            saved_name = name.strip()
            if saved_name in BUILTIN_PRESETS:
                QMessageBox.warning(self, "名称冲突", "内置预设名称不能占用，请使用其他名称。")
                return
            if saved_name in user_presets:
                answer = QMessageBox.question(
                    self,
                    "确认覆盖",
                    f"用户预设“{saved_name}”已存在，是否覆盖？",
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            self.settings_service.save_preset(saved_name, style, saved_name)

        saved_style = self.settings_service.resolve_style(saved_name)
        if saved_name in self._project_styles:
            self._project_styles[saved_name] = {**self._project_styles[saved_name], **saved_style.to_dict()}
        tab.set_style(saved_style, clear_overrides=True)
        self._refresh_preset_combo()
        self.settings_service.set_active_preset(saved_name)
        dialog.accept()
        self._mark_dirty()
        self.statusBar().showMessage(f"绘图预设已保存：{saved_name}")

    def _apply_preset_to_all(self) -> None:
        name = self.preset_combo.currentData()
        if not name:
            return
        style = self._resolve_plot_style(name)
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if isinstance(tab, PlotTab):
                tab.set_style(style, clear_overrides=False)
        self._set_active_plot_preset(name)
        if self.tabs.count():
            self._mark_dirty()
        self.statusBar().showMessage("预设已应用到全部图表")

    def edit_current_style(self) -> None:
        tab = self._active_plot_tab()
        style = tab.style if tab else self.settings_service.resolve_style()
        dialog = StyleEditorDialog(style, self)
        if dialog.exec() != QDialog.Accepted:
            return
        edited = dialog.edited_style()
        name, ok = QInputDialog.getText(
            self,
            "保存预设",
            "预设名称:",
            text=style.name if style.name not in BUILTIN_PRESETS else f"{style.name}-custom",
        )
        if not ok or not name.strip():
            return
        name = name.strip()
        edited.name = name
        self.settings_service.save_preset(name, edited, name)
        if name in self._project_styles:
            self._project_styles[name] = {**self._project_styles[name], **edited.to_dict()}
        self._refresh_preset_combo()
        for index in range(self.tabs.count()):
            widget = self.tabs.widget(index)
            if isinstance(widget, PlotTab) and widget is self._active_plot_tab():
                widget.set_style(edited)
        if tab is not None:
            self._mark_dirty()
        self.statusBar().showMessage(f"预设已保存: {name}")

    def open_preset_manager(self) -> None:
        PresetManagerDialog(self.settings_service, self).exec()
        self._refresh_preset_combo()
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if not isinstance(tab, PlotTab):
                continue
            resolved = self.settings_service.resolve_style(tab.spec.preset)
            if tab.base_style.to_dict() != resolved.to_dict():
                tab.set_style(resolved, clear_overrides=False)
        self._apply_text_preset_to_all()
        self._update_plot_contexts()

    def _apply_text_preset_to_all(self) -> None:
        values = self.settings_service.resolve_text_preset()
        self.dataset_model.refresh_auto_labels(values)
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if isinstance(tab, PlotTab):
                tab.set_text_values(values, redraw=False)
        self._redraw_all_tabs()

    # ------------------------------------------------------------------
    # Settings / project / export
    # ------------------------------------------------------------------
    def open_settings(self) -> None:
        previous = {key: dict(self.settings_service.settings.get(key, {}))
                    for key in ("analysis", "eis", "colors")}
        dialog = SettingsDialog(
            self.settings_service.settings,
            self,
            themes=self.settings_service.available_themes(),
        )
        if dialog.exec() == QDialog.Accepted:
            values = dialog.values()
            scientific_changed = any(previous[section].get(key) != value
                                     for section in previous
                                     for key, value in values.get(section, {}).items())
            if scientific_changed:
                self._project_analysis = None
            self.settings_service.settings["analysis"] = {
                **self.settings_service.settings.get("analysis", {}),
                **values["analysis"],
            }
            self.settings_service.settings["eis"] = {
                **self.settings_service.settings.get("eis", {}),
                **values["eis"],
            }
            self.settings_service.settings["colors"] = {
                **self.settings_service.settings.get("colors", {}),
                **values.get("colors", {}),
            }
            self.settings_service.settings["ui"] = {
                **self.settings_service.settings.get("ui", {}),
                **values.get("ui", {}),
            }
            self._ui_scale = _safe_ui_scale(self.settings_service.ui_state.get("scale", 1.0))
            self._ui_theme = normalize_theme(
                self.settings_service.ui_state.get("theme", "default"),
                self.settings_service.theme_ids(),
            )
            self._apply_ui_scale()
            self._refresh_glass_settings()
            self.tree.viewport().update()
            self.settings_service.save()
            if scientific_changed:
                self.results_panel.update_dataset(
                    self.dataset,
                    selected_run_ids=self._selected_run_ids(),
                    visible_run_ids=self.dataset_model.visible_run_ids(),
                )
                self.analysis_panel.set_options(
                    {
                        "normalization": self.active_analysis.get("default_normalization", "none"),
                        "fit_model": self.settings_service.eis.get("fit_model", "auto"),
                    }
                )
            if scientific_changed and not self.dataset.is_empty:
                diagnostics = refresh_analysis(
                    self.dataset,
                    AnalysisSettings(
                        outlier_count=int(self.active_analysis.get("outlier_count", 1)),
                        sensitivity_factor=float(self.active_analysis.get("sensitivity_factor", 10.0)),
                        segmentation=str(self.active_analysis.get("segmentation", "robust")),
                        outlier_method=str(self.active_analysis.get("outlier_method", "trim")),
                        outlier_z=float(self.active_analysis.get("outlier_z", 3.0)),
                    ),
                    force=True,
                )
                for message in diagnostics:
                    self.logger.warning(message)
                self._show_warning_popup("重新分析", diagnostics)
                self.metrics = {run.run_id: run.summary for run in self.dataset.eis_runs if run.summary is not None}
                self._refresh_model_and_panel()
                self._redraw_all_tabs()
                self._mark_dirty()
            self.statusBar().showMessage("设置已保存")

    def save_project(self) -> bool:
        """Save to the current .cvproj path, or prompt for one on first save."""
        if self.dataset.is_empty:
            QMessageBox.information(self, "没有数据", "当前没有可保存的数据")
            return False
        if self._background_busy():
            QMessageBox.information(self, "任务进行中", "请等待当前后台任务结束后再保存项目")
            return False
        if self.dataset.path is None:
            return self.save_project_as()
        return self._write_project(Path(self.dataset.path))

    def save_project_as(self) -> bool:
        if self.dataset.is_empty:
            QMessageBox.information(self, "没有数据", "当前没有可保存的数据")
            return False
        if self._background_busy():
            QMessageBox.information(self, "任务进行中", "请等待当前后台任务结束后再保存项目")
            return False
        current = self.dataset.path
        if current is not None:
            default_name = str(current)
        else:
            directory = str(self.settings_service.settings.get("app", {}).get("last_directory", ""))
            filename = f"{self.dataset.name or 'cvanalysis'}.cvproj"
            default_name = str(Path(directory) / filename) if directory else filename
        path, _ = QFileDialog.getSaveFileName(
            self,
            "项目另存为",
            default_name,
            "CVAnalysis 项目 (*.cvproj);;JSON (*.json)",
        )
        if not path:
            return False
        output = Path(path)
        if not output.suffix:
            output = output.with_suffix(".cvproj")
        return self._write_project(output)

    def _write_project(self, path: Path) -> bool:
        specs = []
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if isinstance(tab, PlotTab):
                specs.append(tab.spec)
        try:
            save_project_file(
                path,
                self.dataset,
                name=self.dataset.name,
                visible_runs=self._workspace_checks,
                cycle_selection=self._workspace_cycles,
                plots=specs,
                active_plot=max(0, self.tabs.currentIndex()),
                analysis_settings=self.active_analysis,
                fits=self.fits,
                styles={**copy.deepcopy(self._project_styles),
                        **{name: self._resolve_plot_style(name).to_dict()
                           for name in {spec.preset for spec in specs} if name not in self._project_styles}},
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "保存失败", str(exc))
            return False
        self.dataset.path = Path(path)
        self._remember_directory(path)
        self._mark_clean()
        self.statusBar().showMessage(f"项目已保存: {path}")
        return True

    def _remember_directory(self, path: Path) -> None:
        try:
            self.settings_service.settings.setdefault("app", {})["last_directory"] = str(path.parent)
            self.settings_service.save()
        except Exception:  # noqa: BLE001
            self.logger.exception("保存最近目录失败")

    def _remember_collage_layout(self, path: str | Path) -> None:
        """Track a layout file in the recent list used by the entry dialog."""
        try:
            text = str(Path(path))
            app = self.settings_service.settings.setdefault("app", {})
            recent = app.get("recent_collage_layouts")
            values = [value for value in recent if isinstance(value, str)] if isinstance(recent, list) else []
            app["recent_collage_layouts"] = [text, *[value for value in values if value != text]][:10]
            app["last_collage_directory"] = str(Path(text).parent)
            self.settings_service.save()
        except Exception:  # noqa: BLE001
            self.logger.exception("保存最近拼图排版失败")

    def close_project(self) -> bool:
        """Close the current project and return to an empty workspace."""
        if not self._project_has_content():
            return True
        if self._background_busy():
            QMessageBox.information(
                self,
                "任务进行中",
                "请等待当前后台任务结束后再关闭项目",
            )
            return False
        if not self._confirm_discard_changes("关闭当前项目"):
            return False
        self._reset_project_state()
        return True

    def _reset_project_state(self) -> None:
        """Reset project-scoped state while preserving application settings."""
        self._resetting_project = True
        try:
            self._redraw_timer.stop()
            self._pending_redraw_tabs.clear()
            self._close_all_tabs_silent()
            self.dataset = Dataset()
            self._workspace_checks.clear()
            self._workspace_cycles.clear()
            self.fits = {}
            self.metrics = {}
            self._project_analysis = None
            self._project_styles = {}
            self._project_active_preset = None
            self.dataset_model.set_dataset(
                self.dataset,
                {},
                {},
                text_values=self.settings_service.resolve_text_preset(),
            )
            defaults = {
                "normalization": self.active_analysis.get("default_normalization", "none"),
                "fit_model": self.settings_service.eis.get("fit_model", "auto"),
            }
            self.analysis_panel.reset_for_empty(defaults)
            self.results_panel.update_dataset(self.dataset)
            self._update_file_details([])
            self._refresh_preset_combo()
        finally:
            self._resetting_project = False
        self._mark_clean()
        self._update_tab_actions()
        self._update_project_actions()
        self.statusBar().showMessage("项目已关闭")

    def open_collage(self) -> None:
        """Choose a saved layout or new projects, then open the collage editor."""
        if self._background_busy():
            QMessageBox.information(self, "任务进行中", "请等待当前后台任务结束后再创建拼图")
            return
        if self._collage_editor is not None and isValid(self._collage_editor):
            self._collage_editor.show()
            self._collage_editor.raise_()
            self._collage_editor.activateWindow()
            return
        entry = CollageEntryDialog(self.settings_service, parent=self)
        if entry.exec() != QDialog.Accepted:
            return
        layout_file = entry.layout_file()
        paths = [str(path) for path in entry.project_paths()]
        if not paths and (layout_file is None or not layout_file.panels):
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
        if layout_file is not None:
            self._remember_collage_layout(layout_file.path)
        if paths:
            self._remember_directory(Path(paths[0]))
        analysis = AnalysisSettings(
            **{
                key: value
                for key, value in self.active_analysis.items()
                if key in AnalysisSettings.__dataclass_fields__
            }
        )
        self._collage_progress = QProgressDialog("正在加载拼图项目...", None, 0, 0, self)
        self._collage_progress.setWindowModality(Qt.WindowModal)
        self._collage_progress.setMinimumDuration(0)
        self._collage_progress.show()

        def prepare():
            return load_collage_projects(
                paths,
                fallback_settings=analysis,
                user_presets=self._available_plot_presets(),
                color_config=self.settings_service.color_config,
                text_values=self.settings_service.resolve_text_preset(),
            )

        def apply(projects):
            self._close_collage_progress()
            for project in projects:
                for message in project.warnings:
                    self.logger.warning("拼图项目 %s：%s", project.name, message)
            if layout_file is None:
                editor = self._collage_editor_from_selection(projects)
                if editor is None:
                    return
            else:
                editor = self._collage_editor_from_layout(layout_file, projects)
                if editor is None:
                    return
            editor.message.connect(self.statusBar().showMessage)
            editor.warning_reported.connect(self._report_collage_warnings)
            editor.layout_saved.connect(self._remember_collage_layout)
            editor.finished.connect(lambda *_: self._clear_collage_editor(editor))
            editor.destroyed.connect(lambda *_: self._clear_collage_editor(editor))
            self._collage_editor = editor
            editor.show()
            editor.raise_()
            editor.activateWindow()

        def cleanup():
            self._close_collage_progress()

        self._run_task(prepare, apply, cleanup)

    def _collage_editor_from_selection(self, projects) -> CollageEditorDialog | None:
        """New layout: pick plot tabs from the freshly loaded projects."""
        available = [project for project in projects if project.available]
        if not available:
            details = [
                f"{project.name}：{project.error or '没有可用的图'}"
                for project in projects
            ]
            QMessageBox.critical(
                self,
                "拼图项目加载失败",
                "没有可用的项目或图：\n\n" + "\n".join(details[:10]),
            )
            return None
        dialog = CollageSelectionDialog(
            projects,
            user_presets=self._available_plot_presets(),
            color_config=self.settings_service.color_config,
            text_values=self.settings_service.resolve_text_preset(),
            parent=self,
        )
        if dialog.exec() != QDialog.Accepted:
            return None
        sources = dialog.selected_sources()
        if not sources:
            return None
        return CollageEditorDialog([CollagePanel(source) for source in sources], parent=self)

    def _collage_editor_from_layout(self, layout_file, projects) -> CollageEditorDialog | None:
        """Saved layout: restore panels, blanks, numbering and page geometry."""
        panels, baseline_index, warnings = resolve_layout_panels(
            layout_file,
            projects,
            user_presets=self._available_plot_presets(),
            color_config=self.settings_service.color_config,
            text_values=self.settings_service.resolve_text_preset(),
        )
        if not panels:
            QMessageBox.critical(
                self,
                "排版为空",
                f"排版「{layout_file.path.name}」里没有任何面板，无法打开。",
            )
            return None
        for message in warnings:
            self.logger.warning("拼图排版：%s", message)
        placeholders = sum(1 for panel in panels if panel.is_placeholder)
        if placeholders:
            self.statusBar().showMessage(
                f"排版中有 {placeholders} 个面板缺失，已在原位置显示提示框",
                8000,
            )
        return CollageEditorDialog(
            panels,
            layout=layout_file.layout,
            layout_path=layout_file.path,
            baseline_index=baseline_index,
            initial_warnings=warnings,
            export_settings=layout_file.export,
            parent=self,
        )

    def _close_collage_progress(self) -> None:
        progress = self._collage_progress
        self._collage_progress = None
        if progress is not None:
            progress.close()
            progress.deleteLater()

    def _clear_collage_editor(self, editor) -> None:
        if self._collage_editor is editor:
            self._collage_editor = None

    def _report_collage_warnings(self, messages) -> None:
        messages = [str(message) for message in messages if str(message).strip()]
        if not messages:
            return
        for message in messages:
            self.logger.warning("拼图 · %s", message)
        self._show_warning_popup("拼图", messages)

    def open_project(self) -> None:
        if self._background_busy():
            QMessageBox.information(self, "任务进行中", "请等待当前后台任务结束后再打开其他项目")
            return
        if not self._confirm_discard_changes("打开其他项目"):
            return
        path, _ = QFileDialog.getOpenFileName(self, "打开项目", "", "CVAnalysis 项目 (*.cvproj);;JSON (*.json)")
        if not path:
            return
        analysis = copy.deepcopy(self.active_analysis)
        def prepare():
            state = load_project(path)
            settings = state.analysis_settings or analysis
            diagnostics = refresh_analysis(
                state.dataset,
                AnalysisSettings(**{k: v for k, v in settings.items() if k in AnalysisSettings.__dataclass_fields__}),
            )
            return state, diagnostics

        def apply(result):
            try:
                state, diagnostics = result
                self._apply_project(state, path)
                for message in diagnostics:
                    self.logger.warning(message)
                self._show_warning_popup("项目分析", diagnostics)
            except Exception as exc:  # noqa: BLE001 - keep the running app alive
                self.logger.exception("应用项目失败")
                QMessageBox.critical(self, "打开项目失败", str(exc))

        self._run_task(prepare, apply)

    def _apply_project(self, state, path):
        self._loading_project = True
        try:
            self._project_analysis = state.analysis_settings or None
            self._project_styles = ({key: copy.deepcopy(value) for key, value in state.styles.items()
                                     if isinstance(key, str) and isinstance(value, dict)}
                                    if isinstance(state.styles, dict) else {})
            self._project_active_preset = None
            if state.plots:
                active = state.plots[max(0, min(state.active_plot, len(state.plots) - 1))].preset
                if active in self._project_styles and active not in preset_names(self.settings_service.user_presets):
                    self._project_active_preset = active
            if state.warnings:
                self.logger.warning("项目加载警告: %s", "; ".join(state.warnings))
                self._show_warning_popup("项目加载警告", state.warnings)
            self.dataset = state.dataset
            self.dataset.path = Path(path)
            self.fits.clear()
            self.metrics.clear()
            self.metrics = {run.run_id: run.summary for run in self.dataset.eis_runs if run.summary is not None}
            self.fits = state.fits
            for run in self.dataset.eis_runs:
                if run.run_id in self.fits:
                    run.summary = metrics_from_fit(run, self.fits[run.run_id], run.summary)
                    self.metrics[run.run_id] = run.summary
            self._close_all_tabs_silent()
            self._workspace_checks = dict(state.visible_runs)
            self._workspace_cycles = copy.deepcopy(state.cycle_selection)
            self.dataset_model.set_dataset(
                self.dataset,
                state.visible_runs,
                state.cycle_selection,
                text_values=self.settings_service.resolve_text_preset(),
            )
            self.tree.expandAll()
            for spec in state.plots:
                if spec.preset in self._project_styles:
                    spec.overrides = {**self._project_styles[spec.preset], **spec.overrides}
                self._add_plot_tab(spec)
            if state.active_plot < self.tabs.count():
                self.tabs.setCurrentIndex(state.active_plot)
            self._sync_tree_checks(self._active_plot_tab())
            self._update_plot_contexts()
        finally:
            self._loading_project = False
            self._dirty = False
            self._update_window_title()
        self.statusBar().showMessage(f"项目已打开: {path}")

    def export_current_plot(self) -> None:
        tab = self._active_plot_tab()
        if tab is None:
            QMessageBox.information(self, "没有图表", "请先创建一个图")
            return
        tab.export_plot()

    def export_analysis_csv(self) -> None:
        if self.dataset.is_empty:
            QMessageBox.information(self, "没有数据", "当前没有可导出的数据")
            return
        directory = QFileDialog.getExistingDirectory(self, "选择 CSV 导出目录")
        if not directory:
            return
        specs = [
            self.tabs.widget(index).spec
            for index in range(self.tabs.count())
            if isinstance(self.tabs.widget(index), PlotTab)
        ]
        try:
            warnings: list[str] = []
            written = export_analysis_csv(self.dataset, directory, fits=self.fits, plots=specs, warnings=warnings)
            self.statusBar().showMessage(f"已导出 {len(written)} 个 CSV 文件")
            warnings = list(dict.fromkeys(warnings))
            for message in warnings:
                self.logger.warning("CSV 导出 · %s", message)
            QMessageBox.information(self, "导出完成", "\n".join(str(path) for path in written))
            self._show_warning_popup("CSV 导出", warnings)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "导出失败", str(exc))

    # ------------------------------------------------------------------
    # Misc
    # ------------------------------------------------------------------
    def _mark_dirty(self) -> None:
        if self._loading_project or self._resetting_project or self._dirty:
            return
        self._dirty = True
        self._update_window_title()

    def _mark_clean(self) -> None:
        self._dirty = False
        self._update_window_title()

    def _project_has_content(self) -> bool:
        return (
            self.dataset.path is not None
            or not self.dataset.is_empty
            or self._dirty
        )

    def _update_project_actions(self) -> None:
        if hasattr(self, "close_project_action"):
            self.close_project_action.setEnabled(self._project_has_content())

    def _update_window_title(self) -> None:
        marker = "*" if self._dirty else ""
        if self.dataset.path is not None:
            self.setWindowTitle(f"{BASE_WINDOW_TITLE} — {marker}{self.dataset.path.name}")
        elif self._dirty:
            self.setWindowTitle(f"{BASE_WINDOW_TITLE} *")
        else:
            self.setWindowTitle(BASE_WINDOW_TITLE)
        self._update_project_actions()

    def _confirm_discard_changes(self, action: str) -> bool:
        if not self._dirty or self.dataset.is_empty:
            return True
        if os.environ.get("CVANALYSIS_DISABLE_SAVE_PROMPTS") == "1":
            return True
        answer = QMessageBox.question(
            self,
            "未保存的修改",
            f"当前项目有未保存的修改。\n是否在{action}前保存？",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )
        if answer == QMessageBox.Save:
            return self.save_project()
        return answer == QMessageBox.Discard

    def _background_busy(self) -> bool:
        return bool(self._tasks) or (
            self.import_thread is not None and self.import_thread.isRunning()
        )

    def _append_log(self, message: str, level: int = logging.INFO) -> None:
        if level >= logging.WARNING:
            color = theme_color("error")
            content = escape(message).replace("\n", "<br>")
            self.log_view.appendHtml(f'<span style="color: {color}">{content}</span>')
        else:
            self.log_view.appendPlainText(message)

    def _restore_ui_state(self) -> None:
        ui = self.settings_service.ui_state
        geometry = ui.get("geometry")
        # QMainWindow's saved dock graph is deliberately not restored: Qt6
        # can crash inside Qt6Widgets when a fixed/custom-title dock graph is
        # reapplied.  Window geometry, splitter sizes and column widths are
        # stored independently and preserve the useful workspace state.
        restore_enabled = not os.environ.get("CVANALYSIS_DISABLE_LAYOUT_RESTORE")
        if geometry and restore_enabled:
            try:
                if self.restoreGeometry(bytes.fromhex(geometry)):
                    self._ensure_window_visible()
            except Exception:
                pass
        self._restore_splitter_sizes(ui)
        self.log_dock.setFloating(False)
        self.addDockWidget(Qt.BottomDockWidgetArea, self.log_dock)
        dock_widths = ui.get("dock_widths")
        if isinstance(dock_widths, dict):
            QTimer.singleShot(0, lambda: self._apply_dock_widths(dock_widths))
        if ui.get("bottom_layout_version") != BOTTOM_LAYOUT_VERSION:
            QTimer.singleShot(0, self._reset_bottom_layout)
        widths = ui.get("column_widths", {})
        if isinstance(widths, dict):
            for key, columns in self._column_views().items():
                columns.restore(widths.get(key))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not getattr(self, "_initial_show_checked", False):
            self._initial_show_checked = True
            QTimer.singleShot(0, self._ensure_window_visible)

    def _apply_dock_widths(self, widths: dict) -> None:
        try:
            dataset_width = int(widths.get("dataset", self.dataset_dock.width()))
            analysis_width = int(widths.get("analysis", self.analysis_dock.width()))
        except (TypeError, ValueError):
            return
        dataset_width = max(180, min(600, dataset_width))
        analysis_width = max(280, min(600, analysis_width))
        self.resizeDocks(
            [self.dataset_dock, self.analysis_dock],
            [dataset_width, analysis_width],
            Qt.Horizontal,
        )

    def _ensure_window_visible(self) -> None:
        screens = QApplication.screens()
        if not screens:
            return
        frame = self.geometry()
        primary = QApplication.primaryScreen() or screens[0]
        available = primary.availableGeometry()
        for screen in screens:
            candidate = screen.availableGeometry()
            overlap = frame.intersected(candidate)
            if (
                frame.width() <= candidate.width()
                and frame.height() <= candidate.height()
                and overlap.width() >= 240
                and overlap.height() >= 180
            ):
                return
        width = min(max(900, frame.width()), available.width())
        height = min(max(600, frame.height()), available.height())
        self.resize(width, height)
        self.move(
            available.x() + max(0, (available.width() - width) // 2),
            available.y() + max(0, (available.height() - height) // 2),
        )

    def _column_views(self) -> dict[str, ViewColumns]:
        return {
            "dataset": self.dataset_columns,
            "cv_results": self.results_panel.cv_columns,
            "eis_results": self.results_panel.eis_columns,
            "cp_results": self.results_panel.cp_columns,
        }

    def _apply_default_splitters(self, *, force: bool = False) -> None:
        ui = self.settings_service.ui_state
        if force or not ui.get("dataset_splitter"):
            dataset_height = self.dataset_splitter.height() or 760
            self.dataset_splitter.setSizes(
                [max(180, int(dataset_height * 0.82)), max(90, int(dataset_height * 0.18))]
            )

    def _restore_splitter_sizes(self, ui: dict) -> None:
        sizes = ui.get("bottom_splitter")
        if isinstance(sizes, list) and len(sizes) >= 3 and all(
            isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in sizes
        ):
            self.bottom_splitter.setSizes(sizes[:3])
        dataset_sizes = ui.get("dataset_splitter")
        if isinstance(dataset_sizes, list) and len(dataset_sizes) >= 2:
            try:
                self.dataset_splitter.setSizes([int(value) for value in dataset_sizes])
            except Exception:
                pass

    def _save_ui_state(self) -> None:
        try:
            ui = self.settings_service.settings.setdefault("ui", {})
            ui["geometry"] = bytes(self.saveGeometry()).hex()
            # Dock graphs are no longer serialized; explicit geometry,
            # splitter sizes and column widths are sufficient and stable.
            ui["window_state"] = None
            ui["dataset_splitter"] = list(self.dataset_splitter.sizes())
            ui["analysis_splitter"] = None
            ui["bottom_splitter"] = list(self.bottom_splitter.sizes())
            ui["dock_widths"] = {
                "dataset": self.dataset_dock.width(),
                "analysis": self.analysis_dock.width(),
            }
            ui["bottom_layout_version"] = BOTTOM_LAYOUT_VERSION
            ui["column_widths"] = {key: columns.widths() for key, columns in self._column_views().items()}
            self.settings_service.save()
        except Exception:
            self.logger.exception("保存窗口状态失败")

    def reset_layout(self) -> None:
        for columns in self._column_views().values():
            columns.reset()
        self.dataset_dock.setFloating(False)
        self.analysis_dock.setFloating(False)
        self.log_dock.setFloating(False)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.dataset_dock)
        self.addDockWidget(Qt.RightDockWidgetArea, self.analysis_dock)
        self.addDockWidget(Qt.BottomDockWidgetArea, self.log_dock)
        self.dataset_dock.show()
        self.analysis_dock.show()
        self.log_dock.show()
        self.resizeDocks([self.dataset_dock, self.analysis_dock], [380, 380], Qt.Horizontal)
        self._reset_bottom_layout()
        QTimer.singleShot(0, lambda: self._apply_default_splitters(force=True))

    def _reset_bottom_layout(self):
        self.log_dock.show()
        bottom_height = max(220, min(320, int(self.height() * 0.30)))
        self.resizeDocks([self.log_dock], [bottom_height], Qt.Vertical)
        right = 460
        left_total = max(600, self.width() - right)
        results = max(330, min(int(left_total * 0.36), max(330, left_total - 260)))
        log = max(260, left_total - results)
        self.bottom_splitter.setSizes([results, log, right])

    def show_about(self) -> None:
        QMessageBox.about(
            self,
            "关于 CVAnalysis v2",
            "CVAnalysis v2\n\n"
            "分层架构：解析 / 分析 / 绘图 / 工作区 UI\n"
            "支持多文件 CV、扫速分析、EIS 自动指标与等效电路拟合、"
            "CP/GCD 充电放电容量与效率分析，以及日常/IEEE 绘图预设。\n\n"
            "原始算法与 v1 保持兼容，旧 config.json 会自动迁移。",
        )

    def _run_task(self, task, apply, cleanup=None):
        worker = TaskThread(task, self)
        self._tasks.append(worker)
        worker.completed.connect(apply)
        def report_failure(message):
            self.logger.error("任务失败：%s", message)
            self._show_warning_popup("任务失败", [message])
        worker.failed.connect(report_failure)
        def finished():
            self._tasks.remove(worker)
            if cleanup:
                cleanup()
            worker.deleteLater()
            if getattr(self, "_closing_tasks", False) and not self._tasks:
                self.close()
        worker.finished.connect(finished)
        worker.start()

    def closeEvent(self, event) -> None:
        if self._tasks:
            self._closing_tasks = True
            for worker in self._tasks:
                worker.requestInterruption()
            event.ignore()
            self.statusBar().showMessage("等待后台任务结束后关闭…")
            return
        if self.import_thread is not None and self.import_thread.isRunning():
            self.import_thread.requestInterruption()
            event.ignore()
            self.statusBar().showMessage("正在停止导入，任务结束后关闭窗口…")
            if not getattr(self, "_closing_after_import", False):
                self._closing_after_import = True
                self.import_thread.finished.connect(self.close)
            return
        if not self._confirm_discard_changes("退出"):
            event.ignore()
            return
        if self._options_dialog is not None:
            self._options_dialog.close()
        if self._plot_warning_box is not None:
            self._plot_warning_box.close()
        self._save_ui_state()
        super().closeEvent(event)
