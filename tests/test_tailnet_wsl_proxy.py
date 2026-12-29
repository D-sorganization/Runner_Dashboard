"""Tests for backend/tailnet_wsl_proxy.py helpers (#5530)."""

import tailnet_wsl_proxy


def test_tailnet_wsl_proxy_helpers() -> None:
    assert tailnet_wsl_proxy.normalize_ip(" 100.64.0.7 ") is not None
    assert tailnet_wsl_proxy.is_valid_port(8321) and not tailnet_wsl_proxy.is_valid_port(True)


def test_normalize_ip_rejects_wrong_types_and_non_finite_ports() -> None:
    # Contract (#5530): scope-derived values are untrusted; wrong types fail closed as None, never raise.
    assert tailnet_wsl_proxy.normalize_ip(2130706433) is None  # type: ignore[arg-type]
    assert tailnet_wsl_proxy.normalize_ip(b"127.0.0.1") is None  # type: ignore[arg-type]
    assert tailnet_wsl_proxy.normalize_ip(["127.0.0.1"]) is None  # type: ignore[arg-type]
    assert tailnet_wsl_proxy.normalize_ip("   ") is None
    assert not tailnet_wsl_proxy.is_valid_port(float("nan"))
    assert not tailnet_wsl_proxy.is_valid_port(float("inf"))
    assert not tailnet_wsl_proxy.is_valid_port(8321.0)  # type: ignore[arg-type]
    assert not tailnet_wsl_proxy.is_valid_port("8321")  # type: ignore[arg-type]
    assert not tailnet_wsl_proxy.is_valid_port(0)
    assert not tailnet_wsl_proxy.is_valid_port(65536)


def test_verify_wsl_serve_peer_port_rejects_invalid_contract_inputs() -> None:
    base: dict[str, object] = {
        "transport_peer": "127.0.0.1",
        "transport_port": 58310,
        "server_port": 8321,
        "resolved_host": "100.64.0.7",
        "timeout": 2.0,
    }
    for bad in (
        {"transport_peer": 127001},  # type: ignore[dict-item]
        {"transport_peer": b"127.0.0.1"},  # type: ignore[dict-item]
        {"transport_port": True},
        {"transport_port": float("nan")},  # type: ignore[dict-item]
        {"transport_port": 58310.0},  # type: ignore[dict-item]
        {"server_port": 0},
        {"server_port": 70000},
        {"resolved_host": 168430151},  # type: ignore[dict-item]
        {"timeout": float("nan")},
        {"timeout": float("inf")},
        {"timeout": -1.0},
        {"timeout": 0.0},
        {"timeout": True},
        {"timeout": "2"},  # type: ignore[dict-item]
    ):
        kwargs = {**base, **bad}
        assert tailnet_wsl_proxy.verify_wsl_serve_peer_port(**kwargs) is None  # type: ignore[arg-type]


def test_run_windows_cli_rejects_invalid_timeout_without_raising() -> None:
    assert tailnet_wsl_proxy.run_windows_cli(["/bin/true"], timeout=float("nan")) is None
    assert tailnet_wsl_proxy.run_windows_cli(["/bin/true"], timeout=-1.0) is None
    assert tailnet_wsl_proxy.run_windows_cli([], timeout=1.0) is None


def test_tailscaled_whois_rejects_invalid_port_contract() -> None:
    import tailnet_identity

    assert tailnet_identity._tailscaled_whois("127.0.0.1", True) is None
    assert tailnet_identity._tailscaled_whois("127.0.0.1", 70000) is None
    assert tailnet_identity._tailscaled_whois("127.0.0.1", float("nan")) is None  # type: ignore[arg-type]
    assert tailnet_identity._tailscaled_whois(127001, 8321) is None  # type: ignore[arg-type]
