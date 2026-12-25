"""Right-side frameless 3-tab Inspector container with per-tab scroll protection."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from vcam_desktop.ui.widgets import SegmentedBar


class InspectorPanel(QFrame):
    """DaVinci/Linear-style collapsible right inspector with 3 scrollable sections.

    Exposes `count()`, `currentIndex()`, `setCurrentIndex()`, and `widget()` so existing
    code and unit tests interacting with `_side_tabs` work seamlessly.
    """

    current_changed = Signal(int)

    def __init__(self, *, width: int = 368, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("InspectorContainer")
        self.setFixedWidth(width)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        header = QFrame(self)
        header.setObjectName("InspectorHeader")
        hdr_l = QHBoxLayout(header)
        hdr_l.setContentsMargins(12, 8, 12, 8)
        hdr_l.setSpacing(0)

        self.seg_bar = SegmentedBar(header)
        hdr_l.addWidget(self.seg_bar, 1)
        outer.addWidget(header)

        self._stack = QStackedWidget(self)
        outer.addWidget(self._stack, 1)

        self._inner_widgets: list[QWidget] = []
        self._scroll_areas: list[QScrollArea] = []
        self.seg_bar.index_changed.connect(self._on_segment_selected)

    def add_panel(self, key: str, title: str, widget: QWidget, *, icon_name: str | None = None) -> int:
        scroll = QScrollArea(self._stack)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setWidget(widget)

        idx = self._stack.addWidget(scroll)
        self._inner_widgets.append(widget)
        self._scroll_areas.append(scroll)
        self.seg_bar.add_segment(key, title, icon_name=icon_name, stretch=1)
        if idx == 0:
            self._stack.setCurrentIndex(0)
        return idx

    def count(self) -> int:
        return len(self._inner_widgets)

    def currentIndex(self) -> int:  # noqa: N802 - QTabWidget API parity
        return self._stack.currentIndex()

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802 - QTabWidget API parity
        if 0 <= index < len(self._inner_widgets):
            self._stack.setCurrentIndex(index)
            self.seg_bar.set_current_index(index, emit_signal=False)
            inner = self._inner_widgets[index]
            if inner.layout() is not None:
                inner.layout().invalidate()
                inner.layout().activate()
            self.current_changed.emit(index)

    def widget(self, index: int) -> QWidget | None:
        if 0 <= index < len(self._inner_widgets):
            return self._inner_widgets[index]
        return None

    def scroll_area(self, index: int) -> QScrollArea | None:
        if 0 <= index < len(self._scroll_areas):
            return self._scroll_areas[index]
        return None

    def set_panel_title(self, key: str, title: str) -> None:
        self.seg_bar.set_segment_text(key, title)

    def _on_segment_selected(self, index: int) -> None:
        if 0 <= index < len(self._inner_widgets):
            self._stack.setCurrentIndex(index)
            self.current_changed.emit(index)
