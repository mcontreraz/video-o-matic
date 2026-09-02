"""Master frame preview + overlay/text editing (T068 split of gui_impl)."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget

class MasterPreview(QWidget):
    """16:9 WYSIWYG master frame preview (T040) + overlay editing (T047/T048).

    Paints the composed frame (from `Director.preview_frame`) scaled to fit,
    then draws GUI-only selection chrome over the overlay rects — the chrome
    never enters `preview_frame()` nor the exported media (ADR-0006 §editor
    chrome). Direct selection, drag-to-move and a bottom-right resize handle
    (aspect kept by the model) write normalized rects back to the editor with
    no modal dialogs. Text (T048) is selected and dragged the same way; its
    box is measured with the same font metrics the render uses (`text_bbox`),
    so the chrome hugs the rendered text exactly.
    """

    overlay_selected = Signal(int)              # index or -1
    overlay_moved = Signal(int, float, float)   # index, nx, ny
    overlay_resized = Signal(int, float)        # index, new normalized width
    text_selected = Signal(bool)                # text box selected?
    text_moved = Signal(float, float)           # nx, ny (anchor position)
    video_selected = Signal(bool)               # CTA video box selected?
    video_moved = Signal(str, float, float)     # item id, nx, ny
    video_resized = Signal(str, float)          # item id, new width

    _HANDLE_PX = 10
    _ANCHOR_OX = {"top-left": 0.0, "top-center": 0.5, "top-right": 1.0,
                  "center": 0.5, "bottom-left": 0.0, "bottom-center": 0.5,
                  "bottom-right": 1.0}
    _ANCHOR_OY = {"top-left": 0.0, "top-center": 0.0, "top-right": 0.0,
                  "center": 0.5, "bottom-left": 1.0, "bottom-center": 1.0,
                  "bottom-right": 1.0}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("previewFrame")
        self.setMinimumHeight(180)
        self.setFocusPolicy(Qt.ClickFocus)
        self.frame = None                  # last composed BGR frame
        self._images: list = []            # mutable copy for chrome/live drag
        self._png_wh: dict = {}            # path → (w, h)
        self._selected = -1
        self._drag = None
        self._placeholder = "master preview — click the timeline to scrub"
        self._text: str | None = None
        self._text_font_size = 48
        self._text_anchor = "center"
        self._text_x = 0.5
        self._text_y = 0.5
        self._text_selected = False
        self._videos: list = []            # T073: [{id, z, rect}] chrome
        self._video_selected = False
        self._selected_video_id: str | None = None

    # ---- public API -------------------------------------------------- #
    def set_placeholder(self, text: str):
        self._placeholder = text
        self.frame = None
        self._images = []
        self._videos = []
        self._selected = -1
        self._text_selected = False
        self.update()

    def set_frame(self, bgr, images=(), videos=()):
        self.frame = bgr
        self._images = [replace(o) for o in images]
        self._videos = list(videos)
        self.update()

    def set_selection(self, index: int):
        self._selected = index
        self.update()

    def set_text_placement(self, text: str | None, font_size: int,
                           anchor: str, x: float, y: float):
        """Text placement for chrome/hit-test (T048, same metrics as render)."""
        self._text = text
        self._text_font_size = font_size
        self._text_anchor = anchor
        self._text_x, self._text_y = x, y
        self.update()

    def set_text_selected(self, selected: bool):
        self._text_selected = selected
        self.update()

    def set_video_selected(self, selected: bool, video_id: str | None = None):
        """T073: select a CTA video overlay for chrome + inspector."""
        self._video_selected = selected
        self._selected_video_id = video_id
        self.update()

    def _video_display_rect(self, entry, display: QRectF) -> QRectF:
        """Map a video entry's full-frame pixel rect into display space."""
        if self.frame is None:
            return QRectF()
        fh, fw = self.frame.shape[:2]
        px, py, pw, ph = entry["rect"]
        sx, sy = display.width() / fw, display.height() / fh
        return QRectF(display.x() + px * sx, display.y() + py * sy,
                      pw * sx, ph * sy)

    # ---- geometry ---------------------------------------------------- #
    def _display_rect(self) -> QRectF:
        """Rect inside the widget where the frame is drawn (aspect kept)."""
        if self.frame is None:
            return QRectF()
        h, w = self.frame.shape[:2]
        scale = min(self.width() / w, self.height() / h)
        dw, dh = w * scale, h * scale
        return QRectF((self.width() - dw) / 2.0, (self.height() - dh) / 2.0,
                      dw, dh)

    def _overlay_rect(self, overlay, rect: QRectF) -> QRectF | None:
        """Pixel rect of `overlay` on the displayed frame.

        Uses the shared `overlays.image_rect` geometry (the exact math the
        renderer composites with), mapped from the full-frame pixel space into
        the display space so the chrome hugs the rendered overlay (T069).
        """
        if self.frame is None:
            return None
        from .overlays import image_rect

        fh, fw = self.frame.shape[:2]
        r = image_rect(overlay, (fw, fh))
        if r is None:
            return None
        px, py, pw, ph = r
        sx, sy = rect.width() / fw, rect.height() / fh
        return QRectF(rect.x() + px * sx, rect.y() + py * sy,
                      pw * sx, ph * sy)

    # ---- text chrome (T048) ------------------------------------------- #
    def _text_rect(self, display: QRectF) -> QRectF | None:
        """Display rect of the text box (same metrics as the render)."""
        if not self._text or self.frame is None:
            return None
        from .overlays import text_rect

        fh, fw = self.frame.shape[:2]
        if fw <= 0 or fh <= 0:
            return None
        # The render places text with `position=None` (free anchor) via the same
        # `text_rect` primitive — chrome reuses it for exact parity (T069).
        px, py, bw, bh = text_rect(
            self._text, (fw, fh), self._text_font_size,
            position=None, anchor=self._text_anchor,
            x=self._text_x, y=self._text_y)
        sx, sy = display.width() / fw, display.height() / fh
        return QRectF(display.x() + px * sx, display.y() + py * sy,
                      bw * sx, bh * sy)

    # ---- painting ---------------------------------------------------- #
    def paintEvent(self, event):  # noqa: N802 (Qt naming)
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#14171c"))
        if self.frame is None:
            painter.setPen(QColor("#8c909f"))
            painter.drawText(self.rect(), Qt.AlignCenter, self._placeholder)
            return
        import numpy as np
        from PySide6.QtGui import QImage, QPixmap

        h, w = self.frame.shape[:2]
        rgb = np.ascontiguousarray(self.frame[..., ::-1])
        image = QImage(rgb.data, w, h, rgb.strides[0], QImage.Format_RGB888)
        display = self._display_rect()
        painter.drawPixmap(display.toRect(), QPixmap.fromImage(image.copy()))
        # GUI-only selection chrome — never part of preview_frame / exports.
        if 0 <= self._selected < len(self._images):
            rect = self._overlay_rect(self._images[self._selected], display)
            pen = QPen(QColor("#ffd24d"), 1, Qt.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(rect)
            painter.setBrush(QColor("#ffd24d"))
            painter.setPen(Qt.NoPen)
            painter.drawRect(QRectF(rect.right() - self._HANDLE_PX,
                                    rect.bottom() - self._HANDLE_PX,
                                    self._HANDLE_PX, self._HANDLE_PX))
        if self._text_selected:
            text_rect = self._text_rect(display)
            if text_rect is not None:
                painter.setPen(QPen(QColor("#4dc9ff"), 1, Qt.DashLine))
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(text_rect)
        if self._video_selected and self._selected_video_id is not None:
            entry = next((v for v in self._videos
                          if v.get("id") == self._selected_video_id), None)
            if entry is not None:
                rect = self._video_display_rect(entry, display)
                painter.setPen(QPen(QColor("#c58fff"), 1, Qt.DashLine))
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(rect)
                painter.setBrush(QColor("#c58fff"))
                painter.setPen(Qt.NoPen)
                painter.drawRect(QRectF(rect.right() - self._HANDLE_PX,
                                        rect.bottom() - self._HANDLE_PX,
                                        self._HANDLE_PX, self._HANDLE_PX))

    # ---- overlay/text/video interaction (T047/T048/T073) ------------- #
    def _hit_video(self, pos: QPointF):
        """Topmost video entry id under `pos` (z-ordered), else None."""
        display = self._display_rect()
        best = None
        for entry in self._videos:
            if self._video_display_rect(entry, display) \
                    .adjusted(-2, -2, 2, 2).contains(pos):
                if best is None or entry.get("z", 0) >= best.get("z", 0):
                    best = entry
        return best

    def _hit_test(self, pos: QPointF) -> int:
        display = self._display_rect()
        for index in range(len(self._images) - 1, -1, -1):   # topmost first
            if self._overlay_rect(self._images[index], display) \
                    .adjusted(-2, -2, 2, 2).contains(pos):
                return index
        return -1

    def mousePressEvent(self, event):  # noqa: N802 (Qt naming)
        if self.frame is None:
            return
        display = self._display_rect()
        # The resize handle of the current selection takes priority.
        if 0 <= self._selected < len(self._images):
            sel = self._overlay_rect(self._images[self._selected], display)
            handle = QRectF(sel.right() - self._HANDLE_PX,
                            sel.bottom() - self._HANDLE_PX,
                            self._HANDLE_PX + 4, self._HANDLE_PX + 4)
            if handle.contains(event.position()):
                o = self._images[self._selected]
                self._drag = ("resize", self._selected, event.position().x(),
                              event.position().y(), o.x, o.y, o.width)
                return
        if self._video_selected and self._selected_video_id is not None:
            entry = next((v for v in self._videos
                          if v.get("id") == self._selected_video_id), None)
            if entry is not None:
                sel = self._video_display_rect(entry, display)
                handle = QRectF(sel.right() - self._HANDLE_PX,
                                sel.bottom() - self._HANDLE_PX,
                                self._HANDLE_PX + 4, self._HANDLE_PX + 4)
                if handle.contains(event.position()):
                    fh, fw = self.frame.shape[:2]
                    px, py, pw, ph = entry["rect"]
                    self._drag = ("video-resize", entry["id"],
                                  event.position().x(),
                                  event.position().y(),
                                  px / fw, py / fh, pw / fw)
                    return
        video = self._hit_video(event.position())
        index = self._hit_test(event.position())
        # Global z-order decides the winner across types (FR-E38).
        if video is not None and (
                index < 0 or video.get("z", 0)
                >= self._images[index].z_order):
            self._video_selected = True
            self._selected_video_id = video["id"]
            self.video_selected.emit(True)
            self.set_selection(-1)
            self.overlay_selected.emit(-1)
            self._text_selected = False
            self.text_selected.emit(False)
            fh, fw = self.frame.shape[:2]
            px, py, pw, ph = video["rect"]
            self._drag = ("video-move", video["id"],
                          event.position().x(), event.position().y(),
                          px / fw, py / fh, pw / fw)
            self.update()
            return
        # Images render on top of the text (render_overlay_frame draws text
        # first) → an image under the cursor wins; otherwise the text box.
        index = self._hit_test(event.position())
        if index < 0 and self._text is not None:
            text_rect = self._text_rect(display)
            if text_rect is not None and text_rect.adjusted(-2, -2, 2, 2) \
                    .contains(event.position()):
                self._text_selected = True
                self.text_selected.emit(True)
                self._drag = ("text", 0, event.position().x(),
                              event.position().y(), self._text_x,
                              self._text_y, 0.0)
                self.update()
                return
        self.set_selection(index)
        self.overlay_selected.emit(index)
        self._video_selected = False
        self.video_selected.emit(False)
        if index >= 0:
            o = self._images[index]
            self._drag = ("move", index, event.position().x(),
                          event.position().y(), o.x, o.y, o.width)
        else:
            self._text_selected = False
            self.text_selected.emit(False)
        self.update()

    def mouseMoveEvent(self, event):  # noqa: N802 (Qt naming)
        if self._drag is None:
            return
        mode, index, sx, sy, ox, oy, ow = self._drag
        display = self._display_rect()
        if display.width() <= 0 or display.height() <= 0:
            return
        if mode == "video-move":
            dx = (event.position().x() - sx) / display.width()
            dy = (event.position().y() - sy) / display.height()
            nx = min(1.0, max(0.0, ox + dx))
            ny = min(1.0, max(0.0, oy + dy))
            self.video_moved.emit(index, nx, ny)
        elif mode == "video-resize":
            ratio = (event.position().x() - sx) / max(display.width(), 1.0)
            width = min(1.0, max(0.02, ow * (1.0 + ratio)))
            self.video_resized.emit(index, width)
        elif mode == "text":
            dx = (event.position().x() - sx) / display.width()
            dy = (event.position().y() - sy) / display.height()
            self._text_x = min(1.0, max(0.0, ox + dx))
            self._text_y = min(1.0, max(0.0, oy + dy))
            self.text_moved.emit(self._text_x, self._text_y)
        elif mode == "move":
            dx = (event.position().x() - sx) / display.width()
            dy = (event.position().y() - sy) / display.height()
            overlay = replace(self._images[index],
                              x=min(1.0, max(0.0, ox + dx)),
                              y=min(1.0, max(0.0, oy + dy)))
            self._images[index] = overlay
            self.overlay_moved.emit(index, overlay.x, overlay.y)
        else:                            # resize: bottom-right handle
            sel = self._overlay_rect(self._images[index], display)
            ratio = (event.position().x() - sx) / sel.width() \
                if sel.width() > 0 else 0.0
            width = min(1.0, max(0.02, ow * (1.0 + ratio)))
            self._images[index] = replace(self._images[index], width=width)
            self.overlay_resized.emit(index, width)
        self.update()

    def mouseReleaseEvent(self, event):  # noqa: N802 (Qt naming)
        self._drag = None


