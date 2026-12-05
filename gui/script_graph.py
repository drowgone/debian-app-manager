"""Interactive native Qt dependency view; no web assets or network."""
from math import cos, sin, tau, isfinite

from PySide6.QtCore import Qt, QPointF, QTimer, Signal
from PySide6.QtGui import QColor, QBrush, QPen, QPainter
from PySide6.QtWidgets import (QCheckBox, QDialog, QGraphicsItem, QGraphicsPathItem,
                               QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel, QPushButton, QVBoxLayout)
from PySide6.QtGui import QPainterPath
from gui.i18n import tr

PALETTE = {
    "package":"#5364bd", "project":"#b46324", "app":"#8848a8", "virtualenv":"#14777e",
}


class GraphView(QGraphicsView):
    zoom_changed = Signal(float)
    min_zoom, max_zoom, zoom_step = .005, 5.0, 1.2

    def __init__(self, scene):
        super().__init__(scene)
        self.middle_pan = None
        self.zoom_floor = self.min_zoom
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)

    def zoom_by(self, factor, cursor=False):
        level = self.transform().m11()
        if not isfinite(factor) or factor <= 0 or level <= 0:
            return
        target = min(self.max_zoom, max(self.zoom_floor, level * factor))
        if target == level:
            return
        anchor = self.transformationAnchor()
        if cursor:
            self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.scale(target / level, target / level)
        self.setTransformationAnchor(anchor)
        self.zoom_changed.emit(target)

    def fit_graph(self):
        if self.scene() is None or self.scene().sceneRect().isEmpty():
            return
        self.resetTransform()
        self.fitInView(self.scene().sceneRect(),Qt.AspectRatioMode.KeepAspectRatio)
        level = self.transform().m11()
        if level > 1.25:
            self.scale(1.25/level,1.25/level)
            self.centerOn(self.scene().sceneRect().center())
        level = self.transform().m11()
        self.zoom_floor = min(self.min_zoom,level)
        self.zoom_changed.emit(level)

    def wheelEvent(self,event):
        delta = event.angleDelta()
        pixels = event.pixelDelta()
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            bar = self.horizontalScrollBar()
            amount = pixels.x() or pixels.y() or delta.x() or delta.y()
            bar.setValue(bar.value() - amount)
        elif not pixels.isNull() and not event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            for bar, amount in ((self.horizontalScrollBar(),pixels.x()),(self.verticalScrollBar(),pixels.y())):
                bar.setValue(bar.value()-amount)
        elif delta.y() or pixels.y():
            step = delta.y()/120 if delta.y() else pixels.y()/60
            self.zoom_by(self.zoom_step ** max(-4,min(4,step)),cursor=True)
        elif delta.x():
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value()-delta.x())
        else:
            super().wheelEvent(event)
            return
        event.accept()

    def keyPressEvent(self,event):
        key = event.key()
        if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            self.zoom_by(self.zoom_step)
        elif key == Qt.Key.Key_Minus:
            self.zoom_by(1/self.zoom_step)
        elif key == Qt.Key.Key_0:
            self.fit_graph()
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    def mousePressEvent(self,event):
        if event.button() == Qt.MouseButton.MiddleButton:
            self.middle_pan = event.position()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self,event):
        if self.middle_pan is None:
            super().mouseMoveEvent(event)
            return
        delta = event.position()-self.middle_pan
        self.middle_pan = event.position()
        self.horizontalScrollBar().setValue(self.horizontalScrollBar().value()-round(delta.x()))
        self.verticalScrollBar().setValue(self.verticalScrollBar().value()-round(delta.y()))
        event.accept()

    def mouseReleaseEvent(self,event):
        if event.button()==Qt.MouseButton.MiddleButton and self.middle_pan is not None:
            self.middle_pan = None
            self.viewport().unsetCursor()
            event.accept()
        else:
            super().mouseReleaseEvent(event)


class Node(QGraphicsPathItem):
    def __init__(self, key, kind, color, center, label, diagram):
        rect = (-69, -23, 138, 46)
        path = QPainterPath()
        if kind == "project":
            path.addRect(*rect)
        elif kind == "virtualenv":
            path.addEllipse(*rect)
        elif kind == "app":
            path.moveTo(-69, 0)
            path.lineTo(-49, -23)
            path.lineTo(49, -23)
            path.lineTo(69, 0)
            path.lineTo(49, 23)
            path.lineTo(-49, 23)
            path.closeSubpath()
        else:
            path.addRoundedRect(*rect, 12, 12)
        super().__init__(path)
        self.diagram, self.key = diagram, key
        self.setBrush(QBrush(QColor(color)))
        self.setPen(QPen(QColor("#e5e7eb"), 2 if center else 1))
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setZValue(1)
        self.setToolTip(label)
        self.edges = []
        title = diagram.scene.addSimpleText(label[:17] + ("…" if len(label) > 17 else ""))
        title.setParentItem(self)
        title.setBrush(QBrush(QColor("#fff")))
        title.setPos(-title.boundingRect().width()/2, -title.boundingRect().height()/2)
        title.setAcceptedMouseButtons(Qt.MouseButton.NoButton)

    def mousePressEvent(self, event):
        self.diagram.describe(self.key)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        action, key = self.diagram.recenter, self.key
        QTimer.singleShot(0,lambda: action(key))
        event.accept()

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            for line, a, b in getattr(self,"edges",()):
                line.setLine(a.x(),a.y(),b.x(),b.y())
        return super().itemChange(change, value)


class ScriptGraph(QDialog):
    def __init__(self, parent, start, nodes, edges):
        super().__init__(parent)
        self.setWindowTitle(tr("scripts.graph"))
        self.resize(790, 560)
        self.root, self.nodes, self.edges = start, nodes, edges
        self.neighbors = {}
        for a,b,why,path in edges:
            self.neighbors.setdefault(a, []).append(b)
            self.neighbors.setdefault(b, []).append(a)
        layout = QVBoxLayout(self)
        self.all = QCheckBox(tr("scripts.graph_all"))
        self.all.toggled.connect(self.draw)
        toolbar = QHBoxLayout()
        toolbar.addWidget(self.all)
        toolbar.addStretch()
        self.scene = QGraphicsScene(self)
        self.view = GraphView(self.scene)
        self.view.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.view.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.view.setAccessibleName(tr("scripts.graph"))
        self.view.setToolTip(tr("scripts.graph_nav"))
        self.zoom_in = QPushButton("+")
        self.zoom_out = QPushButton("−")
        self.zoom_fit = QPushButton(tr("scripts.graph_fit"))
        self.zoom_readout = QLabel()
        self.zoom_readout.setMinimumWidth(44)
        self.zoom_readout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for button, key in ((self.zoom_in,"graph_in"),(self.zoom_out,"graph_out"),(self.zoom_fit,"graph_fit")):
            button.setAccessibleName(tr("scripts."+key))
            button.setToolTip(tr("scripts."+key))
            button.setAutoDefault(False)
            button.setMinimumHeight(30)
        self.zoom_in.clicked.connect(lambda: self.view.zoom_by(self.view.zoom_step))
        self.zoom_out.clicked.connect(lambda: self.view.zoom_by(1/self.view.zoom_step))
        self.zoom_fit.clicked.connect(self.view.fit_graph)
        self.view.zoom_changed.connect(lambda level: self.zoom_readout.setText(f"{max(1,round(level*100))}%"))
        for widget in (self.zoom_out,self.zoom_readout,self.zoom_in,self.zoom_fit):
            toolbar.addWidget(widget)
        layout.addLayout(toolbar)
        layout.addWidget(self.view,1)
        self.details = QLabel()
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.details)
        self.draw()

    def showEvent(self,event):
        super().showEvent(event)
        self.view.fit_graph()

    def recenter(self,key):
        self.root = key
        self.draw()

    def describe(self,key):
        label,kind,updated,path = self.nodes[key]
        lines = [label, tr("scripts."+kind), path]
        for a,b,why,evidence in self.edges:
            if key in (a,b):
                other = self.nodes[b if key == a else a][0]
                lines.append(f"{'→' if key==a else '←'} {other} · {why}" + (f" · {evidence}" if evidence else ""))
                if len(lines) >= 8:
                    break
        self.details.setText("\n".join(s for s in lines if s))

    def draw(self,*_):
        self.scene.clear()
        layers = [[self.root]]
        selected = {self.root}
        while len(selected) < 120:
            next_layer = []
            for key in layers[-1]:
                for other in self.neighbors.get(key,()):
                    if other not in selected and len(selected) < 120:
                        selected.add(other)
                        next_layer.append(other)
            if not next_layer:
                break
            layers.append(next_layer)
            if not self.all.isChecked():
                break
        items = {}
        radius = 0
        for layer in layers:
            radius = max(radius + 155, len(layer)*170/tau) if layer != layers[0] else 0
            for i,key in enumerate(layer):
                title,kind,updated,_ = self.nodes[key]
                angle = tau*i/len(layer)
                node = Node(key,kind,"#147543" if updated else PALETTE[kind],key==self.root,
                            ("↑ " if updated else "")+title,self)
                self.scene.addItem(node)
                node.setPos(QPointF(radius*cos(angle), radius*sin(angle)))
                items[key] = node
        for a,b,why,evidence in self.edges:
            if a in items and b in items:
                n,m = items[a],items[b]
                line = self.scene.addLine(n.x(), n.y(), m.x(), m.y(), QPen(QColor("#8995ad"),1.5))
                line.setToolTip(why + (" · " + evidence if evidence else ""))
                n.edges.append((line,n,m))
                m.edges.append((line,n,m))
        self.scene.setSceneRect(self.scene.itemsBoundingRect().adjusted(-40,-40,40,40))
        self.view.fit_graph()
        self.describe(self.root)
        if len(selected)>=120:
            self.details.setText(self.details.text()+"\n"+tr("scripts.graph_limit"))
