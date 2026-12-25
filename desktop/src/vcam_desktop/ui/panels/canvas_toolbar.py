"""Minimalist canvas toolbar: segmented edit/output mode toggle, single-source aspect chips, sync size."""

from __future__ import annotations

from PySide6.QtWidgets import QHBoxLayout, QPushButton, QWidget

from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE
from vcam_desktop.ui.widgets import SegmentedBar, make_divider

ASPECT_CHIP_SPECS: tuple[tuple[str, str, str], ...] = (
    (
        "match_input",
        "跟随输入",
        "选框 100% 全选输入画面，并自动将输出分辨率与帧率同步跟随输入（横竖屏/切分辨率/切帧率自动联动）",
    ),
    (
        "match_output",
        "跟随输出",
        "固定虚拟摄像头输出分辨率与帧率，选框按输出比例居中最大化框选（无黑边不变形）",
    ),
    ("16:9", "16:9", "锁定 16:9 选框比例"),
    ("9:16", "9:16", "锁定 9:16 竖屏选框比例"),
    ("4:3", "4:3", "锁定 4:3 选框比例"),
    ("1:1", "1:1", "锁定 1:1 方形选框比例"),
    ("free", "自由", "自由拖动裁剪选框宽高比"),
)


class CanvasToolbar(QWidget):
    """Compact toolbar above CropCanvas holding the single source of truth for view mode & aspect ratio."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CanvasToolbar")
        self.setFixedHeight(40)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 5, 12, 5)
        layout.setSpacing(6)

        self.mode_bar = SegmentedBar(self)
        self.edit_mode_btn = self.mode_bar.add_segment(
            "edit",
            "裁剪编辑",
            icon_name="crop",
            tooltip="显示输入画面与可拖动裁剪选框",
        )
        self.out_mode_btn = self.mode_bar.add_segment(
            "output",
            "输出预览",
            icon_name="visibility-outline",
            tooltip="预览裁剪缩放后的实际输出画面",
        )
        layout.addWidget(self.mode_bar)

        layout.addStretch(1)

        self.aspect_chips: dict[str, QPushButton] = {}
        for mode_key, label, tooltip in ASPECT_CHIP_SPECS:
            chip = QPushButton(label, self)
            chip.setObjectName("ChipBtn")
            chip.setCheckable(True)
            chip.setToolTip(tooltip)
            layout.addWidget(chip)
            self.aspect_chips[mode_key] = chip

        layout.addWidget(make_divider(vertical=True, parent=self))

        self.sync_crop_res_btn = QPushButton("同步尺寸", self)
        self.sync_crop_res_btn.setObjectName("GhostBtn")
        self.sync_crop_res_btn.setToolTip("将当前裁剪选框像素宽高同步设为虚拟摄像头自定义输出分辨率")
        self.sync_crop_res_btn.setIcon(load_icon("aspect-ratio", PALETTE["accent_subtle_text"], 15))
        self.sync_crop_res_btn.setIconSize(icon_size(15))
        layout.addWidget(self.sync_crop_res_btn)
