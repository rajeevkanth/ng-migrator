"""Stage 4: build runner, compiler-error parser, circuit-breaker stubs and MANUAL_REVIEW.md.

The engine (worker.Orchestrator) owns the loop itself; this module provides the pieces:

* run_build()          - `npx ng build` or `npx tsc --noEmit` in the target workspace
* parse_diagnostics()  - TSxxxx / NGxxxx errors from esbuild, webpack-style and tsc output
* assign_to_units()    - map diagnostics back to the unit that owns each generated file
* render_stub()        - a compiling TODO replacement for a unit that exhausted its retries
* append_manual_review - full diagnostics for humans
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections import defaultdict
from pathlib import Path

from .models import BuildDiagnostic, BuildResult, MigrationUnit, UnitKind
from .toolchain import node_env

BUILD_TIMEOUT_S = 1800

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# esbuild application builder:
#   ✘ [ERROR] TS2339: Property 'x' does not exist on type 'Y'. [plugin angular-compiler]
#
#       src/app/users/user.service.ts:12:10:
ESBUILD_HEAD_RE = re.compile(r"\[ERROR\]\s+(?P<code>(?:TS|NG)-?\d+):\s*(?P<msg>.*?)(?:\s+\[plugin [^\]]+\])?\s*$")
ESBUILD_LOC_RE = re.compile(r"^\s+(?P<file>[^\s:]+\.(?:ts|html|scss|css)):(?P<line>\d+):(?P<col>\d+):\s*$")
# webpack / older CLI:  Error: src/app/x.ts:3:10 - error TS2304: Cannot find name 'y'.
WEBPACK_RE = re.compile(
    r"(?P<file>[^\s:()]+\.(?:ts|html|scss|css)):(?P<line>\d+):(?P<col>\d+)\s+-\s+error\s+(?P<code>(?:TS|NG)-?\d+):\s*(?P<msg>.*)$"
)
# tsc --pretty false:  src/app/x.ts(3,10): error TS2304: Cannot find name 'y'.
TSC_RE = re.compile(
    r"^(?P<file>[^\s()]+\.(?:ts|tsx))\((?P<line>\d+),(?P<col>\d+)\):\s+error\s+(?P<code>TS\d+):\s*(?P<msg>.*)$"
)
# Location-less errors (e.g. "error TS5023: Unknown compiler option" or "[ERROR] Could not resolve ...")
BARE_ERROR_RE = re.compile(r"(?:^|\s)error\s+(?P<code>(?:TS|NG)-?\d+):\s*(?P<msg>.*)$")
RESOLVE_ERROR_RE = re.compile(r"\[ERROR\]\s+(?P<msg>Could not resolve .*)$")


def build_command(mode: str) -> list[str]:
    if mode == "tsc":
        return ["npx", "--no-install", "tsc", "--noEmit", "--pretty", "false", "-p", "tsconfig.app.json"]
    return ["npx", "--no-install", "ng", "build", "--configuration", "development"]


async def run_build(workspace: Path, mode: str = "ng") -> BuildResult:
    cmd = build_command(mode)
    env = {**node_env(), "NO_COLOR": "1", "FORCE_COLOR": "0", "CI": "1", "NG_CLI_ANALYTICS": "false"}
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(workspace), env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except FileNotFoundError:
        return BuildResult(
            ok=False, exit_code=-1, command=" ".join(cmd),
            output=f"{cmd[0]} was not found. The MCP server's PATH is {env.get('PATH', '')!r}. Install Node.js "
            "18.19+ or set NG_MIGRATOR_NODE_BIN to the folder that contains npx in the server's env "
            "(mcp.json), then restart the ng-migrator server.",
        )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=BUILD_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return BuildResult(ok=False, exit_code=-1, command=" ".join(cmd), output=f"build timed out after {BUILD_TIMEOUT_S}s")
    text = ANSI_RE.sub("", out.decode("utf-8", errors="replace"))
    code = proc.returncode if proc.returncode is not None else -1
    diags = parse_diagnostics(text, workspace)
    return BuildResult(ok=code == 0, exit_code=code, command=" ".join(cmd), output=text, diagnostics=diags)


def _rel(path: str, workspace: Path | None) -> str:
    p = path.replace("\\", "/")
    if workspace is not None:
        ws = workspace.resolve().as_posix().rstrip("/") + "/"
        if p.startswith(ws):
            p = p[len(ws) :]
    while p.startswith("./"):
        p = p[2:]
    return p


def parse_diagnostics(output: str, workspace: Path | None = None) -> list[BuildDiagnostic]:
    lines = ANSI_RE.sub("", output).splitlines()
    diags: list[BuildDiagnostic] = []
    seen: set[tuple] = set()

    def add(d: BuildDiagnostic) -> None:
        key = (d.code, d.file, d.line, d.column, d.message)
        if key not in seen:
            seen.add(key)
            diags.append(d)

    i = 0
    while i < len(lines):
        line = lines[i]
        m = ESBUILD_HEAD_RE.search(line)
        if m:
            msg = [m.group("msg").strip()]
            loc = None
            j = i + 1
            while j < len(lines) and j <= i + 12:
                nxt = lines[j]
                if ESBUILD_HEAD_RE.search(nxt):
                    break
                lm = ESBUILD_LOC_RE.match(nxt)
                if lm:
                    loc = lm
                    break
                if nxt.strip() and not loc and j == i + 1 and not nxt.startswith("    "):
                    msg.append(nxt.strip())  # wrapped message continuation
                j += 1
            add(
                BuildDiagnostic(
                    code=m.group("code"),
                    message=" ".join(msg),
                    file=_rel(loc.group("file"), workspace) if loc else None,
                    line=int(loc.group("line")) if loc else None,
                    column=int(loc.group("col")) if loc else None,
                )
            )
            i = j if loc else i + 1
            continue
        for rx in (WEBPACK_RE, TSC_RE):
            m = rx.search(line)
            if m:
                add(
                    BuildDiagnostic(
                        code=m.group("code"),
                        message=m.group("msg").strip(),
                        file=_rel(m.group("file"), workspace),
                        line=int(m.group("line")),
                        column=int(m.group("col")),
                    )
                )
                break
        else:
            m = BARE_ERROR_RE.search(line)
            if m:
                add(BuildDiagnostic(code=m.group("code"), message=m.group("msg").strip()))
            else:
                m = RESOLVE_ERROR_RE.search(line)
                if m:
                    msg = m.group("msg").strip()
                    loc = None
                    for nxt in lines[i + 1 : i + 6]:
                        lm = ESBUILD_LOC_RE.match(nxt)
                        if lm:
                            loc = lm
                            break
                    add(
                        BuildDiagnostic(
                            code="RESOLVE",
                            message=msg,
                            file=_rel(loc.group("file"), workspace) if loc else None,
                            line=int(loc.group("line")) if loc else None,
                            column=int(loc.group("col")) if loc else None,
                        )
                    )
        i += 1
    return diags


def assign_to_units(
    diags: list[BuildDiagnostic], owners: dict[str, str]
) -> tuple[dict[str, list[BuildDiagnostic]], list[BuildDiagnostic]]:
    """owners: workspace-relative file path -> unit id. Returns (per-unit errors, unowned errors)."""
    by_unit: dict[str, list[BuildDiagnostic]] = defaultdict(list)
    unowned: list[BuildDiagnostic] = []
    for d in diags:
        owner = owners.get(d.file or "")
        if owner:
            by_unit[owner].append(d)
        else:
            unowned.append(d)
    return dict(by_unit), unowned


# --------------------------------------------------------------------------- #
# Circuit breaker
# --------------------------------------------------------------------------- #


def _existing_selector(ts_code: str) -> str | None:
    m = re.search(r"selector\s*:\s*['\"]([^'\"]+)['\"]", ts_code)
    return m.group(1) if m else None


def _existing_pipe_name(ts_code: str) -> str | None:
    m = re.search(r"@Pipe\(\s*\{[^}]*name\s*:\s*['\"]([^'\"]+)['\"]", ts_code, re.S)
    return m.group(1) if m else None


def _todo_header(unit: MigrationUnit) -> str:
    return (
        f"// TODO(ng-migrator): {unit.id} failed to compile after the maximum number of repair attempts.\n"
        f"// The last generated version is preserved under .ng-migrator/broken/ and the diagnostics are in\n"
        f"// MANUAL_REVIEW.md. This stub keeps the public symbol so dependents still compile.\n"
    )


def render_stub(unit: MigrationUnit, broken_ts: str = "") -> str:
    """A compiling placeholder that keeps the unit's exported symbol (and selector / pipe name)."""
    cls = unit.class_name
    head = _todo_header(unit)
    k = unit.kind
    if k in (UnitKind.SERVICE, UnitKind.FACTORY, UnitKind.PROVIDER, UnitKind.EVENT_BUS):
        return (
            f"{head}import {{ Injectable }} from '@angular/core';\n\n"
            f"@Injectable({{ providedIn: 'root' }})\n"
            f"export class {cls} {{\n"
            f"  // Index signature keeps call sites in dependent units type-checking until this is migrated.\n"
            f"  [member: string]: any;\n"
            f"}}\n"
        )
    if k in (UnitKind.CONSTANT, UnitKind.VALUE):
        return f"{head}// eslint-disable-next-line @typescript-eslint/no-explicit-any\nexport const {cls}: any = {{}};\n"
    if k == UnitKind.FILTER:
        name = _existing_pipe_name(broken_ts) or unit.selector or "todo"
        return (
            f"{head}import {{ Pipe, PipeTransform }} from '@angular/core';\n\n"
            f"@Pipe({{ name: '{name}', standalone: true, pure: true }})\n"
            f"export class {cls} implements PipeTransform {{\n"
            f"  transform(value: unknown, ..._args: unknown[]): unknown {{\n"
            f"    return value;\n"
            f"  }}\n"
            f"}}\n"
        )
    if k == UnitKind.DIRECTIVE and cls.endswith("Directive"):
        sel = _existing_selector(broken_ts) or unit.selector or "[appTodo]"
        return (
            f"{head}import {{ Directive }} from '@angular/core';\n\n"
            f"@Directive({{ selector: '{sel}', standalone: true }})\n"
            f"export class {cls} {{}}\n"
        )
    if k == UnitKind.ROUTING:
        return f"{head}import {{ Routes }} from '@angular/router';\n\nexport const routes: Routes = [];\n"
    if k == UnitKind.UTILITY:
        return f"{head}export {{}};\n"
    # Components: controller, component, directive with a template, app root.
    sel = _existing_selector(broken_ts) or unit.selector or "app-todo"
    imports = "import { RouterOutlet } from '@angular/router';\n" if k == UnitKind.APP_ROOT else ""
    comp_imports = "[RouterOutlet]" if k == UnitKind.APP_ROOT else "[]"
    outlet = "<router-outlet />" if k == UnitKind.APP_ROOT else ""
    return (
        f"{head}import {{ ChangeDetectionStrategy, Component }} from '@angular/core';\n{imports}\n"
        f"@Component({{\n"
        f"  selector: '{sel}',\n"
        f"  standalone: true,\n"
        f"  imports: {comp_imports},\n"
        f"  changeDetection: ChangeDetectionStrategy.OnPush,\n"
        f"  template: `<p class=\"ng-migrator-todo\">TODO: {unit.name} needs manual migration.</p>{outlet}`,\n"
        f"}})\n"
        f"export class {cls} {{}}\n"
    )


def render_stub_spec(unit: MigrationUnit) -> str:
    return f"describe('{unit.class_name or unit.name}', () => {{\n  it.todo('migrate {unit.id} manually');\n}});\n"


def append_manual_review(
    workspace: Path,
    unit: MigrationUnit,
    errors: list[str],
    preserved: list[str],
    legacy_files: list[str],
    note: str = "",
) -> None:
    path = workspace / "MANUAL_REVIEW.md"
    if not path.exists():
        path.write_text(
            "# Manual review required\n\n"
            "Units below exhausted their automated repair attempts and were replaced with compiling\n"
            "`TODO(ng-migrator)` stubs. The last generated code is preserved under `.ng-migrator/broken/`.\n\n",
            encoding="utf-8",
        )
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    body = [
        f"## {unit.id} (tier {unit.tier})",
        "",
        f"- Recorded: {stamp}",
        f"- Target: `{unit.target_ts_path}` (`{unit.class_name}`)",
        f"- Legacy sources: {', '.join(f'`{f}`' for f in legacy_files) or 'n/a'}",
        f"- Preserved attempt: {', '.join(f'`{p}`' for p in preserved) or 'n/a'}",
    ]
    if note:
        body.append(f"- Note: {note}")
    body += ["", "```text", *errors, "```", "", ""]
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(body))


def append_unowned_errors(workspace: Path, tier: int, errors: list[str]) -> None:
    path = workspace / "MANUAL_REVIEW.md"
    if not path.exists():
        path.write_text("# Manual review required\n\n", encoding="utf-8")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(
            f"## Build errors outside generated units (after tier {tier})\n\n"
            "These errors are in files no migration unit owns (scaffold files, configuration) or in units\n"
            "that are already stubbed, so the engine could not dispatch a repair.\n\n"
            "```text\n" + "\n".join(errors) + "\n```\n\n"
        )


ROUTE_TARGET_KEYS = {"component", "loadComponent", "redirectTo", "children", "loadChildren"}


def incomplete_routes(ts: str) -> list[str]:
    """Paths of route objects that have `path` but nothing to render or redirect to.

    Angular rejects the whole route table at startup when one exists (NG04014, a blank page), but the
    TypeScript compiler accepts it. This is a small scanner, not a parser: it skips strings, template
    literals and comments, and records the top-level keys of every object literal.
    """
    frames: list[dict] = []  # object literal frames: keys, path, expect_key
    nest: list[str] = []  # open brackets, to know whether a key belongs to the innermost object
    bad: list[str] = []
    i, n = 0, len(ts)
    ident = re.compile(r"""([A-Za-z_$][\w$]*|'[^']*'|"[^"]*")\s*:""")
    string = re.compile(r"""\s*(['"`])((?:\\.|(?!\1).)*)\1""")
    while i < n:
        c = ts[i]
        if ts.startswith("//", i):
            j = ts.find("\n", i)
            i = n if j < 0 else j
            continue
        if ts.startswith("/*", i):
            j = ts.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in "'\"`":
            j = i + 1
            while j < n and ts[j] != c:
                j += 2 if ts[j] == "\\" else 1
            i = j + 1
            continue
        in_obj = bool(nest) and nest[-1] == "{" and bool(frames)
        if in_obj and frames[-1]["expect_key"] and not c.isspace():
            frames[-1]["expect_key"] = False
            m = ident.match(ts, i)
            if m:
                key = m.group(1).strip("'\"")
                frames[-1]["keys"].add(key)
                i = m.end()
                if key == "path":
                    sm = string.match(ts, i)
                    if sm:
                        frames[-1]["path"] = sm.group(2)
                continue
        if c == "{":
            in_array = bool(nest) and nest[-1] == "["  # route objects are array elements
            nest.append("{")
            frames.append({"keys": set(), "path": None, "expect_key": True, "route": in_array})
        elif c in "([":
            nest.append(c)
        elif c in ")]":
            if nest:
                nest.pop()
        elif c == "}":
            if nest:
                nest.pop()
            if frames:
                f = frames.pop()
                if f["route"] and "path" in f["keys"] and not (f["keys"] & ROUTE_TARGET_KEYS):
                    bad.append(f["path"] if f["path"] is not None else "?")
        elif c == "," and in_obj:
            frames[-1]["expect_key"] = True
        i += 1
    return bad


_TAG_NAME = re.compile(r"<([a-zA-Z][\w:.-]*)")
_ATTR_NAME = re.compile(r"""[^\s=>/"']+""")


def duplicate_attributes(html: str) -> list[str]:
    """Start tags that repeat an attribute (`class="a" ... class="b"`). Browsers and Angular keep only one,
    silently dropping the other's classes or value. Returns '<tag> name' entries."""
    out: list[str] = []
    i, n = 0, len(html)
    while True:
        j = html.find("<", i)
        if j < 0:
            return out
        if html.startswith("<!--", j):
            k = html.find("-->", j)
            i = n if k < 0 else k + 3
            continue
        m = _TAG_NAME.match(html, j)
        if not m:
            i = j + 1
            continue
        k, seen = m.end(), []
        while k < n:
            while k < n and html[k].isspace():
                k += 1
            if k >= n or html[k] == ">" or html.startswith("/>", k):
                break
            a = _ATTR_NAME.match(html, k)
            if not a:
                k += 1
                continue
            name = a.group(0)
            k = a.end()
            while k < n and html[k].isspace():
                k += 1
            if k < n and html[k] == "=":
                k += 1
                while k < n and html[k].isspace():
                    k += 1
                if k < n and html[k] in "\"'":
                    end = html.find(html[k], k + 1)
                    k = n if end < 0 else end + 1
                else:
                    v = re.compile(r"[^\s>]+").match(html, k)
                    k = v.end() if v else k
            key = name if name[:1] in "[(*#@" else name.lower()
            if key in seen:
                entry = f"<{m.group(1)}> {name}"
                if entry not in out:
                    out.append(entry)
            seen.append(key)
        i = k + 1
