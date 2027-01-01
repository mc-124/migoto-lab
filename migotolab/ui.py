"""PySide6 control panel for MigotoLab.

The render window is a separate wgpu/GLFW process.  This window owns the
variable editor, mesh visibility list, material controls, diagnostics and
export buttons, and talks to the renderer with UTF-8 JSON lines.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

from PySide6.QtCore import QProcess, QProcessEnvironment, QSettings, QTimer, Qt, Signal, QObject
from PySide6.QtGui import QColor, QFont, QPalette, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .environment import app_argv, is_frozen, preview_argv, project_root
from .ini_parser import IniProject, sanitize_filename
from .render_core import MATERIAL_MODE_LABELS, MATERIAL_MODES
from .runtime import Runtime
from .visibility import map_group_visibility


ROOT = project_root()


def apply_theme(app: QApplication) -> None:
    """Force a readable light palette regardless of the Windows dark-mode setting."""
    app.setStyle("Fusion")
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#f2f4f7"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#172033"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#f5f7fb"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#172033"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#e8ecf3"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#172033"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#2563eb"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#7b8798"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#172033"))
    app.setPalette(palette)


class RenderProcess(QObject):
    scene_received = Signal(dict)
    ready_received = Signal(dict)
    animation_received = Signal(dict)
    log_received = Signal(str, str)
    process_finished = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        self.process.readyReadStandardOutput.connect(self._read_stdout)
        self.process.readyReadStandardError.connect(self._read_stderr)
        self.process.finished.connect(self._finished)
        self.process.errorOccurred.connect(self._error)
        self._buffer = bytearray()
        self._stderr_tail = bytearray()
        self._intentional = False
        self.ini_path: Path | None = None

    def start(self, ini_path: Path) -> None:
        self.stop()
        self.ini_path = Path(ini_path).resolve()
        self._buffer.clear()
        self._stderr_tail.clear()
        self._intentional = False
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("PYTHONIOENCODING", "utf-8")
        environment.insert("PYTHONUTF8", "1")
        if not is_frozen():
            existing = environment.value("PYTHONPATH", "")
            environment.insert("PYTHONPATH", str(ROOT) + (os.pathsep + existing if existing else ""))
        environment.insert("MIGOTOLAB_UI_CHILD", "1")
        self.process.setProcessEnvironment(environment)
        self.process.setWorkingDirectory(str(Path(self.ini_path).parent))
        argv = preview_argv(self.ini_path)
        self.process.start(argv[0], argv[1:])

    def send(self, message: dict[str, Any]) -> bool:
        if self.process.state() != QProcess.ProcessState.Running:
            return False
        payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        self.process.write(payload)
        return True

    def stop(self) -> None:
        if self.process.state() == QProcess.ProcessState.NotRunning:
            return
        self._intentional = True
        self.send({"cmd": "quit"})
        if not self.process.waitForFinished(1800):
            self.process.terminate()
            if not self.process.waitForFinished(1200):
                self.process.kill()
                self.process.waitForFinished(1000)

    def _read_stdout(self) -> None:
        self._buffer.extend(bytes(self.process.readAllStandardOutput()))
        while True:
            index = self._buffer.find(b"\n")
            if index < 0:
                break
            raw = bytes(self._buffer[:index])
            del self._buffer[: index + 1]
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except Exception:
                self.log_received.emit("预览进程输出: " + line[:500], "warning")
                continue
            event = message.get("event")
            if event == "scene":
                self.scene_received.emit(message)
            elif event == "animation_state":
                self.animation_received.emit(message)
            elif event == "ready":
                self.ready_received.emit(message)
            elif event == "log":
                self.log_received.emit(str(message.get("message", "")), str(message.get("level", "info")))
            elif event == "error":
                self.log_received.emit("预览错误: " + str(message.get("message", "")) + "\n" + str(message.get("traceback", "")), "error")
            else:
                self.log_received.emit(json.dumps(message, ensure_ascii=False)[:500], "debug")

    def _read_stderr(self) -> None:
        data = bytes(self.process.readAllStandardError()).decode("utf-8", "replace")
        self._stderr_tail.extend(data.encode("utf-8"))
        if len(self._stderr_tail) > 6000:
            del self._stderr_tail[:-6000]
        for line in data.splitlines():
            if line.strip():
                self.log_received.emit("[renderer stderr] " + line, "debug")

    def _finished(self, exit_code: int, _status=None) -> None:
        intentional = self._intentional
        self.process_finished.emit(exit_code)
        if not intentional and exit_code not in (0,):
            tail = self._stderr_tail.decode("utf-8", "replace")[-1500:]
            self.log_received.emit(f"渲染进程异常退出（{exit_code}）\n{tail}", "error")

    def _error(self, error) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self.log_received.emit(f"无法启动渲染进程: {self.process.errorString()}", "error")


class SubprocessRunner(QObject):
    output = Signal(str)
    finished = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self._read)
        self.process.finished.connect(self._finished)
        self._buffer = bytearray()
        self._label = ""

    def start(self, label: str, args: list[str]) -> None:
        self._label = label
        self._buffer.clear()
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert("PYTHONIOENCODING", "utf-8")
        environment.insert("PYTHONUTF8", "1")
        if not is_frozen():
            existing = environment.value("PYTHONPATH", "")
            environment.insert("PYTHONPATH", str(ROOT) + (os.pathsep + existing if existing else ""))
        self.process.setProcessEnvironment(environment)
        self.process.setWorkingDirectory(str(Path.home()))
        self.process.start(args[0], args[1:])
        self.output.emit(f"{label} 已启动…")

    def _read(self) -> None:
        self._buffer.extend(bytes(self.process.readAllStandardOutput()))
        while True:
            index = self._buffer.find(b"\n")
            if index < 0:
                break
            raw = bytes(self._buffer[:index])
            del self._buffer[: index + 1]
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self.output.emit(line)

    def _finished(self, exit_code: int, _status=None) -> None:
        tail = bytes(self._buffer).decode("utf-8", "replace").strip()
        if tail:
            self.output.emit(tail)
        self.finished.emit(exit_code)

    def running(self) -> bool:
        return self.process.state() == QProcess.ProcessState.Running

    def kill(self) -> None:
        if self.running():
            self.process.kill()
            self.process.waitForFinished(1000)


class MainWindow(QMainWindow):
    def __init__(self, initial_ini: str | None = None):
        super().__init__()
        app = QApplication.instance()
        if app is not None:
            apply_theme(app)
        self.setWindowTitle(f"MigotoLab v{__version__} — 3DMigoto MOD 预览与还原")
        self.resize(1180, 820)
        self.settings = QSettings("MigotoLab", "MigotoLab")
        self.project: IniProject | None = None
        self.ini_paths: list[Path] = []
        self.ini_path: Path | None = None
        self.sidecar_overrides: dict[str, str] = {}
        self.variable_rows: dict[str, tuple[QLabel, QLineEdit]] = {}
        self.last_variables: dict[str, Any] = {}
        self.groups: list[dict[str, Any]] = []
        self.checked_groups: set[str] = set()
        self.group_visibility_preferences: dict[str, bool] = {}
        self.group_key_by_id: dict[str, str] = {}
        self._loading = False
        self._updating_variable_widgets = False
        self._updating_groups = False
        self._last_ini_stat: tuple[int, int] | None = None
        self._last_overrides_stat: tuple[int, int] | None = None
        self._pending_ini_stat: tuple[int, int] | None = None
        self._last_export_dir: Path | None = None
        self._last_groups_fingerprint: tuple | None = None
        self._last_diagnostics_update = 0.0
        self._animation_ui_syncing = False
        self._desired_animation_playing = False
        self._renderer_ready = False

        self.render_process = RenderProcess(self)
        self.render_process.scene_received.connect(self._on_scene_event)
        self.render_process.ready_received.connect(self._on_ready_event)
        self.render_process.animation_received.connect(self._on_animation_state)
        self.render_process.log_received.connect(self._append_log)
        self.render_process.process_finished.connect(self._on_renderer_finished)
        self.export_runner = SubprocessRunner(self)
        self.export_runner.output.connect(lambda line: self._append_log(line, "info"))
        self.export_runner.finished.connect(self._on_export_finished)

        self._build_ui()
        self._build_timers()
        if initial_ini:
            self.load_ini_file(Path(initial_ini))
        else:
            self._append_log("点击“打开 MOD 文件夹…”选择一个包含 MOD INI 的文件夹开始。", "info")

    # ------------------------------------------------------------------- UI
    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(10, 8, 10, 8)
        main_layout.setSpacing(7)

        toolbar = QHBoxLayout()
        self.open_folder_button = QPushButton("打开 MOD 文件夹…")
        self.open_folder_button.clicked.connect(self._choose_folder)
        toolbar.addWidget(self.open_folder_button)
        toolbar.addWidget(QLabel("当前 INI:"))
        self.ini_combo = QComboBox()
        self.ini_combo.setMinimumWidth(260)
        self.ini_combo.currentIndexChanged.connect(self._ini_combo_changed)
        toolbar.addWidget(self.ini_combo, 1)
        self.reload_button = QPushButton("重载")
        self.reload_button.clicked.connect(self._manual_reload)
        toolbar.addWidget(self.reload_button)
        self.restart_preview_button = QPushButton("重启渲染窗")
        self.restart_preview_button.clicked.connect(self._restart_preview)
        toolbar.addWidget(self.restart_preview_button)
        self.show_preview_button = QPushButton("激活渲染窗")
        self.show_preview_button.setToolTip("渲染窗是独立窗口；若被遮挡，请点击 Windows 任务栏中的 “MigotoLab 预览”。")
        self.show_preview_button.clicked.connect(self._hint_preview_window)
        toolbar.addWidget(self.show_preview_button)
        main_layout.addLayout(toolbar)

        path_row = QHBoxLayout()
        self.path_label = QLabel("未打开 MOD")
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.path_label.setStyleSheet("color: #555;")
        path_row.addWidget(self.path_label, 1)
        main_layout.addLayout(path_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        main_layout.addWidget(splitter, 1)

        left_tabs = QTabWidget()
        left_tabs.setMinimumWidth(430)
        # Variables tab
        variables_tab = QWidget()
        variables_layout = QVBoxLayout(variables_tab)
        variables_layout.setContentsMargins(6, 6, 6, 6)
        sidecar_row = QHBoxLayout()
        self.open_overrides_button = QPushButton("打开实时变量文件")
        self.open_overrides_button.clicked.connect(self._open_overrides_file)
        sidecar_row.addWidget(self.open_overrides_button)
        self.clear_overrides_button = QPushButton("清除全部覆盖")
        self.clear_overrides_button.clicked.connect(self._clear_overrides)
        sidecar_row.addWidget(self.clear_overrides_button)
        variables_layout.addLayout(sidecar_row)
        self.overrides_info_label = QLabel(
            "在这里修改 $变量后回车即可实时生效；也可以用外部编辑器修改独立目录中的实时变量文件并保存。\n"
            "变量文件不会写入 MOD 目录。原始 MOD INI 也会被监视：直接改其 [Constants] 数值并保存，预览会重新加载。"
        )
        self.overrides_info_label.setWordWrap(True)
        self.overrides_info_label.setStyleSheet("color: #555; padding: 2px;")
        variables_layout.addWidget(self.overrides_info_label)
        self.variable_filter = QLineEdit()
        self.variable_filter.setPlaceholderText("筛选变量名或值…")
        self.variable_filter.textChanged.connect(self._filter_variables)
        variables_layout.addWidget(self.variable_filter)
        self.variables_scroll = QScrollArea()
        self.variables_scroll.setWidgetResizable(True)
        self.variables_container = QWidget()
        self.variables_grid = QGridLayout(self.variables_container)
        self.variables_grid.setContentsMargins(4, 4, 4, 4)
        self.variables_grid.setHorizontalSpacing(8)
        self.variables_grid.setVerticalSpacing(4)
        self.variables_scroll.setWidget(self.variables_container)
        variables_layout.addWidget(self.variables_scroll, 1)
        self.variable_count_label = QLabel("变量：—")
        self.variable_count_label.setStyleSheet("color: #666;")
        variables_layout.addWidget(self.variable_count_label)
        left_tabs.addTab(variables_tab, "实时变量")

        # Groups tab
        groups_tab = QWidget()
        groups_layout = QVBoxLayout(groups_tab)
        groups_layout.setContentsMargins(6, 6, 6, 6)
        groups_buttons = QHBoxLayout()
        all_on = QPushButton("全选")
        all_on.clicked.connect(lambda: self._set_all_groups_checked(True))
        all_off = QPushButton("全不选")
        all_off.clicked.connect(lambda: self._set_all_groups_checked(False))
        groups_buttons.addWidget(all_on)
        groups_buttons.addWidget(all_off)
        groups_buttons.addStretch(1)
        groups_layout.addLayout(groups_buttons)
        self.group_tree = QTreeWidget()
        self.group_tree.setColumnCount(4)
        self.group_tree.setHeaderLabels(["显示", "网格组", "顶点", "三角形"])
        self.group_tree.setRootIsDecorated(False)
        self.group_tree.setAlternatingRowColors(True)
        self.group_tree.itemChanged.connect(self._group_item_changed)
        self.group_tree.setColumnWidth(0, 48)
        self.group_tree.setColumnWidth(1, 205)
        groups_layout.addWidget(self.group_tree, 1)
        groups_note = QLabel("取消勾选只影响预览显示，不会修改 INI 或导出文件。\n勾选变化会实时通知渲染窗口。")
        groups_note.setWordWrap(True)
        groups_note.setStyleSheet("color: #666;")
        groups_layout.addWidget(groups_note)
        left_tabs.addTab(groups_tab, "网格组")

        # Diagnostics tab
        diagnostics_tab = QWidget()
        diagnostics_layout = QVBoxLayout(diagnostics_tab)
        self.summary_text = QPlainTextEdit()
        self.summary_text.setReadOnly(True)
        self.summary_text.setPlaceholderText("加载 MOD 后显示解析结果、变量、材质与警告。")
        diagnostics_layout.addWidget(self.summary_text)
        left_tabs.addTab(diagnostics_tab, "解析诊断")
        splitter.addWidget(left_tabs)

        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(10, 0, 0, 0)
        right_layout.setSpacing(8)

        material_box = QGroupBox("渲染材质（独立渲染窗实时生效）")
        material_root = QVBoxLayout(material_box)
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("材质模式"))
        self.material_combo = QComboBox()
        for key, label in MATERIAL_MODE_LABELS.items():
            self.material_combo.addItem(label, key)
        self.material_combo.currentIndexChanged.connect(self._send_settings)
        mode_row.addWidget(self.material_combo, 1)
        material_root.addLayout(mode_row)
        self.material_help = QLabel(
            "HSR：Diffuse × 程序化色阶；LightMap 的 R=轮廓、G=阴影/AO、B=高光、A=材质行。\n"
            "“直乘（诊断）”故意把 LightMap RGB 当颜色，用来对比偏橙的错误观感。"
        )
        self.material_help.setWordWrap(True)
        self.material_help.setMinimumHeight(42)
        self.material_help.setStyleSheet("color: #555;")
        material_root.addWidget(self.material_help)
        material_layout = QGridLayout()
        material_layout.setContentsMargins(0, 2, 0, 0)
        material_root.addLayout(material_layout)
        self.slider_widgets: dict[str, tuple[QSlider, QLabel]] = {}
        slider_specs = [
            ("light_strength", "主光强度", 0, 200, 100, 0.01, lambda v: f"{v / 100:.2f}"),
            ("ambient", "环境光", 0, 100, 10, 0.01, lambda v: f"{v / 100:.2f}"),
            ("emission", "Diffuse.A 自发光", 0, 100, 18, 0.01, lambda v: f"{v / 100:.2f}"),
            ("light_azimuth", "主光方位", 0, 359, 35, 1.0, lambda v: f"{v}°"),
            ("light_elevation", "主光仰角", -60, 89, 42, 1.0, lambda v: f"{v}°"),
        ]
        for row, (key, label, minimum, maximum, default, scale, fmt) in enumerate(slider_specs, 0):
            material_layout.addWidget(QLabel(label), row, 0)
            slider = QSlider(Qt.Orientation.Horizontal)
            slider.setRange(minimum, maximum)
            slider.setValue(default)
            slider.setMinimumWidth(160)
            value_label = QLabel(fmt(default))
            value_label.setMinimumWidth(44)
            value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            material_layout.addWidget(slider, row, 1)
            material_layout.addWidget(value_label, row, 2)
            slider.valueChanged.connect(lambda value, k=key, s=slider, f=fmt: self._slider_changed(k, value, s, f))
            self.slider_widgets[key] = (slider, value_label)
        self.settings_debounce = QTimer(self)
        self.settings_debounce.setSingleShot(True)
        self.settings_debounce.setInterval(70)
        self.settings_debounce.timeout.connect(self._send_settings)
        right_layout.addWidget(material_box)

        preview_box = QGroupBox("预览窗口：鼠标与键盘")
        preview_layout = QVBoxLayout(preview_box)
        preview_help = QLabel(
            "渲染窗是独立 GLFW 窗口：\n"
            "左键拖动 = 旋转　右键/中键拖动 = 平移　滚轮 = 缩放\n"
            "双击左键 / F / Home = 复位视角　Esc = 关闭渲染窗\n"
            "键盘上的 MOD 键位（cycle / toggle）也会在渲染窗内生效。"
        )
        preview_help.setWordWrap(True)
        preview_layout.addWidget(preview_help)
        reset_row = QHBoxLayout()
        self.reset_camera_button = QPushButton("复位相机")
        self.reset_camera_button.clicked.connect(lambda: self.render_process.send({"cmd": "reset_camera"}))
        reset_row.addWidget(self.reset_camera_button)
        reset_row.addStretch(1)
        preview_layout.addLayout(reset_row)
        right_layout.addWidget(preview_box)

        animation_box = QGroupBox("动画调试")
        animation_layout = QVBoxLayout(animation_box)
        self.animation_play_check = QCheckBox("自动播放动画（[Present] / 时间变量每帧自动执行）")
        self.animation_play_check.setChecked(False)
        self.animation_play_check.toggled.connect(self._animation_toggle_changed)
        animation_layout.addWidget(self.animation_play_check)
        animation_row = QHBoxLayout()
        self.animation_step_button = QPushButton("单步执行动画（+1/60 秒）")
        self.animation_step_button.setToolTip("执行一次 [Present] 与所有 Override 逻辑并刷新画面；若正在播放，会先暂停。")
        self.animation_step_button.clicked.connect(self._step_animation)
        animation_row.addWidget(self.animation_step_button)
        animation_row.addStretch(1)
        animation_layout.addLayout(animation_row)
        self.animation_state_label = QLabel("自动播放：已暂停 · 模拟时间 0.000 s · 步长 1/60 s")
        self.animation_state_label.setStyleSheet("color: #555;")
        animation_layout.addWidget(self.animation_state_label)
        animation_note = QLabel("暂停后不再自动执行 [Present]/时间表达式，渲染窗仍可鼠标操作；单步每次恰好推进一个 1/60 秒逻辑帧。")
        animation_note.setWordWrap(True)
        animation_note.setStyleSheet("color: #555;")
        animation_layout.addWidget(animation_note)
        right_layout.addWidget(animation_box)

        export_box = QGroupBox("逆向导出")
        export_layout = QVBoxLayout(export_box)
        self.export_blend_check = QCheckBox("同时生成 .blend")
        self.export_blend_check.setChecked(True)
        self.export_pack_check = QCheckBox("打包贴图进 .blend（体积较大）")
        self.export_pack_check.setChecked(False)
        self.export_checked_only_check = QCheckBox("仅导出网格组列表中勾选的组")
        self.export_checked_only_check.setChecked(False)
        export_layout.addWidget(self.export_blend_check)
        export_layout.addWidget(self.export_pack_check)
        export_layout.addWidget(self.export_checked_only_check)
        self.export_button = QPushButton("选择输出文件夹并导出…")
        self.export_button.clicked.connect(self._choose_export_folder)
        export_layout.addWidget(self.export_button)
        export_note = QLabel(
            "输出每个网格组一个 .ib（uint32，重映射后的紧凑索引）和一个 .vb（104 字节统一记录：位置/法线/切线/UV/颜色/蒙皮权重与骨骼索引），"
            "并附逐组 JSON、scene_manifest.json 与 textures/ PNG。.vb 是规范化交换格式，不是游戏原始布局。\n"
            "勾选 .blend 时由独立 GPL 程序 MigotoLabBlend.exe / python -m migotolab_blend 子进程生成。"
        )
        export_note.setWordWrap(True)
        export_note.setStyleSheet("color: #555;")
        export_layout.addWidget(export_note)
        right_layout.addWidget(export_box)

        self.stats_label = QLabel("尚未加载 MOD")
        self.stats_label.setWordWrap(True)
        self.stats_label.setStyleSheet("font-weight: bold; padding: 3px;")
        right_layout.addWidget(self.stats_label)
        right_layout.addStretch(1)
        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        right_scroll.setWidget(right_panel)
        right_scroll.setMinimumWidth(460)
        splitter.addWidget(right_scroll)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([650, 480])

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2500)
        self.log_view.setMinimumHeight(130)
        self.log_view.setFont(QFont("Consolas", 9))
        main_layout.addWidget(QLabel("日志"))
        main_layout.addWidget(self.log_view)
        self.statusBar().showMessage("就绪")

    def _build_timers(self) -> None:
        self.file_timer = QTimer(self)
        self.file_timer.setInterval(500)
        self.file_timer.timeout.connect(self._poll_ui_files)
        self.file_timer.start()

    # ----------------------------------------------------------- log helpers
    def _append_log(self, message: str, level: str = "info") -> None:
        if not message:
            return
        stamp = datetime.now().strftime("%H:%M:%S")
        prefix = {"error": "[错误]", "warning": "[提示]", "debug": "[调试]"}.get(level, "[信息]")
        self.log_view.appendPlainText(f"{stamp} {prefix} {message}")
        cursor = self.log_view.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.log_view.setTextCursor(cursor)

    # ---------------------------------------------------------- project load
    def _choose_folder(self) -> None:
        start_dir = str(self.settings.value("last_dir", "")) or str(ROOT)
        directory = QFileDialog.getExistingDirectory(self, "选择包含 MOD INI 的文件夹", start_dir)
        if not directory:
            return
        path = Path(directory)
        self.settings.setValue("last_dir", str(path))
        try:
            candidate = self._pick_ini_from_directory(path)
        except Exception as error:
            QMessageBox.warning(self, "无法打开", str(error))
            return
        if candidate is not None:
            self.load_ini_file(candidate)

    def _pick_ini_from_directory(self, directory: Path) -> Path | None:
        def discover(folder: Path) -> list[Path]:
            return [
                item.resolve() for item in sorted(folder.glob("*.ini"))
                if item.name.lower() not in (IniProject.OVERRIDE_FILENAME.lower(), "d3dx.ini")
            ]

        direct = discover(directory)
        if direct:
            return direct[0]
        # Convenience for a parent folder that contains one MOD per subfolder.
        choices: list[tuple[str, Path]] = []
        for child in sorted(directory.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            files = discover(child)
            if files:
                choices.append((child.name, files[0]))
        if not choices:
            raise ValueError("这个文件夹及其一级子文件夹里没有找到 MOD INI 文件。\n请选择 MOD 自己的文件夹（包含 .ini/.ib/.buf/.dds）。")
        if len(choices) == 1:
            return choices[0][1]
        labels = [item[0] for item in choices]
        selected, accepted = QInputDialog.getItem(self, "选择 MOD 文件夹", "该目录下有多个 MOD，请选择：", labels, 0, False)
        if accepted and selected in labels:
            return dict(choices)[selected]
        return None

    def load_ini_file(self, path: Path, *, reset_renderer: bool = True) -> None:
        path = Path(path).resolve()
        if not path.is_file():
            QMessageBox.warning(self, "找不到 INI", str(path))
            return
        try:
            project = IniProject.load(path)
        except Exception as error:
            QMessageBox.warning(self, "INI 解析失败", str(error))
            return
        switching_mod = self.ini_path is None or Path(path) != self.ini_path
        if switching_mod:
            # Preferences are keyed by frame-independent IB/position names; a
            # different INI must not inherit them.
            self.group_visibility_preferences = {}
            self.group_key_by_id = {}
            self.checked_groups = set()
        self._loading = True
        try:
            self.project = project
            self.ini_path = project.ini_path
            self.ini_paths = project.companion_inis()
            self.ini_combo.blockSignals(True)
            self.ini_combo.clear()
            for item in self.ini_paths:
                self.ini_combo.addItem(item.name, str(item))
            index = next((i for i, item in enumerate(self.ini_paths) if item == project.ini_path), 0)
            self.ini_combo.setCurrentIndex(index)
            self.ini_combo.blockSignals(False)
            self.path_label.setText(str(project.ini_path))
            self.overrides_info_label.setText(
                f"在下方修改 $变量后回车/失焦即生效；也可用外部编辑器修改并保存：\n{project.overrides_path}\n"
                "原始 MOD INI 也会被监视：直接改其 [Constants] 数值并保存，预览会重新加载。"
            )
            migrated_legacy = project.migrate_legacy_overrides()
            self.sidecar_overrides = project.read_overrides()
            project.ensure_overrides_file()
            self.variable_rows.clear()
            while self.variables_grid.count():
                item = self.variables_grid.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
            # Effective initial values: constants first, then sidecar overrides.
            runtime = Runtime(project)
            runtime.apply_overrides(self.sidecar_overrides)
            self._append_log(
                f"打开 {project.ini_path}：{len(project.constants)} 个常量, {len(project.resource_list)} 个资源, "
                f"DRAW_TYPE={runtime.draw_type}",
            )
            if migrated_legacy:
                self._append_log("已把旧版 _migotolab_overrides.ini 移出 MOD 目录，保存到用户数据目录并删除旧文件。", "warning")
            self._build_variable_rows(project, runtime.variables)
            self._last_groups_fingerprint = None
            self._set_group_tree([])
            self._set_export_available(False)
            self._refresh_ui_file_stats()
            self._stats_message("正在解析并加载预览…")
            if reset_renderer:
                self._renderer_ready = False
                self.render_process.start(project.ini_path)
            self._append_log(f"渲染进程启动：{project.ini_path.name}；预览窗口将单独打开。")
        finally:
            self._loading = False

    def _build_variable_rows(self, project: IniProject, values: dict[str, Any]) -> None:
        seen: set[str] = set()
        row = 0
        for constant in project.constants:
            name = constant.name
            if name in seen:
                continue
            seen.add(name)
            label = QLabel(constant.raw_name)
            label.setToolTip(f"{constant.raw_name}{'（persist）' if constant.persist else ''}  ·  初始定义: {constant.value_text}  ·  INI 第 {constant.line_no} 行")
            edit = QLineEdit(self._format_value(values.get(name, 0)))
            edit.setMinimumWidth(160)
            edit.setProperty("var_name", name)
            edit.editingFinished.connect(lambda e=edit, n=name: self._variable_edited(n, e))
            edit.returnPressed.connect(lambda e=edit, n=name: self._variable_edited(n, e))
            edit.setToolTip("输入数字或 INI 表达式，按回车或移开焦点应用。")
            self.variables_grid.addWidget(label, row, 0)
            self.variables_grid.addWidget(edit, row, 1)
            self.variable_rows[name] = (label, edit)
            row += 1
        if row == 0:
            hint = QLabel("这个 INI 没有 [Constants] 标量变量。")
            hint.setStyleSheet("color: #666; padding: 10px;")
            self.variables_grid.addWidget(hint, 0, 0, 1, 2)
        self.variables_grid.setRowStretch(row, 1)
        overrides_count = sum(1 for name in self.sidecar_overrides if name in self.variable_rows)
        self.variable_count_label.setText(f"变量：{len(self.variable_rows)} 个常量 · 侧车覆盖：{overrides_count} 个")
        self._filter_variables(self.variable_filter.text())

    @staticmethod
    def _format_value(value: Any) -> str:
        if isinstance(value, float):
            if value.is_integer() and abs(value) < 1e15:
                return str(int(value))
            return f"{value:.8g}"
        return str(value)

    def _filter_variables(self, needle: str) -> None:
        needle = needle.strip().lower()
        for name, (label, edit) in self.variable_rows.items():
            visible = not needle or needle in name.lower() or needle in edit.text().lower() or needle in label.text().lower()
            label.setVisible(visible)
            edit.setVisible(visible)

    def _variable_edited(self, name: str, edit: QLineEdit) -> None:
        if self._loading or self.project is None:
            return
        if name in self.sidecar_overrides and self.sidecar_overrides[name] == edit.text().strip():
            return
        if edit.text().strip() == "":
            edit.setText("0")
        self.sidecar_overrides[name] = edit.text().strip()
        edit.setModified(False)
        self._write_sidecar()
        self.render_process.send({"cmd": "set_variable", "name": name, "value": edit.text().strip()})
        self._append_log(f"变量 {name} = {edit.text().strip()}（已写入侧车并通知渲染窗）")

    def _write_sidecar(self) -> None:
        if self.project is None:
            return
        try:
            self.project.write_overrides(self.sidecar_overrides)
            stat = self.project.overrides_path.stat()
            self._last_overrides_stat = (stat.st_mtime_ns, stat.st_size)
        except OSError as error:
            self._append_log(f"写入实时变量文件失败: {error}", "error")

    def _clear_overrides(self) -> None:
        if self.project is None:
            return
        if not self.sidecar_overrides:
            self._append_log("当前没有侧车变量覆盖。")
            return
        self.sidecar_overrides = {}
        self._write_sidecar()
        self.render_process.send({"cmd": "reload"})
        self._append_log("已清除全部实时变量覆盖并请求渲染窗按 INI 默认值重载。")

    def _open_overrides_file(self) -> None:
        if self.project is None:
            return
        path = self.project.overrides_path
        try:
            if not path.exists():
                path.write_text("[Variables]\n", encoding="utf-8", newline="\n")
            os.startfile(str(path))  # type: ignore[attr-defined]
        except Exception as error:
            QMessageBox.information(self, "实时变量文件", f"{path}\n\n无法调用系统编辑器：{error}")

    def _ini_combo_changed(self, index: int) -> None:
        if self._loading or index < 0:
            return
        candidate = self.ini_combo.itemData(index)
        if candidate and (self.ini_path is None or Path(candidate).resolve() != self.ini_path):
            self.load_ini_file(Path(candidate))

    def _manual_reload(self) -> None:
        if self.ini_path is None:
            return
        self.load_ini_file(self.ini_path)

    def _restart_preview(self) -> None:
        if self.ini_path is None:
            return
        self._renderer_ready = False
        self.render_process.start(self.ini_path)
        self._append_log("已重启独立渲染窗口。")

    def _hint_preview_window(self) -> None:
        self._append_log("渲染窗是独立 GLFW 窗口；若被遮挡，请点击 Windows 任务栏中的 “MigotoLab 预览”。")

    # ------------------------------------------------------ renderer events
    def _on_ready_event(self, message: dict[str, Any]) -> None:
        self._renderer_ready = True
        self.statusBar().showMessage("渲染窗就绪")
        self._append_log("渲染窗就绪：" + str(message.get("hint", "")))
        # Renderer processes start with autoplay on; restore the user's pause
        # choice after a restart or a MOD switch.
        self.render_process.send({"cmd": "set_animation", "playing": self._desired_animation_playing})

    def _animation_toggle_changed(self, checked: bool) -> None:
        if self._animation_ui_syncing:
            return
        self._desired_animation_playing = bool(checked)
        if self.render_process.send({"cmd": "set_animation", "playing": bool(checked)}):
            self._append_log("自动播放动画: " + ("开启" if checked else "暂停"))
        else:
            self._append_log("渲染窗尚未就绪；自动播放设置会在启动后应用。")
        self._update_animation_label({"playing": bool(checked), "time": 0.0, "step_seconds": 1.0 / 60.0})

    def _step_animation(self) -> None:
        if not self.render_process.send({"cmd": "step_animation"}):
            self._append_log("渲染窗尚未就绪，无法单步执行动画。", "warning")
            return
        self._append_log("单步执行动画（+1/60 秒）")

    @staticmethod
    def _animation_label(state: dict[str, Any]) -> str:
        playing = bool(state.get("playing", True))
        sim_time = float(state.get("time", 0.0) or 0.0)
        step = float(state.get("step_seconds", 1.0 / 60.0) or 1.0 / 60.0)
        return f"自动播放：{'开' if playing else '已暂停'} · 模拟时间 {sim_time:.3f} s · 步长 1/{round(1.0 / step)} s"

    def _update_animation_label(self, state: dict[str, Any]) -> None:
        self.animation_state_label.setText(self._animation_label(state))

    def _on_animation_state(self, message: dict[str, Any]) -> None:
        self._desired_animation_playing = bool(message.get("playing", True))
        self._animation_ui_syncing = True
        try:
            self.animation_play_check.setChecked(bool(message.get("playing", True)))
        finally:
            self._animation_ui_syncing = False
        self._update_animation_label(message)

    def _apply_animation_from_payload(self, animation: Any) -> None:
        if not isinstance(animation, dict):
            return
        self._on_animation_state(animation)

    def _on_renderer_finished(self, code: int) -> None:
        self._renderer_ready = False
        self.statusBar().showMessage(f"渲染进程已退出（{code}）")

    def _on_scene_event(self, message: dict[str, Any]) -> None:
        new_groups = list(message.get("groups") or [])
        fingerprint = self._groups_fingerprint(new_groups, message.get("draw_calls", 0))
        structure_changed = fingerprint != self._last_groups_fingerprint
        self._last_groups_fingerprint = fingerprint
        self.groups = new_groups
        self.last_variables = dict(message.get("variables") or {})
        self._update_variable_values(self.last_variables)
        if structure_changed or self.group_tree.topLevelItemCount() != len(self.groups):
            self._set_group_tree(self.groups, message.get("draw_calls", 0), notify=True)
        settings = message.get("settings")
        if isinstance(settings, dict):
            self._apply_settings_to_widgets(settings)
        if self._renderer_ready:
            self._apply_animation_from_payload(message.get("animation"))
        if structure_changed:
            for warning in message.get("warnings") or []:
                text = warning.get("message") or str(warning)
                category = warning.get("category", "warning")
                section = warning.get("section", "")
                line = warning.get("line", 0)
                suffix = f" [{section}:{line}]" if section else ""
                self._append_log(f"{category}: {text}{suffix}", "warning")
        self._set_export_available(bool(self.groups))
        import time as _time
        now = _time.monotonic()
        if structure_changed or now - self._last_diagnostics_update > 1.0:
            self._last_diagnostics_update = now
            self._update_diagnostics(message)
        vertices = sum(int(group.get("vertex_count", 0)) for group in self.groups)
        triangles = sum(int(group.get("triangle_count", 0)) for group in self.groups)
        self._stats_message(
            f"{len(self.groups)} 个网格组 · {vertices:,} 顶点 · {triangles:,} 三角形 · "
            f"{len(message.get('warnings') or [])} 条提示"
        )
        self.statusBar().showMessage(
            f"已解析：{message.get('draw_calls', 0)} 次绘制 → {len(self.groups)} 个网格组 · "
            f"{len(message.get('warnings') or [])} 条提示"
        )

    @staticmethod
    def _groups_fingerprint(groups: list[dict[str, Any]], draw_calls: int) -> tuple:
        result = []
        for group in groups:
            material = group.get("material") or {}
            result.append(
                (
                    group.get("id"), group.get("name"), group.get("vertex_count"), group.get("triangle_count"),
                    group.get("draw_count"), group.get("ib_filename"), group.get("position_filename"),
                    group.get("texcoord_resource"), group.get("layout"), group.get("position_stride"),
                    tuple((material.get("roles") or {}).items()), tuple(material.get("aux") or []),
                    tuple(material.get("sources") or {}), len(group.get("submeshes") or []),
                    tuple(group.get("warnings") or []),
                )
            )
        return (draw_calls, tuple(result))

    def _update_variable_values(self, values: dict[str, Any]) -> None:
        self._updating_variable_widgets = True
        try:
            for name, (label, edit) in self.variable_rows.items():
                if name in values and not edit.hasFocus() and not edit.isModified():
                    edit.setText(self._format_value(values[name]))
            self._filter_variables(self.variable_filter.text())
        finally:
            self._updating_variable_widgets = False

    def _set_group_tree(self, groups: list[dict[str, Any]], draw_calls: int | None = None, *, notify: bool = True) -> None:
        self._updating_groups = True
        self.group_tree.blockSignals(True)
        try:
            previous_ids = [
                str(self.group_tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole))
                for i in range(self.group_tree.topLevelItemCount())
            ]
            mapping = map_group_visibility(
                groups,
                self.group_visibility_preferences,
                previous_ids=previous_ids,
                previous_checked=self.checked_groups,
            )
            self.group_visibility_preferences = mapping.preferences
            self.group_key_by_id = mapping.key_by_id
            self.group_tree.clear()
            for group in groups:
                gid = str(group.get("id"))
                checked = bool(mapping.checked_by_id.get(gid, True))
                item = QTreeWidgetItem(
                    [
                        "",
                        group.get("name", gid),
                        f"{group.get('vertex_count', 0):,}",
                        f"{group.get('triangle_count', 0):,}",
                    ]
                )
                item.setData(0, Qt.ItemDataRole.UserRole, gid)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                item.setToolTip(0, "勾选后显示在独立渲染窗。")
                material = group.get("material") or {}
                roles = material.get("roles") or {}
                tooltip_lines = [
                    f"{group.get('name', gid)}",
                    f"{group.get('vertex_count', 0):,} 顶点 · {group.get('triangle_count', 0):,} 三角形",
                    f"IB: {group.get('ib_filename', '—')}",
                    f"位置: {group.get('position_filename', '—')}  ({group.get('layout', '')}, stride={group.get('position_stride', 0)})",
                    f"Diffuse: {roles.get('diffuse') or '（无）'}",
                    f"LightMap: {roles.get('light') or '（无）'}",
                    f"NormalMap: {roles.get('normal') or '（无）'}",
                    "辅助贴图: " + (", ".join(material.get("aux") or []) or "（无）"),
                    "来源: " + ", ".join(group.get("draw_sections") or []),
                ]
                if group.get("warnings"):
                    tooltip_lines.append("提示: " + " | ".join(str(x) for x in group["warnings"][:4]))
                item.setToolTip(1, "\n".join(tooltip_lines))
                item.setToolTip(2, "\n".join(tooltip_lines))
                item.setToolTip(3, "\n".join(tooltip_lines))
                self.group_tree.addTopLevelItem(item)
            self.checked_groups = {gid for gid, checked in mapping.checked_by_id.items() if checked}
        finally:
            self.group_tree.blockSignals(False)
            self._updating_groups = False
        if notify and groups and draw_calls is not None:
            # Auto-remapping during animation must not flood the log; explicit
            # checkbox changes below still log their user-facing action.
            self._send_visibility(log=False)

    def _group_item_changed(self, _item: QTreeWidgetItem, _column: int) -> None:
        if self._updating_groups:
            return
        self.checked_groups = {
            str(self.group_tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole))
            for i in range(self.group_tree.topLevelItemCount())
            if self.group_tree.topLevelItem(i).checkState(0) == Qt.CheckState.Checked
        }
        for i in range(self.group_tree.topLevelItemCount()):
            item = self.group_tree.topLevelItem(i)
            gid = str(item.data(0, Qt.ItemDataRole.UserRole))
            key = self.group_key_by_id.get(gid)
            if key:
                self.group_visibility_preferences[key] = item.checkState(0) == Qt.CheckState.Checked
        self._send_visibility()

    def _set_all_groups_checked(self, checked: bool) -> None:
        self._updating_groups = True
        try:
            for i in range(self.group_tree.topLevelItemCount()):
                self.group_tree.topLevelItem(i).setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        finally:
            self._updating_groups = False
        self.checked_groups = {
            str(self.group_tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole))
            for i in range(self.group_tree.topLevelItemCount())
            if self.group_tree.topLevelItem(i).checkState(0) == Qt.CheckState.Checked
        }
        for i in range(self.group_tree.topLevelItemCount()):
            item = self.group_tree.topLevelItem(i)
            gid = str(item.data(0, Qt.ItemDataRole.UserRole))
            key = self.group_key_by_id.get(gid)
            if key:
                self.group_visibility_preferences[key] = bool(checked)
        self._send_visibility()

    def _send_visibility(self, *, log: bool = True) -> None:
        if not self.render_process.send({"cmd": "set_visibility", "groups": sorted(self.checked_groups)}):
            return
        if log:
            self._append_log(f"预览可见网格组: {len(self.checked_groups)}/{len(self.groups)}")

    def _update_diagnostics(self, message: dict[str, Any]) -> None:
        lines = [
            f"INI: {message.get('ini')}",
            f"DRAW_TYPE: {message.get('draw_type')}   ·   时间: {float(message.get('time', 0)):.3f}s",
            f"索引绘制调用: {message.get('draw_calls', 0)}   ·   网格组: {len(self.groups)}",
            f"变量数: {len(self.last_variables)}   ·   提示/警告: {len(message.get('warnings') or [])}",
            "",
            "网格组:",
        ]
        for group in self.groups:
            role = (group.get("material") or {}).get("roles") or {}
            lines.append(
                f"  [{group.get('name')}]  {group.get('vertex_count', 0):,} 顶点 / {group.get('triangle_count', 0):,} 三角形 / "
                f"{group.get('draw_count', 0)} 次绘制"
            )
            lines.append(
                f"      IB={group.get('ib_filename')}  POS={group.get('position_filename')}  "
                f"layout={group.get('layout')}  stride={group.get('position_stride')}"
            )
            lines.append(
                f"      Diffuse={role.get('diffuse') or '—'}  LightMap={role.get('light') or '—'}  "
                f"NormalMap={role.get('normal') or '—'}  aux={len((group.get('material') or {}).get('aux') or [])}"
            )
            for warning in group.get("warnings") or []:
                lines.append(f"      ! {warning}")
        warnings = message.get("warnings") or []
        if warnings:
            lines.append("")
            lines.append("解析提示:")
            for warning in warnings[:100]:
                if isinstance(warning, dict):
                    lines.append("  - " + str(warning.get("message", warning)))
                else:
                    lines.append("  - " + str(warning))
        lines.append("")
        lines.append("变量（当前值）:")
        for name, value in self.last_variables.items():
            lines.append(f"  {name} = {value}")
        lines.append("")
        lines.append("说明: HSR 的 LightMap 不是颜色贴图。R=轮廓光遮罩, G=阴影/AO, B=高光遮罩, A=材质色阶行；")
        lines.append("很多 MOD 只有 Diffuse + LightMap 仍有丰富颜色，是因为游戏着色器用 LightMap.A 选隐藏的 Ramp 色阶并用顶点/光照做材质分级。")
        lines.append("预览使用程序化色阶近似；原始游戏 Ramp/Material LUT 不在 MOD 文件中，所以颜色不会与游戏逐像素相同。")
        self.summary_text.setPlainText("\n".join(lines))

    def _stats_message(self, text: str) -> None:
        self.stats_label.setText(text)

    # ----------------------------------------------------------- material UI
    def _slider_changed(self, key: str, value: int, slider: QSlider, fmt) -> None:
        _slider, label = self.slider_widgets[key]
        label.setText(fmt(value))
        self.settings_debounce.start()

    def _collect_settings(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"cmd": "set_settings", "material_mode": self.material_combo.currentData()}
        scales = {
            "light_strength": 0.01,
            "ambient": 0.01,
            "emission": 0.01,
            "light_azimuth": 1.0,
            "light_elevation": 1.0,
        }
        for key, (slider, _label) in self.slider_widgets.items():
            payload[key] = slider.value() * scales[key]
        return payload

    def _send_settings(self) -> None:
        self.render_process.send(self._collect_settings())

    def _apply_settings_to_widgets(self, settings: dict[str, Any]) -> None:
        # The renderer echoes settings; avoid fighting the user's active slider.
        # Only update the material combo if it was changed remotely.
        mode = settings.get("material_mode")
        if mode and mode != self.material_combo.currentData():
            index = self.material_combo.findData(mode)
            if index >= 0:
                self.material_combo.blockSignals(True)
                self.material_combo.setCurrentIndex(index)
                self.material_combo.blockSignals(False)

    # ------------------------------------------------------------ export UI
    def _set_export_available(self, available: bool) -> None:
        if hasattr(self, "export_button"):
            self.export_button.setEnabled(available and not self.export_runner.running())

    def _choose_export_folder(self) -> None:
        if self.ini_path is None or self.project is None or self.export_runner.running():
            return
        if not self.groups:
            QMessageBox.information(self, "暂无可导出内容", "当前没有成功解析的网格组。")
            return
        start_dir = self.settings.value("last_export_dir", "")
        if not start_dir:
            start_dir = str(self.ini_path.parent / "reverse")
        directory = QFileDialog.getExistingDirectory(self, "选择导出输出文件夹（可新建）", start_dir)
        if not directory:
            return
        out_dir = Path(directory)
        self.settings.setValue("last_export_dir", str(out_dir))
        self._last_export_dir = out_dir
        self._start_export(out_dir)

    def _start_export(self, out_dir: Path) -> None:
        assert self.project is not None and self.ini_path is not None
        if self.export_runner.running():
            self._append_log("已有导出任务正在运行，请等待完成。")
            return
        args = app_argv("export", "--ini", str(self.ini_path), "--out", str(out_dir))
        if self.export_blend_check.isChecked():
            args.append("--blend")
        if self.export_pack_check.isChecked():
            args.append("--pack-textures")
        if self.export_checked_only_check.isChecked():
            for gid in sorted(self.checked_groups):
                args.extend(["--group", gid])
        # Pass the preview's current runtime variables so key toggles and [Present]
        # updates that are not in the sidecar still produce the scene the user sees.
        for name, value in self.last_variables.items():
            text = self._format_value(value)
            args.extend(["--set", f"{name}={text}"])
        self.export_button.setEnabled(False)
        self._append_log(
            f"开始导出到 {out_dir}（{'含 .blend' if self.export_blend_check.isChecked() else '仅 .ib/.vb/JSON'}）…"
        )
        self.export_runner.start("导出", args)

    def _on_export_finished(self, exit_code: int) -> None:
        self._set_export_available(bool(self.groups))
        if exit_code == 0:
            self._append_log(f"导出完成：{self._last_export_dir}")
            QMessageBox.information(
                self,
                "导出完成",
                f"已导出 .ib/.vb/JSON 到：\n{self._last_export_dir}\n\n"
                + ("同时生成了 .blend。\n" if self.export_blend_check.isChecked() else "")
                + "详细文件见 scene_manifest.json 与日志。",
            )
        else:
            self._append_log(f"导出失败（退出码 {exit_code}）。", "error")
            QMessageBox.warning(self, "导出失败", f"导出进程退出码 {exit_code}。详情见日志。")

    # ------------------------------------------------------------- file watch
    def _refresh_ui_file_stats(self) -> None:
        if self.ini_path is None:
            return
        try:
            stat = self.ini_path.stat()
            self._last_ini_stat = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            self._last_ini_stat = None
        if self.project is not None:
            try:
                stat = self.project.overrides_path.stat()
                self._last_overrides_stat = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                self._last_overrides_stat = None

    def _poll_ui_files(self) -> None:
        if self.ini_path is None or self.project is None or self._loading:
            return
        # Main INI: wait for two equal polls before reloading.
        try:
            stat = self.ini_path.stat()
            current = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            current = self._last_ini_stat
        if current is not None and current != self._last_ini_stat:
            if self._pending_ini_stat == current:
                self._last_ini_stat = current
                self._pending_ini_stat = None
                self._append_log("检测到主 INI 被外部修改，正在重载控制面板与渲染窗。")
                self.load_ini_file(self.ini_path)
                return
            self._pending_ini_stat = current
        else:
            self._pending_ini_stat = None
        # Sidecar: only refresh the displayed values; never rewrite the user's file here.
        try:
            stat = self.project.overrides_path.stat()
            sidecar_stat = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            sidecar_stat = None
        if sidecar_stat != self._last_overrides_stat:
            self._last_overrides_stat = sidecar_stat
            new_overrides = self.project.read_overrides()
            if new_overrides != self.sidecar_overrides:
                old = dict(self.sidecar_overrides)
                self.sidecar_overrides = new_overrides
                runtime = Runtime(self.project)
                runtime.apply_overrides(new_overrides)
                self._updating_variable_widgets = True
                try:
                    for name, (_label, edit) in self.variable_rows.items():
                        if not edit.hasFocus() and name in runtime.variables:
                            edit.setText(self._format_value(runtime.variables[name]))
                finally:
                    self._updating_variable_widgets = False
                self._filter_variables(self.variable_filter.text())
                overrides_count = sum(1 for name in self.sidecar_overrides if name in self.variable_rows)
                self.variable_count_label.setText(f"变量：{len(self.variable_rows)} 个常量 · 侧车覆盖：{overrides_count} 个")
                changed = sorted(set(old) ^ set(new_overrides))
                self._append_log("检测到实时变量文件修改：" + (", ".join(changed[:10]) or "值已变化"))

    # ------------------------------------------------------------- shutdown
    def closeEvent(self, event) -> None:
        try:
            self.export_runner.kill()
            self.render_process.stop()
        finally:
            event.accept()


def launch_ui(initial_ini: str | None = None) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("MigotoLab")
    app.setOrganizationName("MigotoLab")
    apply_theme(app)
    window = MainWindow(initial_ini)
    window.show()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(launch_ui())
