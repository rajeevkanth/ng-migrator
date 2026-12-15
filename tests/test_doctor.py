"""Preflight checks: version parsing, mirror discovery and blocked-registry reporting (no network)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ng_migrator import doctor


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for var in ("UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_INDEX_URL", "UV_CONFIG_FILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def test_parse_version():
    assert doctor.parse_version("v22.22.1") == (22, 22, 1)
    assert doctor.parse_version("10.9.4\n") == (10, 9, 4)
    assert doctor.parse_version("nope") is None


@pytest.mark.parametrize(
    "out,ok",
    [("v18.19.0", True), ("v22.1.0", True), ("v18.4.0", False), ("v16.20.2", False), (None, False)],
)
def test_check_node(monkeypatch, out, ok):
    monkeypatch.setattr(doctor, "_cmd_output", lambda cmd: out)
    assert doctor.check_node().ok is ok


def test_index_from_uv_toml_default_index(tmp_path):
    cfg = tmp_path / "uv.toml"
    cfg.write_text('[[index]]\nurl = "https://other/simple/"\n\n[[index]]\nurl = "https://mirror/pypi/simple/"\ndefault = true\n')
    assert doctor.index_from_uv_toml(cfg) == "https://mirror/pypi/simple/"


def test_index_from_uv_toml_legacy_keys(tmp_path):
    cfg = tmp_path / "uv.toml"
    cfg.write_text('index-url = "https://legacy/simple/"\n')
    assert doctor.index_from_uv_toml(cfg) == "https://legacy/simple/"
    cfg.write_text('[pip]\nindex-url = "https://pip/simple/"\n')
    assert doctor.index_from_uv_toml(cfg) == "https://pip/simple/"
    cfg.write_text("not = [valid")
    assert doctor.index_from_uv_toml(cfg) is None


def test_pypi_index_precedence(monkeypatch, tmp_path):
    assert doctor.pypi_index() == (doctor.PYPI_DEFAULT, "default")
    cfg = tmp_path / "xdg" / "uv" / "uv.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[[index]]\nurl = "https://mirror/simple/"\ndefault = true\n')
    assert doctor.pypi_index() == ("https://mirror/simple/", str(cfg))
    monkeypatch.setenv("UV_DEFAULT_INDEX", "https://env/simple/")
    assert doctor.pypi_index() == ("https://env/simple/", "UV_DEFAULT_INDEX")


def test_blocked_public_pypi_probes_files_host(monkeypatch):
    probed = []

    def fake_probe(url, timeout=10.0):
        probed.append(url)
        return False, "unreachable (Socket is not connected)"

    monkeypatch.setattr(doctor, "probe", fake_probe)
    c = doctor.check_pypi()
    assert probed == [doctor.PYPI_FILES_HOST]
    assert not c.ok and not c.required
    assert "uv.toml" in c.hint


def test_blocked_npm_registry_is_required_failure(monkeypatch):
    monkeypatch.setattr(doctor, "_cmd_output", lambda cmd: "https://registry.npmjs.org/")
    monkeypatch.setattr(doctor, "probe", lambda url, timeout=10.0: (False, "unreachable"))
    c = doctor.check_npm_registry()
    assert not c.ok and c.required
    assert "npm config set registry" in c.hint


def test_mirror_reachable_with_auth_status(monkeypatch):
    monkeypatch.setattr(doctor, "_cmd_output", lambda cmd: "https://user:secret@mirror/npm/")
    monkeypatch.setattr(doctor, "probe", lambda url, timeout=10.0: (True, "HTTP 401"))
    c = doctor.check_npm_registry()
    assert c.ok
    assert "secret" not in c.detail


def test_probe_tls_inspection_counts_as_reachable(monkeypatch):
    import ssl
    import urllib.error

    calls = []

    def fake_get(url, timeout, context):
        calls.append(context.verify_mode)
        if context.verify_mode == ssl.CERT_REQUIRED:
            raise urllib.error.URLError(ssl.SSLCertVerificationError("self-signed certificate in certificate chain"))
        return "HTTP 200"

    monkeypatch.setattr(doctor, "_get", fake_get)
    assert doctor.probe("https://mirror/") == (True, "HTTP 200, TLS-inspected")
    assert calls == [ssl.CERT_REQUIRED, ssl.CERT_NONE]


def test_probe_connection_reset_is_unreachable(monkeypatch):
    import urllib.error

    def fake_get(url, timeout, context):
        raise urllib.error.URLError(OSError(57, "Socket is not connected"))

    monkeypatch.setattr(doctor, "_get", fake_get)
    ok, detail = doctor.probe("https://files.pythonhosted.org/")
    assert not ok and "Socket is not connected" in detail
