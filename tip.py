# -*- coding: utf-8 -*-
"""自绘悬停提示，替代系统 QToolTip

系统 QToolTip 在 Windows 深色主题下由原生主题直接绘制：既不认 QApplication 级
样式表，也不认 QPalette 的 ToolTipBase / ToolTipText，尺寸还会算错（内容被压成
一条，字几乎看不见）。与其和它较劲，不如整块接管：拦截所有 ToolTip 事件，
改用一块自绘气泡，浅色底 + 深色字，自动换行、自动避让窗口边缘。

气泡做成主窗口的子控件（而不是独立顶层窗口），这样它的生命周期跟着窗口走，
不会在程序退出时和 QApplication 的清理顺序打架。
"""
from PyQt5.QtCore import QEvent, QObject, QRect, QRectF, Qt
from PyQt5.QtGui import QColor, QCursor, QFont, QFontMetrics, QPainter, QPen
from PyQt5.QtWidgets import QWidget

from theme import COLORS

_TEXT_COLOR = str(COLORS["text"])
_BORDER_COLOR = str(COLORS["border_strong"])
_BG_COLOR = "#ffffff"


class TipBubble(QWidget):
    """无边框圆角提示气泡：白底 / 深灰字 / 细边框，鼠标可穿透"""

    MAX_WIDTH = 360
    PAD_X = 10
    PAD_Y = 7
    RADIUS = 6
    GAP_X = 14
    GAP_Y = 20

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.NoFocus)
        self._text = ""
        self._font = QFont("Microsoft YaHei UI")
        self._font.setPixelSize(15)
        self._metrics = QFontMetrics(self._font)
        self.hide()

    def show_text(self, text, anchor):
        """anchor 为全局坐标；气泡优先出现在锚点右下方，越界时自动回收"""
        if not text:
            self.hide()
            return
        self._text = text
        bounds = self._metrics.boundingRect(
            QRect(0, 0, self.MAX_WIDTH, 10000), Qt.TextWordWrap | Qt.AlignLeft, text)
        self.resize(min(self.MAX_WIDTH, bounds.width()) + self.PAD_X * 2 + 2,
                    bounds.height() + self.PAD_Y * 2 + 2)
        self._move_near(anchor)
        self.show()
        self.raise_()
        self.update()

    def _move_near(self, anchor):
        host = self.parentWidget()
        if host is None:
            return
        local = host.mapFromGlobal(anchor)
        area = host.rect()
        x = local.x() + self.GAP_X
        y = local.y() + self.GAP_Y
        if x + self.width() > area.right():
            x = local.x() - self.width() - (self.GAP_X - 2)
        if y + self.height() > area.bottom():
            y = local.y() - self.height() - (self.GAP_Y - 6)
        x = max(area.left() + 4, min(x, area.right() - self.width() - 4))
        y = max(area.top() + 4, min(y, area.bottom() - self.height() - 4))
        self.move(x, y)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        body = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(QColor(_BORDER_COLOR), 1))
        painter.setBrush(QColor(_BG_COLOR))
        painter.drawRoundedRect(body, self.RADIUS, self.RADIUS)
        painter.setPen(QColor(_TEXT_COLOR))
        painter.setFont(self._font)
        painter.drawText(self.rect().adjusted(self.PAD_X, self.PAD_Y, -self.PAD_X, -self.PAD_Y),
                         Qt.TextWordWrap | Qt.AlignLeft | Qt.AlignTop, self._text)
        painter.end()


class ToolTipFilter(QObject):
    """装到 QApplication 上：所有控件的 ToolTip 事件都改成自绘气泡"""

    def __init__(self, bubble, parent=None):
        super().__init__(parent)
        self.bubble = bubble

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind == QEvent.ToolTip:
            text = obj.toolTip() if hasattr(obj, "toolTip") else ""
            if text and self.bubble is not None:
                self.bubble.show_text(text, QCursor.pos())
                return True  # 吃掉事件，系统 QToolTip 不再弹
            elif self.bubble is not None:
                self.bubble.hide()
        elif kind in (QEvent.Leave, QEvent.MouseButtonPress, QEvent.Wheel, QEvent.Hide):
            if self.bubble is not None and self.bubble.isVisible():
                self.bubble.hide()
        return False
