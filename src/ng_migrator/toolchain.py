"""Find Node.js for the subprocesses the engine runs (npx, npm).

Editors often start the MCP server with a bare PATH (/usr/bin:/bin:...) that leaves out version
managers such as nvm, so `npx` is missing even though it works in the user's terminal. node_env()
returns an environment whose PATH has a directory containing npx, found in this order:

1. NG_MIGRATOR_NODE_BIN, if set
2. the inherited PATH
3. the nvm default alias, then the newest nvm-installed version
4. Volta, fnm, Homebrew and other usual install locations
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

NPX = "npx.cmd" if sys.platform == "win32" else "npx"


def _has_npx(d: Path) -> bool:
    return (d / NPX).is_file()


def _version_key(name: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", name)[:3])


def _nvm_dirs(home: Path) -> list[Path]:
    root = Path(os.environ.get("NVM_DIR") or home / ".nvm")
    versions = root / "versions" / "node"
    if not versions.is_dir():
        return []
    installed = sorted((p for p in versions.iterdir() if p.is_dir()), key=lambda p: _version_key(p.name), reverse=True)
    out: list[Path] = []
    alias = root / "alias" / "default"
    if alias.is_file():
        want = alias.read_text().strip().lstrip("v")
        for p in installed:
            v = p.name.lstrip("v")
            if v == want or v.startswith(want + "."):
                out.append(p / "bin")
                break
    out += [p / "bin" for p in installed]
    return out


def candidate_dirs(home: Path | None = None) -> list[Path]:
    home = home or Path.home()
    dirs = _nvm_dirs(home)
    dirs += [
        home / ".volta" / "bin",
        home / ".local" / "share" / "fnm" / "aliases" / "default" / "bin",
        home / "Library" / "Application Support" / "fnm" / "aliases" / "default" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ]
    if sys.platform == "win32":
        dirs += [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs"]
    return dirs


def node_bin_dir(env: dict[str, str] | None = None, home: Path | None = None) -> Path | None:
    """A directory with npx in it that is not already on PATH, or None if PATH is fine (or nothing was found)."""
    env = os.environ if env is None else env
    override = env.get("NG_MIGRATOR_NODE_BIN")
    if override and _has_npx(Path(override)):
        return Path(override)
    if shutil.which(NPX, path=env.get("PATH", "")):
        return None
    for d in candidate_dirs(home):
        if _has_npx(d):
            return d
    return None


def node_env(env: dict[str, str] | None = None, home: Path | None = None) -> dict[str, str]:
    """A copy of env (default os.environ) whose PATH can run npx and node."""
    base = dict(os.environ if env is None else env)
    d = node_bin_dir(base, home)
    if d is not None:
        base["PATH"] = os.pathsep.join(p for p in (str(d), base.get("PATH", "")) if p)
    return base
