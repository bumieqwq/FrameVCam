"""Modern dark studio theme stylesheet (Windows & macOS 12.7 compatible)."""

DARK_STYLESHEET = """
QMainWindow, QDialog {
    background-color: #0B1120;
    color: #E2E8F0;
    font-family: "Microsoft YaHei UI", "PingFang SC", "Segoe UI", "Helvetica Neue", Arial, sans-serif;
    font-size: 13px;
}

QLabel {
    color: #CBD5E1;
}

QWidget#TopBar {
    background-color: #111827;
    border-bottom: 1px solid #1E293B;
}

QFrame#Card {
    background-color: #111827;
    border: 1px solid #1E293B;
    border-radius: 10px;
}

QLabel#CardTitle {
    color: #94A3B8;
    font-size: 12px;
    font-weight: 600;
    letter-spacing: 0.4px;
}

QLabel#MutedLabel {
    color: #94A3B8;
    font-size: 12px;
}

QLabel#StatusBadgeOk {
    color: #22C55E;
    font-weight: 600;
}

QLabel#StatusBadgeIdle {
    color: #94A3B8;
    font-weight: 500;
}

QLabel#StatusBadgeWarn {
    color: #F59E0B;
    font-weight: 600;
}

QPushButton {
    background-color: #1E293B;
    color: #E2E8F0;
    border: 1px solid #334155;
    border-radius: 7px;
    padding: 6px 12px;
    font-weight: 500;
}

QPushButton:hover {
    background-color: #273449;
    border-color: #475569;
}

QPushButton:pressed {
    background-color: #0F172A;
}

QPushButton:disabled {
    color: #64748B;
    background-color: #0F172A;
    border-color: #1E293B;
}

QPushButton#PrimaryBtn {
    background-color: #2563EB;
    border-color: #3B82F6;
    color: #FFFFFF;
    font-weight: 600;
}

QPushButton#PrimaryBtn:hover {
    background-color: #1D4ED8;
}

QPushButton#DangerBtn {
    background-color: #DC2626;
    border-color: #EF4444;
    color: #FFFFFF;
    font-weight: 600;
}

QPushButton#DangerBtn:hover {
    background-color: #B91C1C;
}

QPushButton#SuccessBtn {
    background-color: #16A34A;
    border-color: #22C55E;
    color: #FFFFFF;
    font-weight: 600;
}

QPushButton#SuccessBtn:hover {
    background-color: #15803D;
}

QPushButton:checked {
    background-color: #1D4ED8;
    border-color: #60A5FA;
    color: #FFFFFF;
}

QComboBox, QSpinBox, QLineEdit {
    background-color: #0F172A;
    color: #E2E8F0;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 5px 8px;
}

QComboBox:hover, QSpinBox:hover, QLineEdit:hover {
    border-color: #475569;
}

QComboBox::drop-down {
    border: none;
    width: 20px;
}

QComboBox QAbstractItemView {
    background-color: #111827;
    color: #E2E8F0;
    selection-background-color: #2563EB;
    border: 1px solid #334155;
}

QCheckBox {
    color: #CBD5E1;
    spacing: 8px;
}

QScrollArea {
    border: none;
    background: transparent;
}

QScrollArea > QWidget > QWidget {
    background: transparent;
}

QScrollBar:vertical {
    background: #0B1120;
    width: 8px;
    margin: 0px;
}

QScrollBar::handle:vertical {
    background: #334155;
    border-radius: 4px;
    min-height: 24px;
}

QScrollBar::handle:vertical:hover {
    background: #475569;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}

QStatusBar {
    background-color: #0F172A;
    color: #94A3B8;
    border-top: 1px solid #1E293B;
}
"""
