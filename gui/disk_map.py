"""Compact, clickable disk usage bar for the main header."""
from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QRectF, Qt, QThread, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath
from PySide6.QtWidgets import QAbstractButton, QDialog, QDialogButtonBox, QGridLayout, QLabel, QToolTip, QVBoxLayout

from core.disk_usage import measure_disk
from gui.i18n import tr
from gui.theme import colors

SEGMENT_COLORS = {
    "apps": "#8170D8", "scripts": "#16A997", "documents": "#E6AB42",
    "downloads": "#DA759E", "media": "#55AEC7", "cache": "#C09BEB",
    "other": "#5B7089", "reserved": "#9C8578", "free": "#CEE4E1",
}


def format_bytes(number):
    value = float(number)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if value < 1024 or unit == "PiB":
            return f"{value:.0f} {unit}" if unit == "B" or value >= 100 else f"{value:.1f} {unit}"
        value /= 1024


class DiskWorker(QThread):
    def __init__(self, snapshot, parent):
        super().__init__(parent)
        self.snapshot = snapshot
        self.result = None

    def run(self):
        try:
            self.result = measure_disk(*self.snapshot)
        except (OSError, ValueError, RuntimeError):
            pass


class DiskMap(QAbstractButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.usage = None
        self.worker = None
        self.queued = None
        self.failed = False
        self.reveal = 1.0
        self.hovered = None
        self.lift = {}
        self.lift_start = {}
        self.setMouseTracking(True)
        self.setMinimumWidth(92)
        self.setFixedHeight(34)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(self.show_details)
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(300)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.valueChanged.connect(self.animate)
        self.hover_animation = QVariantAnimation(self)
        self.hover_animation.setDuration(165)
        self.hover_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.hover_animation.valueChanged.connect(self.animate_hover)
        self.translate()

    def animate(self, value):
        self.reveal = value
        self.update()

    def refresh(self, apps, projects, desktop=(), tools=None):
        snapshot = tuple(apps), tuple(projects), tuple(desktop), None if tools is None else tuple(tools)
        if self.worker is not None:
            self.queued = snapshot
            return
        self.worker = DiskWorker(snapshot, self)
        self.failed = False
        self.translate()
        self.worker.finished.connect(self._finished)
        self.worker.start()

    def _finished(self):
        worker, self.worker = self.worker, None
        if worker.result is not None:
            first = self.usage is None
            self.set_hovered(None)
            self.usage = worker.result
            if first:
                self.animation.setStartValue(0.0)
                self.animation.setEndValue(1.0)
                self.animation.start()
        else:
            self.failed = True
        worker.deleteLater()
        self.translate()
        if self.queued is not None:
            snapshot, self.queued = self.queued, None
            if not getattr(self.window(), "_close_pending", False):
                self.refresh(*snapshot)

    def headline(self):
        if self.usage:
            free = dict(self.usage.segments)["free"]
            key = "disk.compact" if self.width() < 175 else "disk.summary"
            return tr(key, total=format_bytes(self.usage.total), free=format_bytes(free))
        return tr("disk.unavailable" if self.failed else "disk.measuring")

    def translate(self):
        self.setAccessibleName(tr("disk.title"))
        self.setAccessibleDescription(self.headline())
        self.setToolTip(self.description())
        self.update()

    def description(self):
        if self.usage is None:
            return self.headline()
        title = tr("disk.summary", total=format_bytes(self.usage.total),
                   free=format_bytes(dict(self.usage.segments)["free"]))
        lines = [title, tr("disk.volume", path=self.usage.mount)]
        lines.extend(f"{tr('disk.' + name)}: {format_bytes(value)}" for name, value in self.usage.segments)
        lines.append(tr("disk.details_hint"))
        return "\n".join(lines)

    def track_rect(self):
        return QRectF(1, 15, self.width()-2, 17)

    def segment_rects(self):
        if not self.usage or self.usage.total <= 0:
            return
        track = self.track_rect()
        entries = [(name, value, track.width() * value / self.usage.total)
                   for name, value in self.usage.segments if value > 0]
        # Give subpixel slices a two-pixel hit target without moving any slice on hover.
        minimum = 2
        tiny = sum(width < minimum for _, _, width in entries)
        flexible = sum(width for _, _, width in entries if width >= minimum)
        scale = (track.width() - tiny * minimum) / flexible if flexible else 1.0
        x = track.left()
        for name, value, width in entries:
            width = minimum if width < minimum else width * scale
            yield name, value, QRectF(x, track.top(), width, track.height())
            x += width

    def segment_at(self, point):
        for name, value, area in self.segment_rects():
            if (area.left() <= point.x() < area.right()
                    and area.top()-3 <= point.y() <= area.bottom()):
                return name, value, area
        return None

    def animate_hover(self, amount):
        self.lift = {key: level * (1-amount) for key, level in self.lift_start.items()
                     if key != self.hovered and level * (1-amount) > .001}
        if self.hovered:
            start = self.lift_start.get(self.hovered, 0.0)
            self.lift[self.hovered] = start + (1-start) * amount
        self.update()

    def set_hovered(self, segment):
        key = segment[0] if segment else None
        if key == self.hovered:
            return
        self.hover_animation.stop()
        self.lift_start = dict(self.lift)
        self.hovered = key
        self.hover_animation.setStartValue(0.0)
        self.hover_animation.setEndValue(1.0)
        self.hover_animation.start()
        if segment:
            self.show_segment_tip(segment)
        else:
            QToolTip.hideText()

    def show_segment_tip(self, segment):
        name, value, area = segment
        anchor = QPoint(round(area.center().x()), self.height()+4)
        QToolTip.showText(self.mapToGlobal(anchor), f"{tr('disk.'+name)} · {format_bytes(value)}",
                          self, self.rect(), 10000)

    def mouseMoveEvent(self, event):
        self.set_hovered(self.segment_at(event.position()))
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.set_hovered(None)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self.set_hovered(None)
        super().hideEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            segment = self.segment_at(event.pos())
            if segment:
                self.show_segment_tip(segment)
                return True
        return super().event(event)

    @staticmethod
    def draw_segment_amount(painter, name, value, area):
        amount = format_bytes(value)
        if area.width() >= painter.fontMetrics().horizontalAdvance(amount) + 8:
            painter.setPen(QColor("#fff" if name == "other" else "#111827"))
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter, amount)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        theme = colors()
        painter.setPen(QColor(theme["text"]))
        label_font = QFont(self.font())
        label_font.setPixelSize(10)
        painter.setFont(label_font)
        label = painter.fontMetrics().elidedText(self.headline(), Qt.TextElideMode.ElideRight, self.width()-4)
        painter.drawText(QRectF(1, 0, self.width()-2, 12), Qt.AlignmentFlag.AlignCenter, label)
        track = self.track_rect()
        segments = list(self.segment_rects())
        outline = QPainterPath()
        outline.addRoundedRect(track, 6, 6)
        painter.fillPath(outline, QColor(theme["surface_alt"]))
        if self.usage and self.usage.total:
            painter.save()
            painter.setClipPath(outline)
            painter.setClipRect(QRectF(track.left(), track.top(), track.width()*self.reveal, track.height()),
                                Qt.ClipOperation.IntersectClip)
            for name, value, area in segments:
                color = QColor(SEGMENT_COLORS[name])
                if self.lift.get(name, 0):
                    color.setAlphaF(1 - .40 * self.lift[name])
                painter.fillRect(area, color)
                self.draw_segment_amount(painter, name, value, area)
            painter.restore()
        painter.setPen(QColor(theme["accent"] if self.hasFocus() or self.underMouse() else theme["border"]))
        painter.drawPath(outline)
        for name, value, area in sorted(segments, key=lambda part: part[0] == self.hovered):
            level = self.lift.get(name, 0.0)
            if not level:
                continue
            top = area.translated(0, -3 * level)
            shape = QPainterPath()
            radius = min(3 * level, top.width()/2)
            shape.addRoundedRect(top, radius, radius)
            shadow = QColor(0, 0, 0, round(54*level))
            painter.fillPath(shape.translated(0, 2*level), shadow)
            painter.fillPath(shape, QColor(SEGMENT_COLORS[name]))
            self.draw_segment_amount(painter, name, value, top)

    def show_details(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("disk.title"))
        dialog.setMinimumWidth(340)
        layout = QVBoxLayout(dialog)
        if self.usage:
            grid = QGridLayout()
            layout.addWidget(QLabel(tr("disk.volume", path=self.usage.mount)))
            layout.addWidget(QLabel(tr("disk.total", total=format_bytes(self.usage.total))))
            for row, (name, value) in enumerate(self.usage.segments):
                dot = QLabel()
                dot.setFixedSize(11, 11)
                dot.setStyleSheet(f"background:{SEGMENT_COLORS[name]}; border-radius:3px")
                grid.addWidget(dot, row, 0)
                grid.addWidget(QLabel(tr("disk." + name)), row, 1)
                grid.addWidget(QLabel(format_bytes(value)), row, 2, Qt.AlignmentFlag.AlignRight)
            layout.addLayout(grid)
            note = QLabel(tr("disk.note"))
            note.setWordWrap(True)
            layout.addWidget(note)
            if self.usage.partial:
                notice = QLabel(tr("disk.partial"))
                notice.setWordWrap(True)
                layout.addWidget(notice)
        else:
            layout.addWidget(QLabel(self.headline()))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()
        dialog.deleteLater()
