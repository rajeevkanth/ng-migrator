"""Typer CLI: `ng-migrator analyze | run | status | build | doctor | mcp | copilot-setup`."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import typer
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn
from rich.table import Table

from .analyzer import EVENT_BUS_ID
from .analyzer import analyze as run_analysis
from .analyzer import summarize, write_manifest
from .models import MigrationManifest, UnitStatus
from . import doctor as doc
from . import launcher as launch
from .rulebook import default_rules_path, load_rulebook
from .scaffolder import Scaffolder, strip_jsonc

app = typer.Typer(add_completion=False, help="Parallel AngularJS -> Angular 18 migration engine, driven by GitHub Copilot.")
console = Console()



# --------------------------------------------------------------------------- #
# analyze
# --------------------------------------------------------------------------- #


def _print_summary(m: MigrationManifest) -> None:
    kinds = summarize(m)
    table = Table(title=f"Migration tiers ({m.files_scanned} files scanned)")
    for col in ("Tier", "Label", "Units", "Waves", "Kinds", "Legacy files"):
        table.add_column(col)
    for t in m.tiers:
        files = {s.file for uid in t.unit_ids for s in m.units[uid].spans}
        files |= {f for uid in t.unit_ids for f in m.units[uid].template_files}
        table.add_row(
            str(t.index), t.label, str(len(t.unit_ids)), str(len(t.waves)),
            ", ".join(f"{k}={v}" for k, v in sorted(kinds.get(t.index, {}).items())) or "-", str(len(files)),
        )
    console.print(table)

    if m.third_party:
        deps = Table(title="Third-party dependencies")
        deps.add_column("Dependency")
        deps.add_column("Version")
        deps.add_column("Found in")
        for d in m.third_party:
            deps.add_row(d.name, d.version or "-", d.source)
        console.print(deps)
    if m.events:
        console.print(f"[bold]$rootScope event contracts[/]: {', '.join(sorted(m.events))}")
    if m.cycles_broken:
        console.print(f"[yellow]Circular dependencies broken:[/] {', '.join(' -> '.join(c) for c in m.cycles_broken)}")
    if m.unpaired_templates:
        console.print(f"[yellow]Templates not paired with any unit:[/] {', '.join(m.unpaired_templates[:20])}")
    for w in m.warnings[:20]:
        console.print(f"[dim]warning: {w}[/]")
    if len(m.warnings) > 20:
        console.print(f"[dim]... {len(m.warnings) - 20} more warnings in the manifest[/]")


@app.command()
def analyze(
    source_dir: Path = typer.Argument(..., exists=True, file_okay=False, help="AngularJS source root"),
    out: Path = typer.Option(Path("migration-manifest.json"), "--out", "-o", help="Manifest output path"),
) -> None:
    """Stage 1 only: parse the legacy app, build the dependency DAG and write the manifest."""
    m = run_analysis(source_dir)
    write_manifest(m, out)
    _print_summary(m)
    console.print(f"Manifest written to [bold]{out}[/]")


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #


@app.command()
def run(
    source_dir: Path = typer.Argument(..., exists=True, file_okay=False, help="AngularJS source root"),
    target: Path = typer.Option(Path("modern-angular-app"), "--target", "-t", help="Angular 18 workspace to create"),
    rules: Path | None = typer.Option(None, "--rules", "-r", exists=True, dir_okay=False, help="Rulebook .md (default: the bundled RoninForge rulebook)"),
    concurrency: int = typer.Option(5, "--concurrency", "-c", min=1, max=32, help="Max tasks leased at once (parallel Copilot subagents)"),
    check: str = typer.Option("ng", "--check", help="Intermediate tier check: 'ng' (ng build) or 'tsc' (faster; final tier always uses ng build)"),
    max_repairs: int = typer.Option(3, "--max-repairs", min=0, help="Repair attempts per unit before it is stubbed"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Analyze and plan only: no workspace, no npm"),
    dump_prompts: Path | None = typer.Option(None, "--dump-prompts", help="With --dry-run: write every unit's prompt here"),
    skip_install: bool = typer.Option(False, "--skip-install", help="Skip npm installs (ng new --skip-install, no package-map install)"),
    skip_vitest: bool = typer.Option(False, "--skip-vitest", help="Do not add @analogjs/vitest-angular"),
    reset: bool = typer.Option(False, "--reset", help="Discard previous run state in the target"),
    skip_checks: bool = typer.Option(False, "--skip-checks", help="Skip the Node/npm-registry preflight before scaffolding"),
    no_runtime_check: bool = typer.Option(False, "--no-runtime-check", help="Do not load every route in headless Chrome after the final build"),
    no_parity: bool = typer.Option(False, "--no-parity", help="Do not compare every route with the legacy app after the final build"),
) -> None:
    """Stages 1-2 and queue setup. Generation and self-healing (stages 3-4) are then driven by the
    `ng-migrator` Copilot agent through the MCP server."""
    if check not in ("ng", "tsc"):
        raise typer.BadParameter("--check must be 'ng' or 'tsc'")

    if not dry_run and not skip_checks:
        with console.status("Preflight: checking Node.js and the npm registry..."):
            checks = doc.npm_checks()
        if not _print_checks(checks, only_failures=True):
            console.print("[red]Preflight failed[/]: fix the above, or pass --skip-checks. Run `ng-migrator doctor` for details.")
            raise typer.Exit(1)

    with console.status("Stage 1: analyzing legacy source..."):
        m = run_analysis(source_dir)
    _print_summary(m)

    rules = rules or default_rules_path()
    rb = load_rulebook(rules)
    console.print(
        f"Rulebook: {rb.original_lines} lines -> {rb.line_count} after sanitizing "
        f"(removed {len(rb.removed_sections)} hybrid/big-bang sections)"
    )

    if dry_run:
        console.rule("[bold]Dry run: Stage 2 plan")
        report = Scaffolder(target, dry_run=True, skip_install=skip_install, skip_vitest=skip_vitest, log=console.print).scaffold(m)
        if report.npm_packages:
            console.print(f"npm packages from package-map: {', '.join(report.npm_packages)}")
        if dump_prompts:
            _dump_prompts(m, rules, dump_prompts, concurrency, check, max_repairs)
        console.print("[green]Dry run complete. Nothing was written to the target.[/]")
        return

    console.rule("[bold]Stage 2: scaffolding Angular 18 workspace")
    from .setup_run import SetupError, prepare

    try:
        prepared = prepare(
            source_dir, target, rules=rules, concurrency=concurrency, check=check, max_repairs=max_repairs,
            skip_install=skip_install, skip_vitest=skip_vitest, skip_checks=True, reset=reset,
            runtime_check=not no_runtime_check, parity_check=not no_parity, log=lambda s: console.print(f"[dim]{escape(s)}[/]"), manifest=m,
        )
    except SetupError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(1)
    for w in prepared.report.warnings:
        console.print(f"[yellow]{escape(w)}[/]")
    for s in prepared.report.skipped:
        console.print(f"[dim]skipped: {escape(s)}[/]")
    if prepared.resumed:
        console.print(f"[yellow]{escape(prepared.resumed)}[/]")

    console.rule("[bold]Ready for Copilot")
    console.print(
        Panel.fit(
            f"Workspace: [bold]{prepared.target}[/]\n\n"
            "1. Make sure the MCP server is registered (see `ng-migrator copilot-setup`).\n"
            "2. In VS Code Copilot Chat, pick the [bold]ng-migrator[/] agent and say:\n"
            f"   [italic]Migrate {source_dir} into {prepared.target}[/]\n"
            f"3. Watch progress here: [bold]ng-migrator status --target {target} --watch[/]",
            title="Stages 3-4 run in Copilot",
        )
    )


def _dump_prompts(m: MigrationManifest, rules: Path, out_dir: Path, concurrency: int, check: str, max_repairs: int) -> None:
    from .worker import Orchestrator

    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        orch = Orchestrator.initialize(m, Path(tmp), rules, concurrency=concurrency, check=check, max_repairs=max_repairs)
        (out_dir / "00-rulebook.md").write_text(orch.rulebook(), encoding="utf-8")
        for t in m.tiers:
            for w, wave in enumerate(t.waves):
                for uid in wave:
                    if uid == EVENT_BUS_ID:  # generated by the engine, not by Copilot
                        continue
                    name = f"tier{t.index}-wave{w}-{uid.replace(':', '_').replace('#', '_')}.md"
                    (out_dir / name).write_text(orch.render_migrate_prompt(m.units[uid]), encoding="utf-8")
    console.print(f"Prompts written to [bold]{out_dir}[/]")


# --------------------------------------------------------------------------- #
# status / build
# --------------------------------------------------------------------------- #


def _status_renderable(target: Path):
    from .worker import Orchestrator

    orch = Orchestrator(target)
    st = orch.status()
    progress = Progress(TextColumn("{task.description}"), BarColumn(), MofNCompleteColumn(), TextColumn("{task.fields[detail]}"))
    for t in st["tiers"]:
        done = sum(v for k, v in t["status"].items() if k in (UnitStatus.GENERATED.value, UnitStatus.PASSED.value, UnitStatus.STUBBED.value))
        marker = "✔" if t["done"] else ("▶" if t["tier"] == st["current_tier"] and not st["finished"] else " ")
        detail = ", ".join(f"{k}={v}" for k, v in sorted(t["status"].items()))
        progress.add_task(f"{marker} Tier {t['tier']}: {t['label']}", total=max(t["units"], 1), completed=done if t["units"] else 1, detail=detail)
    heal = Table.grid(padding=(0, 2))
    heal.add_row("In flight", ", ".join(f"{x['unit']} ({x['kind']})" for x in st["in_flight"]) or "-")
    heal.add_row("Repairs used", ", ".join(f"{k}:{v}" for k, v in sorted(st["repairs_used"].items())) or "-")
    heal.add_row("Stubbed", ", ".join(st["stubbed"]) or "-")
    heal.add_row("Last builds", "\n".join(st["build_history"][-4:]) or "-")
    title = "finished" if st["finished"] else f"tier {st['current_tier']}, wave {st['current_wave']}"
    return Group(Panel(progress, title=f"ng-migrator: {title}"), Panel(heal, title="Self-healing"))


@app.command()
def status(
    target: Path = typer.Option(Path("modern-angular-app"), "--target", "-t"),
    watch: bool = typer.Option(False, "--watch", "-w", help="Refresh every 2 seconds"),
) -> None:
    """Show per-tier progress, in-flight Copilot tasks and self-healing state."""
    if not watch:
        console.print(_status_renderable(target))
        return
    with Live(_status_renderable(target), console=console, refresh_per_second=1) as live:
        try:
            while True:
                time.sleep(2)
                live.update(_status_renderable(target))
        except KeyboardInterrupt:
            pass


@app.command()
def build(target: Path = typer.Option(Path("modern-angular-app"), "--target", "-t")) -> None:
    """Run the current tier's build check from the terminal (same as the MCP run_build tool)."""
    from .worker import Orchestrator

    result = asyncio.run(Orchestrator(target).build())
    console.print_json(json.dumps(result))


@app.command("parity")
def parity_cmd(target: Path = typer.Option(Path("modern-angular-app"), "--target", "-t"),
               api_backend: str = typer.Option("", "--api-backend", help="Forward API calls to this backend base URL (default: NG_MIGRATOR_API_BACKEND)")) -> None:
    """Compare every route of the built app with the legacy app (headless Chrome) and write PARITY.md.
    Read-only for the run state: run `ng build` first."""
    from .analyzer import load_manifest
    from .legacy_assets import LegacyAssets
    from .parity import run_parity, write_report

    target = target.resolve()
    manifest = load_manifest(target / ".ng-migrator" / "manifest.json")
    with console.status("Loading every route in both apps..."):
        results, note = asyncio.run(run_parity(target, manifest, api_backend or None))
    path = write_report(target, results, note, LegacyAssets.load(target))
    console.print(note)
    if results:
        table = Table("Route", "Page differs (worst viewport)", "Legacy text found", "Differences")
        for r in results:
            n = len([f for f in r.findings if f.actionable])
            table.add_row(r.route.path, f"{max(r.changed.values(), default=0):.0%}", f"{r.text_match:.0%}", str(n))
        console.print(table)
    console.print(f"Report: {path}")


@app.command("check")
def runtime_check(target: Path = typer.Option(Path("modern-angular-app"), "--target", "-t"),
                  api_backend: str = typer.Option("", "--api-backend", help="Forward API calls to this backend base URL (default: NG_MIGRATOR_API_BACKEND)")) -> None:
    """Load every legacy route in the built app (headless Chrome) and list console errors and empty pages.
    Read-only: run `ng build` first; this does not change the run state."""
    from .analyzer import load_manifest
    from .smoke import run_smoke

    target = target.resolve()
    manifest = load_manifest(target / ".ng-migrator" / "manifest.json")
    with console.status("Loading every route in headless Chrome..."):
        results, note = asyncio.run(run_smoke(target, manifest, api_backend or None))
    console.print(note)
    if results is None:
        raise typer.Exit(1)
    table = Table("Route", "Result", "Detail")
    for r in results:
        if r.ok:
            table.add_row(r.route.path, "[green]ok[/]" + (" (stub)" if r.stub else ""), "")
            continue
        detail = [escape(e.strip().splitlines()[0][:160]) for e in r.errors[:3]]
        if not r.rendered:
            detail.append(f"<{r.route.selector}> not rendered")
        elif r.empty:
            detail.append(f"<{r.route.selector}> is empty")
        if r.unverified:
            detail.insert(0, f"needs the backend: {len(r.no_backend)} API call(s) unanswered")
        table.add_row(r.route.path, "[yellow]not verified[/]" if r.unverified else "[red]fail[/]", "\n".join(detail))
    console.print(table)
    missing = sorted({u for r in results for u in r.missing_resources})
    if missing:
        console.print(f"[yellow]{len(missing)} missing resource(s) (404):[/] " + ", ".join(escape(m) for m in missing[:10]))
    raise typer.Exit(0 if all(r.ok or r.unverified for r in results) else 1)


# --------------------------------------------------------------------------- #
# Copilot integration
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #


def _print_checks(checks: list[doc.Check], *, only_failures: bool = False) -> bool:
    """Print checks; return False if any required check failed."""
    shown = [c for c in checks if not (only_failures and c.ok)]
    if shown:
        table = Table(show_header=not only_failures)
        for col in ("Check", "Status", "Detail"):
            table.add_column(col)
        for c in shown:
            status = "[green]ok[/]" if c.ok else ("[red]FAIL[/]" if c.required else "[yellow]warn[/]")
            table.add_row(escape(c.name), status, escape(c.detail))
        console.print(table)
        for c in shown:
            if not c.ok and c.hint:
                console.print(f"[bold]{escape(c.name)}[/]: {escape(c.hint)}")
    return all(c.ok for c in checks if c.required)


@app.command()
def doctor() -> None:
    """Check Node.js, npm and whether the npm and Python package registries are reachable
    (corporate networks often block them and require a mirror)."""
    with console.status("Checking environment..."):
        checks = doc.all_checks()
    ok = _print_checks(checks)
    if not ok:
        raise typer.Exit(1)
    console.print("[green]Ready to run ng-migrator.[/]")


@app.command()
def mcp() -> None:
    """Start the MCP server on stdio (VS Code / Copilot launches this)."""
    from .mcp_server import main

    main()


AGENT_MD = """\
---
name: ng-migrator
description: Migrate an AngularJS 1.x codebase into a new standalone Angular 18 app with the ng-migrator engine (tiered work queue, Copilot writes each unit, self-healing ng build loop).
argument-hint: "Migrate <legacy source dir> into <target dir>"
tools: ['ng-migrator/*', 'read', 'search', 'execute', 'agent', 'todo']
---

You are the coordinator of an AngularJS 1.x -> Angular 18 greenfield migration. The `ng-migrator`
MCP server plans the work (dependency tiers and waves), writes every file and runs the compiler.
You write the Angular 18 code, one unit per task, and you never edit files in the target
workspace yourself.

## 0. Before anything else
- Check that the `ng-migrator` MCP tools (`next_task`, `submit_artifact`, `run_build`, ...) are
  available. If they are not, STOP: tell the user the ng-migrator MCP server is not running and to
  check "MCP: List Servers" -> ng-migrator -> Show Output. A common cause is `uvx` not being on VS
  Code's PATH; after installing uv, quit VS Code completely and reopen it. Do not start subagents
  and do not try to migrate any other way.
- If your task says you are an "ng-migrator worker", you are a worker, not the coordinator: skip
  sections 1 and 3, never start subagents, and only run the work loop for `migrate` / `repair`
  tasks. Stop and report when `next_task` returns `wait`, `build` or `done`.

## 1. Set up (once)
- You need the legacy source directory and the target directory. Ask the user if they did not say.
- Call `start_migration(source_dir, target_dir{rules_arg})`. It checks Node/npm, analyzes the legacy code and
  scaffolds the Angular 18 workspace (`ng new`, packages, assets) in the background; if the target
  already holds a run it resumes it. Then call `setup_status(target_dir)` repeatedly (each call waits
  up to ~25 s) until `state` is `ready`, telling the user the current `step` every few calls. Setup
  usually takes 2-6 minutes. Do not run `ng new`, npm or ng-migrator in the terminal yourself.
- If `state` is `failed`, show the user `error` and stop (typical causes: Node.js too old, the npm
  registry blocked; `{cmd} doctor` in a terminal gives details).
- When ready, tell the user the unit and tier counts from `summary`, then call
  `get_rulebook(target_dir)` once. It is the binding coding standard for every unit.

## 2. Work loop
Call `next_task(target_dir)` and act on `kind`:
- `migrate` / `repair`: follow `instructions` exactly (planned file path, exported name, selector,
  dependency import paths). Then call `submit_artifact` with `target_dir`, `unit_id`, `lease_token`,
  `ts_code`, `public_interface_summary`, and `html_code` / `scss_code` / `spec_code` when relevant.
  If it returns `ok: false`, fix the problem and submit again with the same lease. If you truly
  cannot do the unit, call `release_task` with a reason; a task released 3 times is replaced with a
  compiling stub and listed in MANUAL_REVIEW.md, so prefer submitting your best faithful attempt.
- Found a defect in a unit that was already submitted (yours or another subagent's)? Do not edit its
  files and do not resubmit it (its lease is gone). Call `reopen_unit(target_dir, unit_id, reason)`
  with the defect and where it is; next_task then hands it out first as a repair task. Then carry on.
- Keep going until `next_task` returns `done`: a long run is normal. Never stop because many units
  remain, and do not stop to report progress; report in one line and continue.
- `build`: call `run_build(target_dir)`. The build and its checks run in the background: if the answer
  has `"state": "running"`, tell the user the `step` and call `run_build` again (it resumes waiting; it
  never starts a second build). The last tier's checks take several minutes, so expect many such
  answers; never give up or ask for a longer timeout. When the result arrives, tell the user in one
  line: tier, pass/fail, repairs queued, units stubbed. After the last tier, `run_build` also loads every route of the app in
  headless Chrome (`runtime_check` in the result); console errors, empty pages and routes that do not
  render their component come back as `repair` tasks like compile errors do. It then compares every
  route with the legacy app side by side (`parity_check`) and writes `PARITY.md`; units that look or
  behave differently come back once as `repair` tasks titled "Match the legacy app". A passing build is
  not the finish line: keep calling `next_task` until it returns `done`.
  The check server has no backend unless one is configured: routes whose API calls it can't answer are
  reported as "not verified", not as defects, and the run still finishes. Never weaken guards,
  authorization or error handling to make a route pass. If the user gives the URL of a running legacy
  backend, call `run_build(target_dir, api_backend=<url>)` and the checks forward API calls there.
- `wait`: other workers hold leases. If you started subagents, wait for them. If none of your
  subagents is working on the listed in-flight units (they were leased in an earlier chat, or before
  your context was summarized), call `reclaim_tasks(target_dir)`, then `next_task` again.
- `done`: call `status(target_dir)`, summarize the result, and point to `MANUAL_REVIEW.md` if any
  units were stubbed, and to `PARITY.md` for the remaining differences from the legacy app.

## 3. Parallelism
Units in one wave are independent. If you can run subagents, start up to the configured concurrency
(default 5) in parallel when a wave has several units. Give each one this task: "You are an
ng-migrator worker for target_dir=<target>. Call get_rulebook once, then repeatedly call next_task.
For migrate/repair tasks, write the code and call submit_artifact. Do not start subagents. Stop and
report when next_task returns wait, build or done." You (the coordinator) handle `build` and `done`.
Only the coordinator starts subagents; workers never do.

## Rules
- Output native standalone Angular 18 only: signals, `inject()`, `input()`/`output()`,
  `@if`/`@for`, OnPush, functional interceptors and guards. No NgModules, no ngUpgrade or hybrid code.
- Keep the exported symbol names and paths the task gives you; other units import them.
- Never leave something out silently. Release a task only when the engine failed to give you legacy
  code the unit needs (a template it renders, a route with nothing to load); say exactly what is
  missing. These are not reasons to release; handle them and submit:
  - A dependency marked STUBBED: code against its legacy behaviour and the interface shown; the
    stub is replaced later.
  - A legacy global library with no package-map replacement (e.g. `AmCharts`): `declare const
    AmCharts: any;`, use it as the legacy code does, guard with `typeof AmCharts !== 'undefined'`.
  - A hard-coded API key or secret: do not copy it; read it from an exported `InjectionToken<string>`
    with `factory: () => ''` defined in your file, skip the call when it is empty, and mention the
    token in `public_interface_summary`.
  - Data, URLs or mappings that are in the legacy code or the task (state names to paths are in the
    task's route table): port them as they are.
- `repair` errors marked `runtime error` happened in the browser, not the compiler: read the route,
  message and source line, and fix the behaviour (missing provider, bad template expression, empty view).
- The legacy theme CSS and vendor libraries (jQuery plugins, chart and map libraries) are loaded
  globally, as in the legacy app. Keep the legacy markup structure, wrapper elements and class names so
  the theme styles your component the same way; use library globals as the legacy code does.
- A prompt section "What the legacy app renders (captured at runtime)" is the markup the legacy app
  really produced for this unit. Match its element structure, wrappers and class names exactly; it wins
  over a guess from the template when they disagree (template functions, `replace: true`, transclusion).
- "Match the legacy app" repairs list concrete differences (missing text, font/colour/position of an
  element, markup structure that differs from the legacy snapshot, a component that looks different at
  some viewport, with a legacy | new | diff crop image, missing charts or tables, errors only the new
  app has). Fix them in the markup and behaviour; do not restyle with new CSS what the legacy theme
  already styles. If a component only moved because something above it changed, leave it.
- `public_interface_summary` must be declaration-only TypeScript (no bodies), because dependent
  units see only this summary.
- Never edit `<target>/.ng-migrator/` or write files in the target with your own edit tools.
"""


def copilot_home() -> Path:
    """Copilot's own config folder (agent-host sessions read user agents from <it>/agents)."""
    return Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot").expanduser()


def vscode_user_dir() -> Path:
    """VS Code (stable) user profile directory for this OS."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Code" / "User"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "Code" / "User"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "Code" / "User"


def merge_mcp_config(path: Path, key: str, entry: dict) -> Path | None:
    """Add or replace the ng-migrator server in an MCP config, keeping every other server.

    VS Code's mcp.json is JSONC. If the file has comments they cannot survive a JSON
    rewrite, so the original is copied to <name>.bak first; that path is returned.
    """
    raw = path.read_text() if path.exists() else ""
    clean = strip_jsonc(raw) if raw.strip() else ""
    data = json.loads(clean) if clean.strip() else {}
    backup = None
    if raw.strip() and clean != raw:
        try:
            unchanged = json.loads(raw) == data
        except json.JSONDecodeError:
            unchanged = False
        if not unchanged:
            backup = path.with_name(path.name + ".bak")
            shutil.copyfile(path, backup)
    data.setdefault(key, {})["ng-migrator"] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")
    return backup


@app.command("copilot-setup")
def copilot_setup(
    workspace: Path = typer.Option(Path("."), "--workspace", "-w", help="VS Code workspace to configure"),
    source: str = typer.Option("auto", "--source", help="How Copilot launches the tool: auto | git | pypi | local"),
    git_url: str | None = typer.Option(None, "--git-url", help="Repository URL for --source git (default: detected)"),
    pin: bool = typer.Option(False, "--pin", help="Pin the git install to the exact commit currently installed"),
    rules: Path | None = typer.Option(None, "--rules", "-r", help="Custom rulebook to reference (default: bundled)"),
    force: bool = typer.Option(False, "--force", help="Overwrite the agent file if it exists"),
    global_: bool = typer.Option(
        False, "--global", "-g",
        help="Install for every workspace: agent and MCP server go into your VS Code user profile",
    ),
    user_dir: Path | None = typer.Option(
        None, "--user-dir",
        help="VS Code user profile directory for --global (default: Code/User for this OS; use for Insiders or custom profiles)",
    ),
) -> None:
    """Register the MCP server and the `ng-migrator` custom agent for GitHub Copilot in a workspace,
    or with --global in your VS Code user profile (available in every workspace).

    Run it through uvx, e.g.
    `uvx --from git+https://github.com/rajeevkanth/ng-migrator ng-migrator copilot-setup --global`;
    the generated configs then launch the tool the same way (no local paths)."""
    if source == "auto":
        launcher = launch.git_launcher(git_url) if git_url else launch.detect(pin=pin)
    elif source == "git":
        detected = launch.detect(pin=pin)
        if git_url:
            launcher = launch.git_launcher(git_url)
        elif detected.mode == "git":
            launcher = detected
        else:
            raise typer.BadParameter("--source git needs --git-url (this copy was not installed from git)")
    elif source == "pypi":
        launcher = launch.pypi_launcher()
    elif source == "local":
        launcher = launch.local_launcher()
    else:
        raise typer.BadParameter("--source must be auto, git, pypi or local")

    rules_arg = f', rules_path="{rules.resolve().as_posix()}"' if rules else ""
    agent = AGENT_MD.format(cmd=launcher.shell(), rules_arg=rules_arg)
    portable = {"type": "stdio", "command": launcher.command, "args": launcher.args("mcp"), "tools": ["*"]}
    editor = {"type": "stdio", "command": launcher.command, "args": launcher.args("mcp")}

    if global_:
        # The user profile is per machine, so an absolute uvx path is safe there. It also keeps
        # the server working when VS Code was started (e.g. from the Dock) with a PATH that does
        # not include uv's install directory.
        resolved = shutil.which(launcher.command) if launcher.command == "uvx" else None
        if resolved:
            editor = {**editor, "command": resolved}
        profile = (user_dir or vscode_user_dir()).expanduser().resolve()
        # Classic Copilot Chat reads user agents from the profile's prompts/ folder; Copilot agent-host
        # sessions ("Copilot · Interactive") read them from ~/.copilot/agents instead. Write both.
        agent_paths = [profile / "prompts" / "ng-migrator.agent.md", copilot_home() / "agents" / "ng-migrator.agent.md"]
        mcp_targets = [(profile / "mcp.json", "servers", editor)]
    else:
        ws = workspace.resolve()
        agent_paths = [ws / ".github" / "agents" / "ng-migrator.agent.md"]
        mcp_targets = [(ws / ".mcp.json", "mcpServers", portable), (ws / ".vscode" / "mcp.json", "servers", editor)]

    for agent_path in agent_paths:
        if agent_path.exists() and not force:
            console.print(f"[yellow]exists, skipped (use --force)[/] {agent_path}")
        else:
            agent_path.parent.mkdir(parents=True, exist_ok=True)
            agent_path.write_text(agent)
            console.print(f"wrote    {agent_path}")
    for path, key, entry in mcp_targets:
        backup = merge_mcp_config(path, key, entry)
        console.print(f"wrote    {path}")
        if backup:
            console.print(f"[yellow]{path.name} had comments, which JSON rewriting drops; original saved to {backup}[/]")
    console.print(f"Launch command ({launcher.mode}): [bold]{launcher.shell('mcp')}[/]")
    if global_:
        console.print(
            "Installed for every workspace. Remove any per-folder copies (.github/agents/ng-migrator.agent.md, "
            ".mcp.json / .vscode/mcp.json entries) to avoid seeing the agent twice."
        )
    if launcher.mode != "local" and not shutil.which("uvx"):
        console.print("[yellow]uvx not found on PATH; install uv (https://docs.astral.sh/uv/) so Copilot can start the server.[/]")
    console.print("In VS Code: open Copilot Chat, choose the [bold]ng-migrator[/] agent, and trust the MCP server when prompted.")


if __name__ == "__main__":
    app()
