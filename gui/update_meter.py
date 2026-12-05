from PySide6.QtCore import Qt
from PySide6.QtWidgets import QGridLayout, QLabel, QProgressBar, QWidget

from gui.i18n import tr
from gui.theme import colors


class UpdateMeter(QWidget):
    """Keep measured progress visible until the next update starts."""

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QGridLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setVerticalSpacing(2)
        self.title = QLabel()
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.title, 0, 0, 1, 2)
        self.bars = {}
        self.labels = {}
        for row, phase in enumerate(("download", "install"), 1):
            label = QLabel()
            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setFixedHeight(19)
            layout.addWidget(label, row, 0)
            layout.addWidget(bar, row, 1)
            self.labels[phase] = label
            self.bars[phase] = bar
        self.failed = False
        self.state = None
        self.cancelling=False
        self.unknown = set()
        self.skipped = set()
        self.last_percent = {}
        self.hide()

    def start(self, name):
        self.name = name
        self.failed = False
        self.done = False
        self.state = None
        self.cancelling=False
        self.setToolTip("")
        self.unknown.clear()
        self.skipped.clear()
        self.last_percent = dict.fromkeys(self.bars,0)
        for bar in self.bars.values():
            bar.setRange(0,100)
            bar.setValue(0)
        self.refresh()
        self.show()

    def refresh(self):
        if not hasattr(self, "name"):
            return
        c = colors()
        title = "meter.cancelling" if self.cancelling else self.state or ("update.failed" if self.failed else "update.success" if self.done else "update.running")
        self.title.setText(tr(title, name=self.name))
        for phase, bar in self.bars.items():
            self.labels[phase].setText(tr("meter." + phase))
            bar.setAccessibleName(tr("meter." + phase))
            color = "#b52239" if self.failed else "#2464a0" if phase == "download" else "#247343"
            bar.setStyleSheet(f"QProgressBar {{background: {c['surface']}; border: 1px solid {color};"
                              f"border-radius: 3px;}} QProgressBar::chunk {{background: {color};}}")
            # Keep the number on a uniform background regardless of fill width.
            bar.setTextVisible(False)
            self._label(phase)
            self.labels[phase].setStyleSheet(f"color: {c['text']};")

    def _label(self,phase):
        if phase in self.skipped:
            progress=tr("meter.skipped")
        elif phase in self.unknown:
            progress=tr("meter.unknown")
        else:
            progress=f"{self.bars[phase].value()}%"
        self.labels[phase].setText(f"{tr('meter.' + phase)}  {progress}")

    def record(self, phase, percent):
        if phase == "error":
            self.finish(False, "")
            return
        if self.failed or self.done:
            return
        if phase in ("prepare","verify"):
            self.state="meter."+phase
            self.refresh()
            return
        if self.state:
            self.state=None
            self.refresh()
        if phase == "download_skipped":
            self.skipped.add("download")
            self.unknown.discard("download")
            self.bars["download"].setRange(0,100)
            self.bars["download"].setValue(0)
            self._label("download")
            return
        if phase not in self.bars:
            return
        bar = self.bars[phase]
        if percent is None:
            self.unknown.add(phase)
            bar.setRange(0,0)
        else:
            self.unknown.discard(phase)
            value=max(0,min(percent,100))
            self.last_percent[phase]=value
            bar.setRange(0,100)
            bar.setValue(value)
        self._label(phase)

    def set_cancelling(self):
        self.cancelling=True
        self.refresh()

    def finish(self, ok, detail, *, outcome=None):
        self.failed = not ok
        self.cancelling=False
        self.state = {"unchanged":"meter.unchanged","skipped":"meter.cancelled"}.get(outcome)
        self.done = ok
        if ok:
            self.unknown.clear()
        for phase,bar in self.bars.items():
            bar.setRange(0,100)
            bar.setValue(100 if ok and outcome not in ("unchanged","skipped") and phase not in self.skipped else self.last_percent.get(phase,0))
        self.setToolTip(detail)
        self.refresh()
        if detail and ok:
            self.title.setText(self.title.text()+" · "+detail)
