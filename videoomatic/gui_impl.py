"""PySide6 GUI implementation (Phase I-1, ADR-0002/0007, FR-E28).

Qt classes live here, imported only when PySide6 is available — `gui.run()`
(import-safe) loads this module lazily, so the package never requires Qt at
import time. Tests import `gui_impl` directly with `QT_QPA_PLATFORM=offscreen`.

Product shell ahead of Phase H: project editing (clips add/reorder/remove,
BGM, transition, text overlay, fades) with atomic save/load, and a
**sequence preview** painted from the real `Director.plan()` (+ BGM beat grid
from `analysis.analyze_audio`) — not sample data. Frame preview and the
render worker arrive in Phase I-2 (they need T033 / `Director.render`).
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMenuBar, QPushButton, QSplitter, QVBoxLayout, QWidget,
)

from . import __version__
from .analysis import analyze_audio
from .formats import profile_by_name
from .gui_theme import QSS
from .models import (
    BeatInfo, ClipConfig, OverlayConfig, Project, TransitionConfig,
    VoiceOverConfig,
)
from .persistence import load_project, save_project
from .renderer import Director
from .trimmer import probe

DEFAULT_PROFILE = "youtube"
PX_PER_SEC = 60.0          # timeline horizontal scale
_RULER_H = 26
_LANE_H = 64

TRANSITION_KINDS = ("cut", "crossfade", "fade-to-black", "wipe", "slide")
TEXT_POSITIONS = (
    "top-left", "top-center", "top-right",
    "bottom-left", "bottom-center", "bottom-right", "center",
)


def new_project() -> Project:
    return Project(
        name="untitled",
        sources=(),
        transition=TransitionConfig(kind="crossfade", duration_sec=0.5),
        overlays=OverlayConfig(),
        voice_over=VoiceOverConfig(),
    )


class TimelineWidget(QWidget):
    """Sequence preview painted from the real `Plan` (T039)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.plan = None
        self.project = None
        self.beats_sec: tuple[float, ...] = ()
        self.downbeats_sec: tuple[float, ...] = ()
        self.bpm: float | None = None
        self.setMinimumHeight(180)

    def set_plan(self, plan, beats=(), downbeats=(), bpm=None):
        self.plan = plan
        self.beats_sec = tuple(beats)
        self.downbeats_sec = tuple(downbeats)
        self.bpm = bpm
        self.update()

    def _x(self, sec: float) -> int:
        return int(sec * PX_PER_SEC)

    def paintEvent(self, event):  # noqa: N802 (Qt naming)
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#1d2027"))
        pen = QPen(QColor("#272a31"))
        painter.setPen(pen)
        x = 0
        while x < self.width():
            painter.drawLine(x, 0, x, self.height())
            x += 20

        # ---- ruler: seconds + BGM beat grid --------------------------- #
        painter.fillRect(0, 0, self.width(), _RULER_H, QColor("#272a31"))
        beat_pen = QPen(QColor("#ebb2ff"))
        down_pen = QPen(QColor("#ffb786"))
        down_pen.setWidth(2)
        for beat in self.beats_sec:
            bx = self._x(beat)
            if bx > self.width():
                break
            if beat in self.downbeats_sec:
                painter.setPen(down_pen)
                painter.drawLine(bx, _RULER_H - 8, bx, _RULER_H)
            else:
                painter.setPen(beat_pen)
                painter.drawLine(bx, _RULER_H - 4, bx, _RULER_H)
        painter.setPen(QPen(QColor("#8c909f")))
        for sec in range(0, int(self.width() / PX_PER_SEC) + 1, 5):
            painter.drawText(self._x(sec) + 4, 14, f"{sec:02d}s")

        plan = self.plan
        if plan is None:
            painter.setPen(QColor("#8c909f"))
            painter.drawText(12, _RULER_H + 40,
                             "no plan — add clips to the project")
            return

        # ---- video lane: one block per cut ---------------------------- #
        y = _RULER_H
        painter.fillRect(0, y, self.width(), _LANE_H, QColor("#14171c"))
        for i, cut in enumerate(plan.cuts):
            x0 = self._x(cut.start_sec)
            w = max(4, self._x(cut.duration_sec))
            if cut.snapped:
                painter.setPen(QPen(QColor("#ffb786")))
                painter.setBrush(QColor("#8a4a0d"))
            else:
                painter.setPen(QPen(QColor("#4d8eff")))
                painter.setBrush(QColor("#1e4e8f"))
            painter.drawRect(x0 + 2, y + 4, w - 4, _LANE_H - 8)
            painter.setPen(QColor("#dfe4f2"))
            painter.drawText(x0 + 8, y + 22, f"clip {cut.index + 1}")
            painter.drawText(x0 + 8, y + 40,
                             f"{cut.duration_sec:.1f}s"
                             + ("  [snapped]" if cut.snapped else ""))
        y += _LANE_H

        # ---- audio lane: BGM + VO ------------------------------------- #
        painter.fillRect(0, y, self.width(), _LANE_H, QColor("#14171c"))
        project = self.project
        if project and project.background_music:
            w = max(4, self._x(plan.total_duration_sec))
            painter.setPen(QPen(QColor("#adc6ff")))
            painter.setBrush(QColor("#2a3f6e"))
            painter.drawRect(2, y + 4, w - 4, _LANE_H - 8)
            painter.setPen(QColor("#c9d6ff"))
            painter.drawText(10, y + 26, Path(project.background_music).name)
            painter.drawText(
                10, y + 44,
                f"{self.bpm:.1f} BPM · beat grid above"
                if self.bpm else "BGM (no beat grid)")
        else:
            painter.setPen(QColor("#8c909f"))
            painter.drawText(12, y + 34, "no background music")
        y += _LANE_H

        # ---- playhead (static at 0 in the shell) ---------------------- #
        painter.setPen(QPen(QColor("#adc6ff"), 1))
        px = self._x(0.0)
        painter.drawLine(px, 0, px, y)
        painter.setBrush(QColor("#adc6ff"))
        painter.drawPolygon(
            [QPointF(px - 4, 0), QPointF(px + 4, 0), QPointF(px, 8)])


class MainWindow(QMainWindow):
    def __init__(self, project: Project | None = None):
        super().__init__()
        self.project = project or new_project()
        self._path: str | None = None
        self.setWindowTitle(f"video-o-matic {__version__} — project editor")
        self.resize(1280, 800)
        self._build_ui()
        self._sync_ui_from_project()
        self._refresh_plan()

    # ---- project helpers --------------------------------------------- #
    def _build_project(self) -> Project:
        clip_configs = [self._clips.item(i).data(Qt.UserRole)
                        for i in range(self._clips.count())]
        return Project(
            name=self._name_edit.text().strip() or "untitled",
            sources=tuple(clip_configs),
            transition=TransitionConfig(
                kind=self._transition_kind.currentText(),
                duration_sec=self._transition_dur.value()),
            overlays=OverlayConfig(
                text=self._text_edit.text() or None,
                text_position=self._text_pos.currentText()),
            voice_over=VoiceOverConfig(),
            background_music=(self._bgm_edit.text() or None),
            sync_to_bpm=self._sync_check.isChecked(),
            fade_in_sec=self._fade_in.value(),
            fade_out_sec=self._fade_out.value(),
        )

    def _refresh_plan(self):
        project = self._build_project()
        beat_info = None
        beats, bpm = (), None
        if project.sync_to_bpm and project.background_music:
            try:
                analysis = analyze_audio(project.background_music)
                if analysis.bpm and len(analysis.beats_sec) >= 2:
                    beat_info = BeatInfo(
                        bpm=analysis.bpm, beats_sec=analysis.beats_sec,
                        downbeats_sec=())
                    beats, bpm = analysis.beats_sec, analysis.bpm
            except (RuntimeError, FileNotFoundError):
                pass   # degrade to a seconds-only ruler
        profile = profile_by_name(DEFAULT_PROFILE)
        plan = Director(project, profile).plan(beat_info)
        self.timeline.project = project
        self.timeline.set_plan(plan, beats=beats, bpm=bpm)
        sync = ("BGM beats" if plan.bpm else
                ("sync requested (no beats)" if project.sync_to_bpm
                 else "time-based"))
        self.statusBar().showMessage(
            f"plan '{project.name}': {plan.total_duration_sec:.1f}s · "
            f"{len(project.sources)} clip(s) · {plan.transition_kind} · "
            f"cuts sync: {sync}"
            + (f" · saved {self._path}" if self._path else ""))

    # ---- clip list ----------------------------------------------------- #
    def _add_clip_path(self, path: str):
        info = probe(path)
        duration = info.duration_sec if info is not None else 5.0
        clip = ClipConfig(source_path=path, duration_sec=duration)
        self._clips.addItem(self._clips_model_item(clip))
        if info is None:
            self.statusBar().showMessage(
                f"could not probe {Path(path).name}; duration defaulted "
                f"to {duration:.1f}s", 5000)
        self._refresh_plan()

    def _pick_clips(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Add videos", "", "Video files (*.mp4 *.mov *.mkv *.avi)")
        for path in paths:
            self._add_clip_path(path)

    def _remove_selected(self):
        for item in self._clips.selectedItems():
            self._clips.takeItem(self._clips.row(item))
        self._refresh_plan()

    def _move_selected(self, delta: int):
        row = self._clips.currentRow()
        target = row + delta
        if row < 0 or not (0 <= target < self._clips.count()):
            return
        item = self._clips.takeItem(row)
        self._clips.insertItem(target, item)
        self._clips.setCurrentRow(target)
        self._refresh_plan()

    # ---- file ops ------------------------------------------------------- #
    def _save_to(self, path: str):
        save_project(self._build_project(), path)
        self._path = path
        self.statusBar().showMessage(f"saved {path}")

    def _load_from(self, path: str):
        self.project = load_project(path)
        self._path = path
        self._sync_ui_from_project()
        self._refresh_plan()

    def _sync_ui_from_project(self):
        self._name_edit.setText(self.project.name)
        self._clips.clear()
        for clip in self.project.sources:
            self._clips.addItem(self._clips_model_item(clip))
        self._bgm_edit.setText(self.project.background_music or "")
        self._sync_check.setChecked(self.project.sync_to_bpm)
        self._transition_kind.setCurrentIndex(
            list(TRANSITION_KINDS).index(self.project.transition.kind))
        self._transition_dur.setValue(self.project.transition.duration_sec)
        self._text_edit.setText(self.project.overlays.text or "")
        self._text_pos.setCurrentText(self.project.overlays.text_position)
        self._fade_in.setValue(self.project.fade_in_sec)
        self._fade_out.setValue(self.project.fade_out_sec)

    # ---- UI construction ------------------------------------------------ #
    def _clips_model_item(self, clip: ClipConfig) -> QListWidgetItem:
        item = QListWidgetItem(f"{Path(clip.source_path).name} — "
                               f"{clip.duration_sec:.1f}s")
        item.setData(Qt.UserRole, clip)
        return item

    def _panel(self, title: str, body: QWidget) -> QFrame:
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        header = QFrame()
        header.setObjectName("panelHeader")
        header.setFixedHeight(24)
        h = QHBoxLayout(header)
        h.setContentsMargins(8, 0, 8, 0)
        label = QLabel(title)
        label.setObjectName("trackHeader")
        h.addWidget(label)
        h.addStretch(1)
        layout.addWidget(header)
        layout.addWidget(body, 1)
        return panel

    def _build_ui(self):
        bar = QMenuBar(self)
        file_menu = bar.addMenu("File")
        file_menu.addAction("New", self._new_project)
        file_menu.addAction("Open…", self._open_project)
        file_menu.addSeparator()
        file_menu.addAction("Save", self._save_project)
        file_menu.addAction("Save As…", self._save_project_as)
        self.setMenuBar(bar)

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(2)
        split = QSplitter(Qt.Vertical)
        split.addWidget(self._build_editor_panel())
        split.addWidget(self._build_timeline_panel())
        split.setSizes([300, 500])
        root.addWidget(split)
        self.setCentralWidget(central)

    def _build_editor_panel(self) -> QWidget:
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        # ---- project info + clips -------------------------------------- #
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self._name_edit = QLineEdit("untitled")
        self._name_edit.textChanged.connect(lambda _: self._refresh_plan())
        left_layout.addLayout(
            self._field_row("Project name", self._name_edit))

        self._clips = QListWidget()
        self._clips.setSelectionMode(QListWidget.SingleSelection)
        left_layout.addWidget(self._clips, 1)
        row = QHBoxLayout()
        add_btn = QPushButton("+ Add videos…")
        add_btn.clicked.connect(self._pick_clips)
        row.addWidget(add_btn)
        remove_btn = QPushButton("−")
        remove_btn.clicked.connect(self._remove_selected)
        row.addWidget(remove_btn)
        up_btn = QPushButton("↑")
        up_btn.clicked.connect(lambda: self._move_selected(-1))
        row.addWidget(up_btn)
        down_btn = QPushButton("↓")
        down_btn.clicked.connect(lambda: self._move_selected(1))
        row.addWidget(down_btn)
        left_layout.addLayout(row)
        layout.addWidget(left, 2)

        # ---- BGM + transition + overlay -------------------------------- #
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(8, 4, 8, 4)

        bgm_row = QHBoxLayout()
        self._bgm_edit = QLineEdit()
        self._bgm_edit.setReadOnly(True)
        self._bgm_edit.setPlaceholderText("no background music")
        bgm_row.addWidget(self._bgm_edit, 1)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._pick_bgm)
        bgm_row.addWidget(browse)
        clear = QPushButton("Clear")
        clear.clicked.connect(self._clear_bgm)
        bgm_row.addWidget(clear)
        right_layout.addLayout(self._field_row("BGM", bgm_row))

        self._sync_check = QCheckBox("sync visual cuts to BGM beats")
        self._sync_check.toggled.connect(lambda _: self._refresh_plan())
        right_layout.addWidget(self._sync_check)

        self._transition_kind = QComboBox()
        self._transition_kind.addItems(TRANSITION_KINDS)
        self._transition_kind.currentIndexChanged.connect(
            lambda _: self._refresh_plan())
        right_layout.addLayout(
            self._field_row("Transition", self._transition_kind))
        self._transition_dur = QDoubleSpinBox()
        self._transition_dur.setRange(0.0, 30.0)
        self._transition_dur.setSingleStep(0.1)
        self._transition_dur.setValue(0.5)
        self._transition_dur.valueChanged.connect(
            lambda _: self._refresh_plan())
        right_layout.addLayout(
            self._field_row("Transition duration (s)", self._transition_dur))

        self._text_edit = QLineEdit()
        self._text_edit.setPlaceholderText("title / text overlay (optional)")
        self._text_edit.textChanged.connect(lambda _: self._refresh_plan())
        right_layout.addLayout(self._field_row("Text overlay", self._text_edit))
        self._text_pos = QComboBox()
        self._text_pos.addItems(TEXT_POSITIONS)
        right_layout.addLayout(self._field_row("Text position", self._text_pos))

        fades = QHBoxLayout()
        self._fade_in = QDoubleSpinBox()
        self._fade_in.setRange(0.0, 60.0)
        self._fade_in.setSingleStep(0.1)
        self._fade_in.valueChanged.connect(lambda _: self._refresh_plan())
        fades.addWidget(self._label("fade-in"))
        fades.addWidget(self._fade_in)
        self._fade_out = QDoubleSpinBox()
        self._fade_out.setRange(0.0, 60.0)
        self._fade_out.setSingleStep(0.1)
        self._fade_out.valueChanged.connect(lambda _: self._refresh_plan())
        fades.addWidget(self._label("fade-out"))
        fades.addWidget(self._fade_out)
        right_layout.addLayout(fades)

        self._render_btn = QPushButton("Automix & Render")
        self._render_btn.setEnabled(False)
        self._render_btn.setToolTip(
            "Available in Phase I-2 (needs the frame pipeline, Phase H)")
        right_layout.addWidget(self._render_btn)
        right_layout.addStretch(1)
        layout.addWidget(right, 3)
        return container

    def _build_timeline_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        header = QFrame()
        header.setObjectName("panelHeader")
        header.setFixedHeight(28)
        h = QHBoxLayout(header)
        h.setContentsMargins(8, 0, 8, 0)
        title = QLabel("Sequence preview (plan)")
        title.setObjectName("trackHeader")
        h.addWidget(title)
        h.addStretch(1)
        layout.addWidget(header)
        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        labels = QFrame()
        labels.setFixedWidth(140)
        labels_layout = QVBoxLayout(labels)
        labels_layout.setContentsMargins(8, _RULER_H, 8, 0)
        labels_layout.setSpacing(0)
        for text, color in (("V · Clips", "#4d8eff"),
                            ("A · BGM/VO", "#adc6ff")):
            row = QLabel(text)
            row.setObjectName("trackHeader")
            row.setStyleSheet(
                f"color: {color}; padding: {_LANE_H // 2 - 14}px 0; "
                "border-bottom: 1px solid #424754;")
            labels_layout.addWidget(row)
        labels_layout.addStretch(1)
        body_layout.addWidget(labels)
        self.timeline = TimelineWidget()
        body_layout.addWidget(self.timeline, 1)
        layout.addWidget(body, 1)
        return panel

    # ---- small helpers -------------------------------------------------- #
    def _field_row(self, label: str, widget) -> QHBoxLayout:
        from PySide6.QtWidgets import QLayout

        row = QHBoxLayout()
        row.addWidget(self._label(label))
        if isinstance(widget, QLayout):
            row.addLayout(widget)
        else:
            row.addWidget(widget, 1)
        return row

    def _label(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("trackHeader")
        return label

    def _new_project(self):
        self.project = new_project()
        self._path = None
        self._sync_ui_from_project()
        self._refresh_plan()

    def _open_project(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open project", "", "Project files (*.json)")
        if path:
            self._load_from(path)

    def _save_project(self):
        if self._path:
            self._save_to(self._path)
        else:
            self._save_project_as()

    def _save_project_as(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Save project", "project.json", "Project files (*.json)")
        if path:
            self._save_to(path)

    def _pick_bgm(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose background music",
            "", "Audio files (*.wav *.mp3 *.m4a *.ogg)")
        if path:
            self._bgm_edit.setText(path)
            self._refresh_plan()

    def _clear_bgm(self):
        self._bgm_edit.clear()
        self._refresh_plan()
