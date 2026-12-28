"""Unit tests for cross-platform firewall & virtual-tunnel profile diagnostics."""

from __future__ import annotations

from vcam_desktop.net.discovery import NetworkInterface
from vcam_desktop.net.firewall import (
    build_windows_netsh_allow_command,
    evaluate_windows_firewall_state,
    parse_windows_firewall_rules,
    parse_windows_net_profiles,
)


def test_parse_windows_net_profiles_extracts_public_tunnel_nic() -> None:
    sample = """
InterfaceAlias  : WLAN
InterfaceIndex  : 7
NetworkCategory : Private

InterfaceAlias  : Tailscale
InterfaceIndex  : 14
NetworkCategory : Public

InterfaceAlias  : ZeroTier One
InterfaceIndex  : 21
NetworkCategory : Public
"""
    profiles = parse_windows_net_profiles(sample)
    assert len(profiles) == 3
    assert profiles[0].interface_alias == "WLAN"
    assert profiles[0].network_category == "Private"
    assert profiles[1].interface_alias == "Tailscale"
    assert profiles[1].interface_index == 14
    assert profiles[1].network_category == "Public"


def test_parse_windows_firewall_rules_english_and_chinese() -> None:
    sample_en = """
Rule Name:                            FrameVCam TCP 9000
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Private,Public
Grouping:
LocalIP:                              Any
RemoteIP:                             Any
Protocol:                             TCP
LocalPort:                            9000
RemotePort:                           Any
Edge traversal:                       No
Action:                               Allow
"""
    pub, priv = parse_windows_firewall_rules(sample_en, 9000)
    assert pub is True and priv is True

    sample_zh_private_only = """
规则名称:                             VCam 专用测试
----------------------------------------------------------------------
已启用:                               是
方向:                                 入站
配置文件:                             专用
本地端口:                             9000-9010
操作:                                 允许
"""
    pub2, priv2 = parse_windows_firewall_rules(sample_zh_private_only, 9005)
    assert pub2 is False and priv2 is True

    # Disabled rule must NOT count as allowed
    sample_disabled = """
Rule Name:                            Disabled Rule
Enabled:                              No
Direction:                            In
Profiles:                             Public,Private
LocalPort:                            9000
Action:                               Allow
"""
    pub3, priv3 = parse_windows_firewall_rules(sample_disabled, 9000)
    assert pub3 is False and priv3 is False


def test_evaluate_windows_firewall_state_flags_public_tunnel_without_public_rule() -> None:
    profiles = parse_windows_net_profiles(
        """
InterfaceAlias  : WLAN
InterfaceIndex  : 4
NetworkCategory : Private

InterfaceAlias  : SampleVPN
InterfaceIndex  : 12
NetworkCategory : Public
"""
    )
    ifaces = [
        NetworkInterface("WLAN", "192.168.1.10", is_virtual=False, category="physical", has_gateway=True),
        NetworkInterface("SampleVPN", "100.64.0.10", is_virtual=True, category="virtual"),
    ]

    diag_blocked = evaluate_windows_firewall_state(
        port=9000,
        profiles=profiles,
        allowed_public=False,
        allowed_private=True,
        interfaces=ifaces,
    )
    assert diag_blocked.has_public_tunnel_nic is True
    assert "SampleVPN" in diag_blocked.public_tunnel_nics
    assert diag_blocked.needs_attention is True
    assert "9000" in diag_blocked.fix_command

    diag_ok = evaluate_windows_firewall_state(
        port=9000,
        profiles=profiles,
        allowed_public=True,
        allowed_private=True,
        interfaces=ifaces,
    )
    assert diag_ok.has_public_tunnel_nic is True
    assert diag_ok.needs_attention is False

    cmd = build_windows_netsh_allow_command(9123)
    assert "localport=9123" in cmd and "profile=private,public" in cmd


def test_parse_windows_firewall_profiles_enabled_and_tunnel_hints() -> None:
    from vcam_desktop.net.firewall import (
        detect_tunnel_and_security_hints,
        parse_windows_firewall_profiles_enabled,
    )

    netsh_zh = """
域配置文件 设置:
----------------------------------------------------------------------
状态                                  关闭

专用配置文件 设置:
----------------------------------------------------------------------
状态                                  关闭

公用配置文件 设置:
----------------------------------------------------------------------
状态                                  关闭
"""
    st_zh = parse_windows_firewall_profiles_enabled(netsh_zh)
    assert st_zh == {"domain": False, "private": False, "public": False}

    netsh_en = """
Domain Profile Settings:
State                                 ON
Private Profile Settings:
State                                 ON
Public Profile Settings:
State                                 OFF
"""
    st_en = parse_windows_firewall_profiles_enabled(netsh_en)
    assert st_en == {"domain": True, "private": True, "public": False}

    ifaces = [
        NetworkInterface("WLAN", "192.0.2.10", is_virtual=False, category="physical", has_gateway=True),
        NetworkInterface("et_99_demo", "198.51.100.2", is_virtual=True, category="virtual", description="et_99_demo Tunnel"),
        NetworkInterface("ProxyTun", "198.18.0.1", is_virtual=True, category="virtual", description="Meta Tunnel"),
    ]
    profiles = parse_windows_net_profiles(
        """
InterfaceAlias  : et_99_demo
InterfaceIndex  : 42
NetworkCategory : Public
"""
    )

    # When Windows Firewall is completely OFF, needs_attention & can_elevate_windows MUST be False
    # while EasyTier / proxy TUN / third-party WFP security warnings are still surfaced!
    diag_off = evaluate_windows_firewall_state(
        port=9000,
        profiles=profiles,
        allowed_public=False,
        allowed_private=False,
        interfaces=ifaces,
        firewall_profiles_enabled=st_zh,
        process_names=["easytier-gui.exe", "HipsDaemon.exe", "mihomo.exe"],
        lang="zh",
    )
    assert diag_off.has_public_tunnel_nic is True
    assert "et_99_demo" in diag_off.public_tunnel_nics
    assert diag_off.needs_attention is False
    assert diag_off.can_elevate_windows is False
    assert diag_off.severity == "warn"
    assert "已关闭" in diag_off.summary_for("zh")
    assert any("EasyTier" in w for w in diag_off.tunnel_warnings_zh)
    assert any("火绒" in w for w in diag_off.tunnel_warnings_zh)
    assert any("TUN" in w for w in diag_off.tunnel_warnings_zh)
    assert "EasyTier" in diag_off.details_for("en")

    # Standalone hint helper
    nics, w_zh, w_en = detect_tunnel_and_security_hints(ifaces, ["easytier-core.exe"])
    assert any("et_99_demo" in n for n in nics)
    assert len(w_zh) >= 2 and len(w_en) >= 2


def test_mainwindow_open_firewall_diagnostics_does_not_crash(monkeypatch) -> None:
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox

    from vcam_desktop.net.firewall import FirewallDiagnostic
    from vcam_desktop.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    captured: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "vcam_desktop.ui.main_window.diagnose_firewall",
        lambda port, interfaces=None, lang="zh": FirewallDiagnostic(
            platform="win32",
            port=port,
            needs_attention=False,
            firewall_enabled_public=False,
            firewall_enabled_private=False,
            summary_zh="Windows 防火墙已关闭",
            summary_en="Windows Firewall disabled",
            tunnel_warnings_zh=("EasyTier 提示",),
            tunnel_warnings_en=("EasyTier hint",),
            lang=lang,
        ),
    )
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, title, text, *a, **k: captured.append((title, text)))
    monkeypatch.setattr(QMessageBox, "information", lambda _p, title, text, *a, **k: captured.append((title, text)))

    win = MainWindow()
    try:
        win._open_firewall_diagnostics()
        assert len(captured) == 1
        assert "EasyTier" in captured[0][1]
    finally:
        win.close()
        app.processEvents()

