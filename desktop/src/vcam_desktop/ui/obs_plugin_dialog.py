"""Interactive OBS Studio plugin installation & confirmation dialog with bilingual UI."""

from __future__ import annotations

from pathlib import Path
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
)

from vcam_desktop.net.obs_plugin_installer import (
    ObsInstallCandidate,
    _path_needs_elevation,
    build_manual_install_guide,
    detect_obs_installations,
    find_built_obs_plugin_binary,
    infer_obs_root,
    install_obs_plugin,
    is_obs_portable_dir,
    normalize_obs_plugin_target,
    reveal_plugin_binary,
    uninstall_obs_plugin,
)
from vcam_desktop.ui.i18n import normalize_lang, tr
from vcam_desktop.ui.icons import icon_size, load_app_icon, load_icon
from vcam_desktop.ui.theme import DARK_STYLESHEET, PALETTE, apply_windows_dark_titlebar


class ObsPluginDialog(QDialog):
    """Lets the user pick their OBS path, install with UAC if needed, or follow manual steps."""

    def __init__(self, parent=None, lang: str = "zh") -> None:
        super().__init__(parent)
        self._lang = normalize_lang(lang)
        self.setWindowTitle(tr("obs_dlg.window_title", self._lang))
        self.setWindowIcon(load_app_icon())
        self.setModal(True)
        self.setMinimumWidth(600)
        self.resize(640, 500)
        if parent is None:
            self.setStyleSheet(DARK_STYLESHEET)

        self._candidates: list[ObsInstallCandidate] = []
        self._custom_candidates: list[ObsInstallCandidate] = []
        self._last_message = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        title = QLabel(tr("obs_dlg.title", self._lang))
        title.setObjectName("DialogTitle")
        layout.addWidget(title)

        sub = QLabel(tr("obs_dlg.sub", self._lang))
        sub.setObjectName("MutedLabel")
        sub.setWordWrap(True)
        layout.addWidget(sub)

        self._list = QListWidget()
        self._list.setMinimumHeight(140)
        self._list.setWordWrap(True)
        self._list.setSpacing(2)
        self._list.currentRowChanged.connect(self._on_selection_changed)
        layout.addWidget(self._list)

        self._target_preview_lbl = QLabel(tr("obs_dlg.target_none", self._lang))
        self._target_preview_lbl.setObjectName("PathPreview")
        self._target_preview_lbl.setWordWrap(True)
        layout.addWidget(self._target_preview_lbl)

        util_row = QHBoxLayout()
        util_row.setSpacing(8)
        self._browse_btn = QPushButton(tr("obs_dlg.browse", self._lang))
        self._browse_btn.setIcon(load_icon("tune", PALETTE["text_secondary"], 15))
        self._browse_btn.setIconSize(icon_size(15))
        self._browse_btn.clicked.connect(self._on_browse_obs_dir)

        self._refresh_btn = QPushButton(tr("obs_dlg.refresh", self._lang))
        self._refresh_btn.setIcon(load_icon("refresh", PALETTE["text_secondary"], 15))
        self._refresh_btn.setIconSize(icon_size(15))
        self._refresh_btn.clicked.connect(self._reload_candidates)

        self._reveal_btn = QPushButton(tr("obs_dlg.reveal", self._lang))
        self._reveal_btn.setToolTip(tr("obs_dlg.reveal_tip", self._lang))
        self._reveal_btn.setIcon(load_icon("link", PALETTE["accent_subtle_text"], 15))
        self._reveal_btn.setIconSize(icon_size(15))
        self._reveal_btn.clicked.connect(self._on_reveal_plugin)

        util_row.addWidget(self._browse_btn)
        util_row.addWidget(self._refresh_btn)
        util_row.addStretch(1)
        util_row.addWidget(self._reveal_btn)
        layout.addLayout(util_row)

        guide_lbl = QLabel(tr("obs_dlg.guide_title", self._lang))
        guide_lbl.setObjectName("MutedLabel")
        layout.addWidget(guide_lbl)

        self._guide_box = QTextEdit()
        self._guide_box.setReadOnly(True)
        self._guide_box.setMaximumHeight(130)
        self._guide_box.setPlainText(build_manual_install_guide(lang=self._lang))
        layout.addWidget(self._guide_box)

        act_row = QHBoxLayout()
        act_row.setSpacing(8)

        self._install_btn = QPushButton(tr("obs_dlg.install", self._lang))
        self._install_btn.setObjectName("PrimaryBtn")
        self._install_btn.setIcon(load_icon("play-arrow", "#FFFFFF", 15))
        self._install_btn.setIconSize(icon_size(15))
        self._install_btn.clicked.connect(self._on_install_clicked)

        self._uninstall_btn = QPushButton(tr("obs_dlg.uninstall", self._lang))
        self._uninstall_btn.setObjectName("DangerBtn")
        self._uninstall_btn.setIcon(load_icon("stop", "#FFFFFF", 15))
        self._uninstall_btn.setIconSize(icon_size(15))
        self._uninstall_btn.clicked.connect(self._on_uninstall_clicked)

        self._close_btn = QPushButton(tr("obs_dlg.close", self._lang))
        self._close_btn.setIcon(load_icon("close", PALETTE["text_secondary"], 15))
        self._close_btn.setIconSize(icon_size(15))
        self._close_btn.clicked.connect(self.accept)

        act_row.addWidget(self._install_btn, 1)
        act_row.addWidget(self._uninstall_btn)
        act_row.addWidget(self._close_btn)
        layout.addLayout(act_row)

        self._reload_candidates()
        apply_windows_dark_titlebar(self)

    @property
    def last_message(self) -> str:
        return self._last_message

    def _format_candidate_row(self, cand: ObsInstallCandidate) -> str:
        badges: list[str] = []
        if cand.is_running:
            badges.append(tr("obs_dlg.badge_running", self._lang))
        if cand.is_portable:
            badges.append(tr("obs_dlg.badge_portable", self._lang))
        if cand.is_installed:
            badges.append(tr("obs_dlg.badge_installed", self._lang))
        if cand.needs_elevation and sys.platform == "win32":
            badges.append(tr("obs_dlg.badge_uac", self._lang))
        badge_text = (" [" + " · ".join(badges) + "]") if badges else ""
        src_line = tr("obs_dlg.source", self._lang, hint=cand.source_hint)
        return f"{cand.label}{badge_text}\n    {src_line}"

    def _reload_candidates(self) -> None:
        detected = detect_obs_installations()
        seen = {str(c.plugin_target).lower() for c in detected}
        merged = list(detected)
        for custom in self._custom_candidates:
            key = str(custom.plugin_target).lower()
            if key not in seen:
                refreshed = ObsInstallCandidate(
                    kind=custom.kind,
                    label=custom.label,
                    obs_root=custom.obs_root,
                    plugin_target=custom.plugin_target,
                    source_hint=custom.source_hint,
                    is_portable=custom.is_portable,
                    is_running=custom.is_running,
                    needs_elevation=_path_needs_elevation(custom.plugin_target),
                    is_installed=custom.plugin_target.is_file(),
                )
                merged.append(refreshed)
                seen.add(key)

        self._candidates = merged
        self._list.clear()
        for cand in self._candidates:
            item = QListWidgetItem(self._format_candidate_row(cand))
            item.setData(Qt.ItemDataRole.UserRole, cand)
            self._list.addItem(item)

        if self._candidates:
            self._list.setCurrentRow(0)
        any_installed = any(c.is_installed for c in self._candidates)
        self._uninstall_btn.setEnabled(any_installed)
        self._guide_box.setPlainText(build_manual_install_guide(lang=self._lang))

    def selected_candidate(self) -> ObsInstallCandidate | None:
        row = self._list.currentRow()
        if 0 <= row < len(self._candidates):
            return self._candidates[row]
        return None

    def _on_selection_changed(self, row: int) -> None:
        if 0 <= row < len(self._candidates):
            cand = self._candidates[row]
            if cand.needs_elevation:
                self._target_preview_lbl.setText(tr("obs_dlg.target_uac", self._lang, path=cand.plugin_target))
            else:
                self._target_preview_lbl.setText(tr("obs_dlg.target", self._lang, path=cand.plugin_target))
            self._install_btn.setEnabled(True)
        else:
            self._target_preview_lbl.setText(tr("obs_dlg.target_none", self._lang))
            self._install_btn.setEnabled(False)

    def _add_custom_obs_dir(self, selected: Path) -> ObsInstallCandidate:
        root = infer_obs_root(selected) or selected
        target = normalize_obs_plugin_target(selected)
        portable = is_obs_portable_dir(root)
        needs_elev = _path_needs_elevation(target)
        cand = ObsInstallCandidate(
            kind="portable" if portable else "obs_dir",
            label=tr("obs_dlg.manual_label", self._lang, root=root),
            obs_root=root,
            plugin_target=target,
            source_hint=tr("obs_dlg.manual_hint", self._lang),
            is_portable=portable,
            is_running=False,
            needs_elevation=needs_elev,
            is_installed=target.is_file(),
        )
        self._custom_candidates.insert(0, cand)
        self._reload_candidates()
        for idx, c in enumerate(self._candidates):
            if str(c.plugin_target).lower() == str(target).lower():
                self._list.setCurrentRow(idx)
                return c
        return cand

    def _on_browse_obs_dir(self) -> None:
        start_dir = str(Path(r"C:\Program Files")) if sys.platform == "win32" else str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, tr("obs_dlg.title", self._lang), start_dir)
        if not chosen:
            return
        self._add_custom_obs_dir(Path(chosen))

    def _on_reveal_plugin(self) -> None:
        src = find_built_obs_plugin_binary()
        ok, msg = reveal_plugin_binary(src)
        self._last_message = msg
        if not ok:
            QMessageBox.warning(self, tr("obs_dlg.window_title", self._lang), msg)
        else:
            QMessageBox.information(
                self,
                tr("obs_dlg.window_title", self._lang),
                f"{msg}\n\n{build_manual_install_guide(src, lang=self._lang)}",
            )

    def _on_install_clicked(self) -> None:
        cand = self.selected_candidate()
        if cand is None:
            return
        ok, msg = install_obs_plugin(target_path=cand.plugin_target, elevated=True)
        self._last_message = msg
        self._reload_candidates()
        if ok:
            QMessageBox.information(self, tr("obs_dlg.window_title", self._lang), msg)
        else:
            QMessageBox.warning(self, tr("obs_dlg.window_title", self._lang), msg)

    def _on_uninstall_clicked(self) -> None:
        ok, msg = uninstall_obs_plugin(elevated=True)
        self._last_message = msg
        self._reload_candidates()
        if ok:
            QMessageBox.information(self, tr("obs_dlg.window_title", self._lang), msg)
        else:
            QMessageBox.warning(self, tr("obs_dlg.window_title", self._lang), msg)
