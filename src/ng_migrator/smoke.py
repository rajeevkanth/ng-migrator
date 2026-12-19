"""Runtime check: load every legacy route in the built app with headless Chrome.

`ng build` passing does not mean the app runs: an invalid route table (NG04014), a missing provider
(NG0201) or a page that renders nothing all compile. After the final build this module serves the
build output, opens each route the legacy app had and reports:

* console errors (Angular's ErrorHandler output, uncaught exceptions), and
* routes whose expected component is missing from the page or renders empty.

Chrome is driven over the DevTools protocol on --remote-debugging-pipe (stdlib only), so nothing beyond
a Chrome/Chromium/Edge install is needed. No LLM is involved.
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .models import MigrationManifest, MigrationUnit, UnitKind

SETTLE_TIMEOUT_S = 20  # longest wait for a route's component to appear
MIN_WAIT_S = 2.0  # always wait this long, so errors from bootstrap and first render are seen
PARALLEL = 4
CDP_TIMEOUT_S = 60  # longest wait for one DevTools command: a page that stops answering must not hang the check


def find_chrome() -> str | None:
    env = os.environ.get("NG_MIGRATOR_CHROME")
    if env and Path(env).exists():
        return env
    if sys.platform == "darwin":
        for app in ("Google Chrome", "Chromium", "Microsoft Edge", "Brave Browser"):
            p = Path(f"/Applications/{app}.app/Contents/MacOS/{app}")
            if p.exists():
                return str(p)
    if sys.platform == "win32":
        for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", ""), os.environ.get("LOCALAPPDATA", "")):
            for rel in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe"):
                p = Path(base) / rel
                if base and p.exists():
                    return str(p)
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def dist_dir(workspace: Path) -> Path | None:
    """The browser build output from angular.json (application builder: <outputPath>/browser)."""
    try:
        cfg = json.loads((workspace / "angular.json").read_text(encoding="utf-8"))
        project = next(iter(cfg["projects"].values()))
        out = project["architect"]["build"]["options"]["outputPath"]
    except (OSError, ValueError, KeyError, StopIteration):
        return None
    base = workspace / (out["base"] if isinstance(out, dict) else out)
    for d in (base / "browser", base):
        if (d / "index.html").is_file():
            return d
    return None


@dataclass
class RouteCheck:
    path: str  # URL path in the new app, e.g. /charts/amCharts
    unit_id: str | None  # the unit expected to render it
    selector: str | None


@dataclass
class RouteResult:
    route: RouteCheck
    errors: list[str] = field(default_factory=list)
    missing_resources: list[str] = field(default_factory=list)
    rendered: bool = True
    empty: bool = False
    stub: bool = False
    note: str = ""
    dialogs: list[str] = field(default_factory=list)  # alert/confirm/prompt texts (accepted automatically)
    no_backend: list[str] = field(default_factory=list)  # API calls answered "no backend"

    @property
    def unverified(self) -> bool:
        """The page called an API the check could not serve and then failed: it can't be judged without a backend."""
        return bool(self.no_backend) and not self.ok

    @property
    def ok(self) -> bool:
        return not self.errors and self.rendered and not self.empty


def _full_paths(routing: MigrationUnit) -> dict[int, str]:
    """Absolute URL path of each route: ui-router child urls are joined onto their parent state's url."""
    by_state = {r.state_name: r for r in routing.routes if r.state_name}

    def full(r) -> str:
        url = (r.path or "").strip()
        if url.startswith("^"):
            return url[1:]
        if r.state_name and "." in r.state_name:
            parent = by_state.get(r.state_name.rsplit(".", 1)[0])
            if parent is not None:
                return full(parent).rstrip("/") + "/" + url.lstrip("/")
        return url

    return {id(r): "/" + full(r).strip("/") for r in routing.routes}


def route_checks(manifest: MigrationManifest) -> list[RouteCheck]:
    """Leaf routes of the legacy app without parameters, each with the unit expected to render it."""
    routing = manifest.units.get("routing:AppRoutes")
    if routing is None:
        return [RouteCheck("/", None, None)]
    names = {r.state_name for r in routing.routes if r.state_name}
    paths = _full_paths(routing)
    by_name = {}
    for u in manifest.units.values():
        if u.kind in (UnitKind.CONTROLLER, UnitKind.COMPONENT):
            by_name.setdefault(u.name, u)
    checks: dict[str, RouteCheck] = {}
    for r in routing.routes:
        if r.redirect_to or r.path in ("**", "*", ""):
            continue
        if r.state_name and any(n.startswith(r.state_name + ".") for n in names):
            continue  # a parent state; its children are checked
        path = paths[id(r)]
        if ":" in path or "*" in path:
            continue
        unit = manifest.units.get(r.page_unit) if r.page_unit else None
        for name in (r.component, r.controller):
            if unit is None and name and name in by_name:
                unit = by_name[name]
        checks.setdefault(path, RouteCheck(path, unit.id if unit else None, unit.selector if unit else None))
    return [checks[p] for p in sorted(checks)] or [RouteCheck("/", None, None)]


NO_BACKEND = "no-backend"  # X-Ng-Migrator header on API answers when no backend is configured
BACKEND_ENV = "NG_MIGRATOR_API_BACKEND"  # e.g. https://localhost:44300/cbis (API calls are forwarded there)
BACKEND_HEADERS_ENV = "NG_MIGRATOR_API_HEADERS"  # JSON object of extra headers for the backend (Cookie, Authorization)
_HOP_HEADERS = {"host", "connection", "keep-alive", "transfer-encoding", "accept-encoding", "content-length",
                "proxy-connection", "upgrade", "te", "trailer"}


def resolve_backend(configured: str | None = None) -> str | None:
    return (configured or os.environ.get(BACKEND_ENV) or "").strip().rstrip("/") or None


class _SpaHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:  # quiet
        pass

    roots: list[str] = []
    backend: str | None = None

    def _is_api(self) -> bool:
        """A data request, not a page or an asset: an /api/ path, or a file-less path fetched by script."""
        path = self.path.split("?")[0]
        if "/api/" in path.lower() + "/" or self.command not in ("GET", "HEAD"):
            return True
        if "." in Path(path).name:
            return False
        accept = self.headers.get("Accept", "")
        return bool(accept) and "text/html" not in accept and not Path(self.translate_path(self.path)).exists()

    def _api(self) -> None:
        if not self.backend:
            body = json.dumps({"ngMigrator": NO_BACKEND, "message": "the ng-migrator check server has no backend; "
                               f"set {BACKEND_ENV} to forward API calls"}).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Ng-Migrator", NO_BACKEND)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        import ssl
        import urllib.error
        import urllib.request
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in _HOP_HEADERS}
        try:
            headers.update(json.loads(os.environ.get(BACKEND_HEADERS_ENV) or "{}"))
        except ValueError:
            pass
        req = urllib.request.Request(self.backend + self.path, data=data, headers=headers, method=self.command)
        ctx = ssl._create_unverified_context()  # local dev backends use self-signed certificates
        try:
            resp = urllib.request.urlopen(req, timeout=30, context=ctx)
        except urllib.error.HTTPError as err:
            resp = err
        except Exception as exc:
            self.send_error(502, f"backend unreachable: {exc}")
            return
        body = resp.read()
        self.send_response(resp.status if hasattr(resp, "status") else resp.code)
        for k, v in resp.headers.items():
            if k.lower() not in _HOP_HEADERS:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        if self._is_api():
            return self._api()
        return super().do_GET()

    def do_HEAD(self):
        if self._is_api():
            return self._api()
        return super().do_HEAD()

    def do_POST(self):
        return self._api()

    do_PUT = do_DELETE = do_PATCH = do_POST

    def translate_path(self, path: str) -> str:
        """The first root that has the file wins (the legacy app is served from several folders)."""
        first = None
        for root in self.roots or [self.directory]:
            self.directory = root
            local = super().translate_path(path)
            first = first or local
            if Path(local).exists():
                return local
        return first

    def send_head(self):
        local = Path(self.translate_path(self.path))
        if not local.exists() and "." not in Path(self.path.split("?")[0]).name:
            self.path = "/index.html"  # client-side route: serve the app shell
        return super().send_head()


class _Server(ThreadingHTTPServer):
    request_queue_size = 256  # a legacy page requests 100+ scripts at once; the default backlog (5) drops some
    daemon_threads = True


class StaticServer:
    """Serves the build output on 127.0.0.1 with an index.html fallback, in a background thread."""

    def __init__(self, root: Path | list[Path], backend: str | None = None):
        roots = [str(r) for r in (root if isinstance(root, list) else [root])]
        handler = type("_Handler", (_SpaHandler,), {"roots": roots, "backend": resolve_backend(backend)})
        handler = functools.partial(handler, directory=roots[0])
        self.httpd = _Server(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self) -> "StaticServer":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class Chrome:
    """Headless Chrome driven over --remote-debugging-pipe (fd 3 in, fd 4 out, NUL-separated JSON)."""

    def __init__(self, exe: str):
        self.exe = exe
        self.profile = tempfile.TemporaryDirectory(prefix="ng-migrator-chrome-")
        self.proc: subprocess.Popen | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.next_id = 0
        self.pending: dict[int, asyncio.Future] = {}
        self.listeners: dict[str, list] = {}  # sessionId -> callbacks
        self.dialogs: dict[str, list[str]] = {}  # sessionId -> dialog texts seen (alert, confirm, beforeunload)

    async def __aenter__(self) -> "Chrome":
        self.loop = asyncio.get_running_loop()
        cmd_r, cmd_w = os.pipe()
        out_r, out_w = os.pipe()

        def child() -> None:  # runs in the child: put the pipes on fds 3 and 4
            os.dup2(cmd_r, 3)
            os.dup2(out_w, 4)

        self.proc = subprocess.Popen(
            [self.exe, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
             "--disable-extensions", "--remote-debugging-pipe", f"--user-data-dir={self.profile.name}", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            preexec_fn=child, close_fds=False,
        )
        os.close(cmd_r)
        os.close(out_w)
        self.writer = os.fdopen(cmd_w, "wb", buffering=0)
        self.reader = os.fdopen(out_r, "rb", buffering=0)
        threading.Thread(target=self._read, daemon=True).start()
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            await asyncio.wait_for(self.send("Browser.close"), 5)
        except Exception:
            pass
        if self.proc:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        for f in (self.writer, self.reader):
            try:
                f.close()
            except OSError:
                pass
        self.profile.cleanup()

    def _read(self) -> None:
        buf = b""
        while True:
            chunk = self.reader.read(65536)
            if not chunk:
                break
            buf += chunk
            while b"\0" in buf:
                raw, buf = buf.split(b"\0", 1)
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                self.loop.call_soon_threadsafe(self._dispatch, msg)
        self.loop.call_soon_threadsafe(self._closed)

    def _closed(self) -> None:
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("Chrome exited"))

    def _dispatch(self, msg: dict) -> None:
        if "id" in msg:
            fut = self.pending.pop(msg["id"], None)
            if fut and not fut.done():
                if "error" in msg:
                    fut.set_exception(RuntimeError(msg["error"].get("message", "CDP error")))
                else:
                    fut.set_result(msg.get("result", {}))
        else:
            session = msg.get("sessionId", "")
            if msg.get("method") == "Page.javascriptDialogOpening" and session:
                # An open alert/confirm blocks the page's script, so every later command on it would wait
                # forever: accept it (as a user clicking OK would) and remember what it said.
                params = msg.get("params", {})
                self.dialogs.setdefault(session, []).append(f"{params.get('type', 'dialog')}: {params.get('message', '')}")
                self.loop.create_task(self._accept_dialog(session))
            for cb in self.listeners.get(session, []):
                cb(msg.get("method", ""), msg.get("params", {}))

    async def _accept_dialog(self, session: str) -> None:
        try:
            await self.send("Page.handleJavaScriptDialog", {"accept": True}, session=session, timeout=10)
        except Exception:
            pass

    async def send(self, method: str, params: dict | None = None, session: str | None = None,
                   timeout: float = CDP_TIMEOUT_S) -> dict:
        self.next_id += 1
        msg_id = self.next_id
        msg = {"id": msg_id, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        fut = self.loop.create_future()
        self.pending[msg_id] = fut
        self.writer.write(json.dumps(msg).encode() + b"\0")
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self.pending.pop(msg_id, None)
            raise TimeoutError(f"{method} got no answer in {timeout:.0f} s: the page stopped responding "
                               "(an endless loop, or a dialog that could not be closed)") from None


def _remote_text(obj: dict) -> str:
    return str(obj.get("value", obj.get("description", obj.get("unserializableValue", ""))))


async def _check(chrome: Chrome, base_url: str, route: RouteCheck, sem: asyncio.Semaphore) -> RouteResult:
    async with sem:
        result = RouteResult(route)
        target = (await chrome.send("Target.createTarget", {"url": "about:blank"}))["targetId"]
        session = (await chrome.send("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]

        def on_event(method: str, params: dict) -> None:
            if method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "assert"):
                text = " ".join(_remote_text(a) for a in params.get("args", []))
                if text and text not in result.errors:
                    result.errors.append(text)
            elif method == "Runtime.exceptionThrown":
                d = params.get("exceptionDetails", {})
                text = _remote_text(d.get("exception", {})) or d.get("text", "uncaught exception")
                if text not in result.errors:
                    result.errors.append(text)
            elif method == "Network.responseReceived":
                resp = params.get("response", {})
                headers = {k.lower(): v for k, v in (resp.get("headers") or {}).items()}
                if headers.get("x-ng-migrator") == NO_BACKEND:
                    result.no_backend.append(resp.get("url", ""))
                elif resp.get("status") == 404:
                    result.missing_resources.append(resp.get("url", ""))

        chrome.listeners[session] = [on_event]
        try:
            for domain in ("Runtime.enable", "Network.enable", "Page.enable"):
                await chrome.send(domain, session=session)
            await chrome.send("Page.navigate", {"url": base_url + route.path}, session=session)
            sel = json.dumps(route.selector) if route.selector else "null"
            probe = (
                f"(() => {{ const s = {sel}; if (!s) return document.readyState === 'complete' ? 'none' : 'loading';"
                " const el = document.querySelector(s); if (!el) return 'missing';"
                " if (el.textContent.includes('TODO') && el.querySelector('.ng-migrator-todo')) return 'stub';"
                " return el.children.length || el.textContent.trim() ? 'rendered' : 'empty'; })()"
            )
            state, waited = "missing", 0.0
            while waited < SETTLE_TIMEOUT_S:
                await asyncio.sleep(0.5)
                waited += 0.5
                r = await chrome.send("Runtime.evaluate", {"expression": probe, "returnByValue": True}, session=session)
                state = r.get("result", {}).get("value", "missing")
                if state in ("rendered", "stub", "none") and waited >= MIN_WAIT_S:
                    break
            await asyncio.sleep(0.5)  # let errors thrown during the first render arrive
            result.rendered = state not in ("missing", "loading")
            result.empty = state == "empty"
            result.stub = state == "stub"
        except Exception as exc:  # Chrome crashed, the protocol failed or the page hung
            result.errors.append(f"runtime check failed: {exc}")
        finally:
            chrome.listeners.pop(session, None)
            result.dialogs = chrome.dialogs.pop(session, [])
            try:
                await chrome.send("Target.closeTarget", {"targetId": target}, timeout=10)
            except Exception:
                pass
        return result


async def run_smoke(workspace: Path, manifest: MigrationManifest,
                    backend: str | None = None) -> tuple[list[RouteResult] | None, str]:
    """Check every route. Returns (results, note); results is None when the check could not run."""
    if sys.platform == "win32":
        return None, "runtime check skipped: not supported on Windows yet (needs --remote-debugging-pipe fds)"
    chrome = find_chrome()
    if chrome is None:
        return None, "runtime check skipped: no Chrome, Chromium or Edge found (set NG_MIGRATOR_CHROME)"
    root = dist_dir(workspace)
    if root is None:
        return None, "runtime check skipped: no build output with index.html (check outputPath in angular.json)"
    checks = route_checks(manifest)
    sem = asyncio.Semaphore(PARALLEL)
    with StaticServer(root, backend) as server:
        async with Chrome(chrome) as browser:
            results = await asyncio.gather(*(_check(browser, server.base_url, c, sem) for c in checks))
    note = f"runtime check: {sum(r.ok for r in results)}/{len(results)} route(s) clean"
    unverified = [r.route.path for r in results if r.unverified]
    if unverified:
        note += (f"; {len(unverified)} route(s) NOT VERIFIED, they need the backend API (no backend configured: "
                 f"set {BACKEND_ENV}, or run_build's api_backend): {', '.join(unverified[:8])}"
                 f"{' ...' if len(unverified) > 8 else ''}")
    dialogs = sorted({f"{r.route.path}: {d}" for r in results for d in r.dialogs})
    if dialogs:
        note += f"; dialogs accepted automatically: {'; '.join(dialogs[:5])}{' ...' if len(dialogs) > 5 else ''}"
    return list(results), note


# --------------------------------------------------------------------------- #
# Source maps: stack frames in the dev build -> workspace source files
# --------------------------------------------------------------------------- #

_B64 = {c: i for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}
FRAME_RE = re.compile(r"(?:https?://[^/\s]+)?/([\w./-]+\.m?js):(\d+):(\d+)")


def _vlq(segment: str) -> list[int]:
    out, value, shift = [], 0, 0
    for ch in segment:
        digit = _B64[ch]
        value += (digit & 31) << shift
        if digit & 32:
            shift += 5
        else:
            out.append(-(value >> 1) if value & 1 else value >> 1)
            value = shift = 0
    return out


class SourceMaps:
    """Lazily decoded `<bundle>.js.map` files from the build output."""

    def __init__(self, root: Path):
        self.root = root
        self.cache: dict[str, tuple[list[str], list[list[tuple[int, int, int]]]] | None] = {}

    def _load(self, bundle: str):
        if bundle not in self.cache:
            path = self.root / (bundle + ".map")
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.cache[bundle] = None
                return None
            lines: list[list[tuple[int, int, int]]] = []
            src = line = 0
            for row in data.get("mappings", "").split(";"):
                col, segs = 0, []
                for seg in filter(None, row.split(",")):
                    v = _vlq(seg)
                    col += v[0]
                    if len(v) >= 4:
                        src += v[1]
                        line += v[2]
                        segs.append((col, src, line))
                        # v[3] (source column) is not needed
                lines.append(segs)
            self.cache[bundle] = (data.get("sources", []), lines)
        return self.cache[bundle]

    def lookup(self, bundle: str, line: int, column: int) -> tuple[str, int] | None:
        """(source path, 1-based line) for a 1-based line / 1-based column in a bundle."""
        m = self._load(bundle)
        if not m or line < 1 or line > len(m[1]):
            return None
        sources, lines = m
        best = None
        for col, src, sline in lines[line - 1]:
            if col <= column - 1:
                best = (src, sline)
            else:
                break
        if best is None or best[0] >= len(sources):
            return None
        path = sources[best[0]].replace("webpack:///", "").lstrip("./")
        return path, best[1] + 1

    def frames(self, text: str) -> list[tuple[str, int]]:
        """Source locations of the stack frames in an error message, innermost first."""
        out = []
        for bundle, line, col in FRAME_RE.findall(text):
            hit = self.lookup(bundle, int(line), int(col))
            if hit and hit not in out:
                out.append(hit)
        return out
