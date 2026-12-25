"""Reusable Obsidian Minimal UI primitives for FrameVCam Desktop.

All components enforce small radii (4px-6px), 1px hairline separation, zero Emoji,
and Material Symbols vector icons only.
"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE


def make_divider(*, vertical: bool = False, parent: QWidget | None = None) -> QFrame:
    """Create a crisp 1px hairline divider."""
    line = QFrame(parent)
    line.setObjectName("VLine" if vertical else "HLine")
    if vertical:
        line.setFixedWidth(1)
        line.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
    else:
        line.setFixedHeight(1)
        line.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    return line


def repolish(*widgets: QWidget) -> None:
    """Re-apply QSS rules after dynamic objectName or property changes."""
    for w in widgets:
        style = w.style()
        if style is not None:
            style.unpolish(w)
            style.polish(w)
        w.update()


class ElidedLabel(QLabel):
    """Single-line QLabel that cleanly elides overflowing text instead of expanding layouts."""

    def __init__(
        self,
        text: str = "",
        *,
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(text, parent)
        self._full_text = text
        self._elide_mode = elide_mode
        if text:
            self.setToolTip(text)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def setText(self, text: str) -> None:  # noqa: N802 - Qt API override
        self._full_text = text
        super().setText(text)
        self.setToolTip(text if text else "")
        self.updateGeometry()
        self.update()

    def text(self) -> str:
        return self._full_text

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API override
        fm = QFontMetrics(self.font())
        return QSize(fm.horizontalAdvance(self._full_text) + 4, fm.height() + 4)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API override
        fm = QFontMetrics(self.font())
        return QSize(24, fm.height() + 4)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API override
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(self.palette().color(self.foregroundRole()))
        fm = painter.fontMetrics()
        rect = self.contentsRect()
        elided = fm.elidedText(self._full_text, self._elide_mode, max(0, rect.width()))
        painter.drawText(rect, int(self.alignment() | Qt.AlignmentFlag.AlignVCenter), elided)
        painter.end()


class SegmentedBar(QFrame):
    """Compact small-radius segmented toggle bar (for mode switches or inspector tabs)."""

    current_changed = Signal(str)
    index_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SegmentedBar")
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(2, 2, 2, 2)
        self._layout.setSpacing(2)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._keys: list[str] = []
        self._buttons: dict[str, QPushButton] = {}
        self._group.idClicked.connect(self._on_id_clicked)

    def add_segment(
        self,
        key: str,
        label: str,
        *,
        icon_name: str | None = None,
        tooltip: str = "",
        stretch: int = 0,
    ) -> QPushButton:
        idx = len(self._keys)
        btn = QPushButton(label, self)
        btn.setObjectName("SegBtn")
        btn.setCheckable(True)
        if icon_name:
            btn.setIcon(load_icon(icon_name, PALETTE["text_secondary"], 15))
            btn.setIconSize(icon_size(15))
        if tooltip:
            btn.setToolTip(tooltip)
        self._group.addButton(btn, idx)
        self._layout.addWidget(btn, stretch)
        self._keys.append(key)
        self._buttons[key] = btn
        if idx == 0:
            btn.setChecked(True)
        return btn

    def count(self) -> int:
        return len(self._keys)

    def button(self, key: str) -> QPushButton:
        return self._buttons[key]

    def set_segment_text(self, key: str, label: str, *, tooltip: str | None = None) -> None:
        btn = self._buttons.get(key)
        if btn is not None:
            btn.setText(label)
            if tooltip is not None:
                btn.setToolTip(tooltip)

    def current_index(self) -> int:
        return self._group.checkedId()

    def current_key(self) -> str:
        idx = self._group.checkedId()
        if 0 <= idx < len(self._keys):
            return self._keys[idx]
        return ""

    def set_current_index(self, idx: int, *, emit_signal: bool = False) -> None:
        if not (0 <= idx < len(self._keys)):
            return
        btn = self._group.button(idx)
        if btn is not None:
            btn.setChecked(True)
            if emit_signal:
                self.index_changed.emit(idx)
                self.current_changed.emit(self._keys[idx])

    def set_current_key(self, key: str, *, emit_signal: bool = False) -> None:
        if key in self._keys:
            self.set_current_index(self._keys.index(key), emit_signal=emit_signal)

    def _on_id_clicked(self, idx: int) -> None:
        if 0 <= idx < len(self._keys):
            self.index_changed.emit(idx)
            self.current_changed.emit(self._keys[idx])


class InspectorSection(QWidget):
    """Frameless 1px-hairline divided section for Linear/DaVinci-style inspector panels."""

    def __init__(
        self,
        title: str,
        *,
        icon_name: str | None = None,
        top_divider: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.setAlignment(Qt.AlignmentFlag.AlignTop)

        if top_divider:
            outer.addWidget(make_divider(vertical=False, parent=self))

        content = QWidget(self)
        content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._content_layout = QVBoxLayout(content)
        self._content_layout.setContentsMargins(14, 11, 14, 12)
        self._content_layout.setSpacing(8)
        self._content_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        header_widget = QWidget(content)
        header_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.header_layout = QHBoxLayout(header_widget)
        self.header_layout.setContentsMargins(0, 0, 0, 2)
        self.header_layout.setSpacing(6)
        if icon_name:
            ic = QLabel(header_widget)
            ic.setPixmap(load_icon(icon_name, PALETTE["text_muted"], 15).pixmap(15, 15))
            self.header_layout.addWidget(ic)
        self.title_label = QLabel(title, header_widget)
        self.title_label.setObjectName("SectionTitle")
        self.header_layout.addWidget(self.title_label)
        self.header_layout.addStretch(1)
        self._content_layout.addWidget(header_widget)

        self.body_layout = QVBoxLayout()
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(7)
        self._content_layout.addLayout(self.body_layout)

        outer.addWidget(content)

    def set_title(self, title: str) -> None:
        self.title_label.setText(title)


class CollapsibleSection(QWidget):
    """Hairline-divided collapsible section for low-frequency maintenance actions."""

    toggled = Signal(bool)

    def __init__(
        self,
        title: str,
        *,
        expanded: bool = False,
        top_divider: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._expanded = bool(expanded)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.setAlignment(Qt.AlignmentFlag.AlignTop)

        if top_divider:
            outer.addWidget(make_divider(vertical=False, parent=self))

        wrap = QWidget(self)
        wrap.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        wrap_l = QVBoxLayout(wrap)
        wrap_l.setContentsMargins(14, 8, 14, 10)
        wrap_l.setSpacing(6)
        wrap_l.setAlignment(Qt.AlignmentFlag.AlignTop)

        self._toggle_btn = QPushButton(title, wrap)
        self._toggle_btn.setObjectName("CollapseHeaderBtn")
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.setIconSize(icon_size(15))
        self._toggle_btn.clicked.connect(self.toggle)
        wrap_l.addWidget(self._toggle_btn)

        self._body = QWidget(wrap)
        self.body_layout = QVBoxLayout(self._body)
        self.body_layout.setContentsMargins(0, 2, 0, 0)
        self.body_layout.setSpacing(7)
        wrap_l.addWidget(self._body)

        outer.addWidget(wrap)
        self._sync_visuals()

    def is_expanded(self) -> bool:
        return self._expanded

    def set_title(self, title: str, *, tooltip: str | None = None) -> None:
        self._toggle_btn.setText(title)
        if tooltip is not None:
            self._toggle_btn.setToolTip(tooltip)

    def set_expanded(self, expanded: bool) -> None:
        target = bool(expanded)
        if target == self._expanded:
            return
        self._expanded = target
        self._sync_visuals()
        self.toggled.emit(self._expanded)

    def toggle(self) -> None:
        self.set_expanded(not self._expanded)

    def _sync_visuals(self) -> None:
        self._body.setVisible(self._expanded)
        icon_name = "keyboard-arrow-up" if self._expanded else "keyboard-arrow-down"
        self._toggle_btn.setIcon(load_icon(icon_name, PALETTE["text_muted"], 15))
        self.updateGeometry()


class LinkMetricsPill(QFrame):
    """Unified single-level monospace telemetry pill: protocol, RTT, and loss inline (no nested boxes)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("MetricsPill")
        self.setFixedHeight(30)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(9, 0, 9, 0)
        layout.setSpacing(8)

        self.proto_badge = QLabel("TCP", self)
        self.proto_badge.setObjectName("ProtoBadgeIdle")
        self.proto_badge.setToolTip("当前视频流传输协议 (自动 / UDP / TCP)")
        layout.addWidget(self.proto_badge)

        self.rtt_label = QLabel("--ms", self)
        self.rtt_label.setObjectName("MetricValue")
        self.rtt_label.setProperty("level", "idle")
        self.rtt_label.setToolTip("链路往返延迟 (RTT)")
        layout.addWidget(self.rtt_label)

        self.loss_label = QLabel("--%", self)
        self.loss_label.setObjectName("MetricValue")
        self.loss_label.setProperty("level", "idle")
        self.loss_label.setToolTip("推流丢包与丢帧率")
        layout.addWidget(self.loss_label)

    def set_tooltips(self, proto_tip: str, rtt_tip: str, loss_tip: str) -> None:
        self.proto_badge.setToolTip(proto_tip)
        self.rtt_label.setToolTip(rtt_tip)
        self.loss_label.setToolTip(loss_tip)

    def reset(self) -> None:
        self.set_protocol("tcp", connected=False)
        self.rtt_label.setText("--ms")
        self.rtt_label.setProperty("level", "idle")
        self.loss_label.setText("--%")
        self.loss_label.setProperty("level", "idle")
        repolish(self.rtt_label, self.loss_label)

    def set_protocol(self, transport: str, *, connected: bool) -> None:
        if not connected:
            self.proto_badge.setText("TCP")
            self.proto_badge.setObjectName("ProtoBadgeIdle")
        elif transport == "udp":
            self.proto_badge.setText("UDP")
            self.proto_badge.setObjectName("ProtoBadgeUdp")
        else:
            self.proto_badge.setText("TCP")
            self.proto_badge.setObjectName("ProtoBadgeTcp")
        repolish(self.proto_badge)

    def set_metrics(self, rtt_ms: int, loss_pct: float) -> None:
        if rtt_ms >= 0:
            level = "ok" if rtt_ms < 40 else ("warn" if rtt_ms <= 120 else "danger")
            self.rtt_label.setText(f"{rtt_ms}ms")
            self.rtt_label.setProperty("level", level)
            repolish(self.rtt_label)
        if loss_pct >= 0.0:
            level = "ok" if loss_pct < 1.0 else ("warn" if loss_pct <= 5.0 else "danger")
            self.loss_label.setText(f"{loss_pct:.1f}%")
            self.loss_label.setProperty("level", level)
            repolish(self.loss_label)


class PopupRefreshComboBox(QComboBox):
    """QComboBox emitting `about_to_show_popup` right before expanding so dynamic lists stay fresh."""

    about_to_show_popup = Signal()

    def showPopup(self) -> None:  # noqa: N802 - Qt API override
        self.about_to_show_popup.emit()
        super().showPopup()
