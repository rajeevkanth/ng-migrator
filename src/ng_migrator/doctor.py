"""Environment preflight: Node/npm versions and package-registry reachability.

Corporate networks often block the public registries (registry.npmjs.org,
files.pythonhosted.org) and expect an internal mirror instead. These checks
turn a confusing mid-scaffold `npm install` failure into an early, explicit
message that says which registry is blocked and how to point at a mirror.
"""

from __future__ import annotations

import os
import re
import shutil
import ssl
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .toolchain import node_env

MIN_NODE = (18, 19, 0)
NPM_DEFAULT = "https://registry.npmjs.org/"
PYPI_DEFAULT = "https://pypi.org/simple/"
# The public PyPI index page is served from pypi.org, but package files come from
# this host, which is the one corporate filters usually block.
PYPI_FILES_HOST = "https://files.pythonhosted.org/"

NPM_HINT = (
    "Point npm at your organization's npm mirror:\n"
    "  npm config set registry https://<your-mirror>/npm/"
)
PYPI_HINT = (
    "Point uv at your organization's PyPI mirror in ~/.config/uv/uv.toml:\n"
    "  [[index]]\n"
    '  url = "https://<your-mirror>/pypi/simple/"\n'
    "  default = true"
)


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    hint: str = ""
    required: bool = True


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def parse_version(text: str) -> tuple[int, int, int] | None:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def _cmd_output(cmd: list[str]) -> str | None:
    env = node_env()
    exe = shutil.which(cmd[0], path=env.get("PATH", ""))
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, *cmd[1:]], text=True, capture_output=True, timeout=30, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _get(url: str, timeout: float, context: ssl.SSLContext) -> str:
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "ng-migrator-doctor"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            return f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}"


def probe(url: str, timeout: float = 10.0) -> tuple[bool, str]:
    """True if the host answers HTTP at all. 401/403/404 still mean the network path is open.

    Only reachability is tested; no response body is used. A certificate the
    system trusts but Python does not (TLS inspection on corporate networks) is
    reported as reachable, because npm and uv use the system trust store.
    """
    try:
        return True, _get(url, timeout, ssl.create_default_context())
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, ssl.SSLCertVerificationError):
            return False, f"unreachable ({exc.reason})"
    except OSError as exc:
        return False, f"unreachable ({exc})"
    insecure = ssl.create_default_context()
    insecure.check_hostname = False
    insecure.verify_mode = ssl.CERT_NONE
    try:
        return True, _get(url, timeout, insecure) + ", TLS-inspected"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"unreachable ({getattr(exc, 'reason', exc)})"


def npm_registry() -> str:
    return _cmd_output(["npm", "config", "get", "registry"]) or NPM_DEFAULT


def _uv_config_paths() -> list[Path]:
    paths = []
    if os.environ.get("UV_CONFIG_FILE"):
        paths.append(Path(os.environ["UV_CONFIG_FILE"]))
    xdg = os.environ.get("XDG_CONFIG_HOME")
    paths.append((Path(xdg) if xdg else Path.home() / ".config") / "uv" / "uv.toml")
    return paths


def index_from_uv_toml(path: Path) -> str | None:
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    for entry in data.get("index", []) or []:
        if isinstance(entry, dict) and entry.get("default") and entry.get("url"):
            return str(entry["url"])
    for key in ("index-url",):
        if data.get(key):
            return str(data[key])
    pip = data.get("pip") or {}
    return str(pip["index-url"]) if pip.get("index-url") else None


def pypi_index() -> tuple[str, str]:
    """(index URL, where it was configured)."""
    for var in ("UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_INDEX_URL"):
        if os.environ.get(var):
            return os.environ[var], var
    for path in _uv_config_paths():
        url = index_from_uv_toml(path)
        if url:
            return url, str(path)
    return PYPI_DEFAULT, "default"


def _strip_credentials(url: str) -> str:
    return re.sub(r"//[^/@]*@", "//***@", url)


# --------------------------------------------------------------------------- #
# checks
# --------------------------------------------------------------------------- #


def check_node() -> Check:
    out = _cmd_output(["node", "--version"])
    if out is None:
        return Check("Node.js", False, "not found", "Install Node.js 18.19 or later (https://nodejs.org).")
    ver = parse_version(out)
    if ver is None or ver < MIN_NODE:
        return Check("Node.js", False, f"{out} (needs >= 18.19.0)", "Upgrade Node.js to 18.19 or later.")
    return Check("Node.js", True, out)


def check_npm() -> Check:
    out = _cmd_output(["npm", "--version"])
    if out is None:
        return Check("npm", False, "not found", "npm ships with Node.js; reinstall Node.js.")
    return Check("npm", True, out)


def check_npm_registry() -> Check:
    reg = npm_registry()
    ok, detail = probe(reg)
    shown = _strip_credentials(reg)
    if ok:
        return Check("npm registry", True, f"{shown} ({detail})")
    hint = NPM_HINT if reg.rstrip("/") == NPM_DEFAULT.rstrip("/") else "Check the registry URL in your npm config."
    return Check("npm registry", False, f"{shown} {detail}", hint)


def check_pypi() -> Check:
    url, source = pypi_index()
    target = PYPI_FILES_HOST if url == PYPI_DEFAULT else url
    ok, detail = probe(target)
    shown = _strip_credentials(target)
    label = f"Python packages ({source.replace(str(Path.home()), '~')})"
    if ok:
        return Check(label, True, f"{shown} ({detail})", required=False)
    return Check(label, False, f"{shown} {detail}", PYPI_HINT, required=False)


def check_uvx() -> Check:
    path = shutil.which("uvx")
    if path:
        return Check("uvx", True, path, required=False)
    return Check(
        "uvx", False, "not found",
        "Install uv (https://docs.astral.sh/uv/): VS Code starts the MCP server with uvx.", required=False,
    )


def npm_checks() -> list[Check]:
    """What `run` needs before scaffolding: ng new and npm install."""
    return [check_node(), check_npm(), check_npm_registry()]


def all_checks() -> list[Check]:
    return [
        Check("Python", True, sys.version.split()[0], required=False),
        *npm_checks(),
        check_pypi(),
        check_uvx(),
    ]
