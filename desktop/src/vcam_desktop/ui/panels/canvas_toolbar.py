"""Minimalist canvas toolbar: segmented Crop/Preview toggle, concise aspect chips, sync size."""

from __future__ import annotations

from PySide6.QtWidgets import QHBoxLayout, QPushButton, QWidget

from vcam_desktop.ui.i18n import tr
from vcam_desktop.ui.icons import icon_size, load_icon
from vcam_desktop.ui.theme import PALETTE
from vcam_desktop.ui.widgets import SegmentedBar, make_divider

ASPECT_CHIP_KEYS: tuple[tuple[str, str, str], ...] = (
    ("match_input", "canvas.aspect_match_input", "canvas.aspect_match_input_tip"),
    ("match_output", "canvas.aspect_match_output", "canvas.aspect_match_output_tip"),
    ("16:9", "canvas.aspect_16_9", "canvas.aspect_16_9_tip"),
    ("9:16", "canvas.aspect_9_16", "canvas.aspect_9_16_tip"),
    ("4:3", "canvas.aspect_4_3", "canvas.aspect_4_3_tip"),
    ("1:1", "canvas.aspect_1_1", "canvas.aspect_1_1_tip"),
    ("free", "canvas.aspect_free", "canvas.aspect_free_tip"),
)


class CanvasToolbar(QWidget):
    """Compact toolbar above CropCanvas with natural vertical sizing (zero segmented clipping)."""

    def __init__(self, lang: str = "zh", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CanvasToolbar")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        self.mode_bar = SegmentedBar(self)
        self.edit_mode_btn = self.mode_bar.add_segment("edit", "", icon_name="crop", stretch=1)
        self.out_mode_btn = self.mode_bar.add_segment("output", "", icon_name="visibility-outline", stretch=1)
        layout.addWidget(self.mode_bar)

        layout.addStretch(1)

        chips_row = QHBoxLayout()
        chips_row.setContentsMargins(0, 0, 0, 0)
        chips_row.setSpacing(3)
        self.aspect_chips: dict[str, QPushButton] = {}
        for mode_key, _lbl_key, _tip_key in ASPECT_CHIP_KEYS:
            chip = QPushButton("", self)
            chip.setObjectName("ChipBtn")
            chip.setCheckable(True)
            chips_row.addWidget(chip)
            self.aspect_chips[mode_key] = chip
        layout.addLayout(chips_row)

        layout.addWidget(make_divider(vertical=True, parent=self))

        self.sync_crop_res_btn = QPushButton("", self)
        self.sync_crop_res_btn.setObjectName("GhostBtn")
        self.sync_crop_res_btn.setIcon(load_icon("aspect-ratio", PALETTE["accent_subtle_text"], 15))
        self.sync_crop_res_btn.setIconSize(icon_size(15))
        layout.addWidget(self.sync_crop_res_btn)

        self.retranslate_ui(lang)

    def retranslate_ui(self, lang: str) -> None:
        self.mode_bar.set_segment_text("edit", tr("canvas.mode_edit", lang), tooltip=tr("canvas.mode_edit_tip", lang))
        self.mode_bar.set_segment_text(
            "output",
            tr("canvas.mode_output", lang),
            tooltip=tr("canvas.mode_output_tip", lang),
        )
        for mode_key, lbl_key, tip_key in ASPECT_CHIP_KEYS:
            chip = self.aspect_chips[mode_key]
            chip.setText(tr(lbl_key, lang))
            chip.setToolTip(tr(tip_key, lang))
        self.sync_crop_res_btn.setText(tr("canvas.sync_size", lang))
        self.sync_crop_res_btn.setToolTip(tr("canvas.sync_size_tip", lang))
