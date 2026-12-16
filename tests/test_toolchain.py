import asyncio
import os
import stat
import sys
from pathlib import Path

import pytest

from ng_migrator import compiler_loop, toolchain

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX npx shims")


def _npx(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    f = d / "npx"
    f.write_text("#!/bin/sh\necho fake-npx \"$@\"\n")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return d


def _nvm(home: Path, *versions: str) -> Path:
    for v in versions:
        _npx(home / ".nvm" / "versions" / "node" / v / "bin")
    return home / ".nvm"


BARE = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}


def test_path_already_has_npx(tmp_path):
    d = _npx(tmp_path / "bin")
    assert toolchain.node_bin_dir({"PATH": str(d)}, home=tmp_path) is None
    assert toolchain.node_env({"PATH": str(d)}, home=tmp_path)["PATH"] == str(d)


def test_bare_path_finds_newest_nvm(tmp_path, monkeypatch):
    monkeypatch.delenv("NVM_DIR", raising=False)
    _nvm(tmp_path, "v16.13.2", "v22.22.1", "v18.4.0")
    d = toolchain.node_bin_dir(BARE, home=tmp_path)
    assert d == tmp_path / ".nvm/versions/node/v22.22.1/bin"
    env = toolchain.node_env(BARE, home=tmp_path)
    assert env["PATH"].startswith(str(d) + os.pathsep)


def test_nvm_default_alias_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("NVM_DIR", raising=False)
    root = _nvm(tmp_path, "v18.20.4", "v22.22.1")
    (root / "alias").mkdir()
    (root / "alias" / "default").write_text("18\n")
    assert toolchain.node_bin_dir(BARE, home=tmp_path) == root / "versions/node/v18.20.4/bin"


def test_override_env(tmp_path):
    d = _npx(tmp_path / "custom")
    assert toolchain.node_bin_dir({**BARE, "NG_MIGRATOR_NODE_BIN": str(d)}, home=tmp_path) == d


def test_run_build_reports_missing_npx(tmp_path, monkeypatch):
    monkeypatch.setattr(compiler_loop, "node_env", lambda: {"PATH": str(tmp_path / "empty")})
    res = asyncio.run(compiler_loop.run_build(tmp_path, "tsc"))
    assert not res.ok and "npx was not found" in res.output and "NG_MIGRATOR_NODE_BIN" in res.output


def test_run_build_uses_discovered_npx(tmp_path, monkeypatch):
    d = _npx(tmp_path / "nodebin")
    monkeypatch.setattr(compiler_loop, "node_env", lambda: toolchain.node_env({**BARE, "NG_MIGRATOR_NODE_BIN": str(d)}))
    res = asyncio.run(compiler_loop.run_build(tmp_path, "tsc"))
    assert res.ok and "fake-npx --no-install tsc" in res.output
