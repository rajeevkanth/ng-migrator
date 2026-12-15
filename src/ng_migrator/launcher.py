"""How should Copilot (and the agent's terminal) launch ng-migrator on this machine?

`copilot-setup` writes MCP configs and the agent file with a launch command. To keep that
portable, it detects how the running copy was installed from its PEP 610 `direct_url.json`:

* installed from a Git URL (e.g. `uvx --from git+https://github.com/org/repo ng-migrator ...`)
  -> `uvx --from git+<url>[@<rev>] ng-migrator`
* installed from an index (PyPI) -> `uvx ng-migrator`
* editable / local checkout       -> absolute path of the local executable
"""

from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

DIST_NAME = "ng-migrator"


@dataclass(frozen=True)
class Launcher:
    command: str
    prefix_args: tuple[str, ...]  # args before the subcommand
    mode: str  # "git" | "pypi" | "local"

    def args(self, *sub: str) -> list[str]:
        return [*self.prefix_args, *sub]

    def shell(self, *sub: str) -> str:
        """Command line for humans / the agent's terminal."""
        return " ".join([self.command, *self.prefix_args, *sub])


def git_spec(url: str, rev: str | None = None) -> str:
    spec = url if url.startswith("git+") else f"git+{url}"
    return f"{spec}@{rev}" if rev else spec


def git_launcher(url: str, rev: str | None = None) -> Launcher:
    return Launcher("uvx", ("--from", git_spec(url, rev), "ng-migrator"), "git")


def pypi_launcher(version: str | None = None) -> Launcher:
    spec = f"ng-migrator=={version}" if version else "ng-migrator"
    return Launcher("uvx", ("--from", spec, "ng-migrator") if version else (spec,), "pypi")


def local_launcher() -> Launcher:
    exe = shutil.which("ng-migrator") or str(Path(sys.executable).with_name("ng-migrator"))
    return Launcher(exe, (), "local")


def from_direct_url(direct_url: dict | None, *, pin: bool = False) -> Launcher:
    """Pure decision function (unit-tested). `direct_url` is the parsed PEP 610 record or None."""
    if not direct_url:
        return pypi_launcher()
    vcs = direct_url.get("vcs_info")
    if vcs and vcs.get("vcs") == "git":
        rev = vcs.get("commit_id") if pin else vcs.get("requested_revision")
        return git_launcher(direct_url["url"], rev)
    return local_launcher()  # editable install or a local directory / archive


def detect(*, pin: bool = False) -> Launcher:
    try:
        raw = metadata.distribution(DIST_NAME).read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return local_launcher()
    return from_direct_url(json.loads(raw) if raw else None, pin=pin)
