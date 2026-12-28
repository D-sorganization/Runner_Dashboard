"""Tests for backend/tailnet_wsl_proxy.py helpers (#5530)."""

import tailnet_wsl_proxy


def test_tailnet_wsl_proxy_helpers() -> None:
    assert tailnet_wsl_proxy.normalize_ip(" 100.64.0.7 ") is not None
    assert tailnet_wsl_proxy.is_valid_port(8321) and not tailnet_wsl_proxy.is_valid_port(True)
