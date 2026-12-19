"""MCP server (stdio) that lets GitHub Copilot agent mode drive a migration.

Copilot's model does the code generation; this server supplies deterministic analysis,
minimal-context work items, file writing, the build/repair loop and the circuit breaker.

Tools
-----
start_migration(source, target)     Stages 1-2 in the background: preflight, analysis, ng new, npm install.
setup_status(target_dir)            Progress of start_migration (waits up to ~25 s for news).
analyze(source_dir)                 Stage 1 summary (tiers, counts, third-party deps).
get_rulebook(target_dir)            The sanitized Angular 18 rulebook (load once per conversation).
next_task(target_dir)               migrate | repair | build | wait | done.
submit_artifact(...)                Hand back generated code for a leased unit.
release_task(...)                   Give a lease back without submitting.
reopen_unit(target_dir, unit_id, r)  Queue a repair for an already submitted unit with a defect.
run_build(target_dir)               Tier build + checks in the background; answers within ~45 s (poll while running).
status(target_dir)                  Progress per tier.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from .analyzer import analyze as run_analysis
from .analyzer import summarize
from .models import GeneratedFile, MigratedArtifact
from .setup_run import SetupJob
from .models import TaskKind, WorkTask
from .worker import Orchestrator

INSTRUCTIONS = """\
ng-migrator migrates an AngularJS 1.x codebase into a new standalone Angular 18 workspace.
You (the agent) write the Angular code; the server plans the work, writes files and compiles.
Start: start_migration(source_dir, target_dir), then setup_status until state is ready.
Loop: next_task -> (migrate|repair: write code, submit_artifact) | (build: run_build) |
(wait: let in-flight subagents finish) | (done: report).\nrun_build answers `state: running` while it works: call it again until the result arrives. Load get_rulebook once and follow it.
"""

server = MCPServer(name="ng-migrator", instructions=INSTRUCTIONS)
_orchestrators: dict[str, Orchestrator] = {}


def _needs_run(fn):
    """Tools that need a run answer `not_started` (with what to do) instead of failing when there is none."""
    import functools
    import inspect

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except NotStarted as exc:
                return _not_started(str(exc))
    else:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except NotStarted as exc:
                return _not_started(str(exc))
    return wrapper


class NotStarted(Exception):
    """No run in the target yet (or it was deleted): the agent must call start_migration."""


def _not_started(target_dir: str) -> str:
    return json.dumps({"state": "not_started", "target_dir": _key(target_dir),
                       "message": "There is no migration in this folder (never started, or its files were deleted).",
                       "next": "call start_migration(source_dir, target_dir), then setup_status until ready"}, indent=2)


def _orch(target_dir: str) -> Orchestrator:
    key = str(Path(target_dir).expanduser().resolve())
    if not (Path(key) / ".ng-migrator" / "state.json").exists():
        _orchestrators.pop(key, None)
        raise NotStarted(key)
    orch = _orchestrators.get(key)
    if orch is None or (orch.is_stale() and not orch.lock.locked()):
        orch = _orchestrators[key] = Orchestrator(Path(key))
    return orch


_setups: dict[str, SetupJob] = {}
SETUP_POLL_S = 25


def _key(target_dir: str) -> str:
    return str(Path(target_dir).expanduser().resolve())


@server.tool()
def start_migration(
    source_dir: str,
    target_dir: str,
    check: str = "tsc",
    concurrency: int = 5,
    max_repairs: int = 3,
    skip_vitest: bool = False,
    reset: bool = False,
    rules_path: str = "",
) -> str:
    """Start (or resume) a migration: Node/npm preflight, Stage 1 analysis of source_dir, and Stage 2
    scaffolding of target_dir (ng new, strict tsconfig, packages, assets, work queue). Runs in the
    background because ng new and npm install take minutes: call setup_status(target_dir) until its
    state is `ready` (or `failed`), then get_rulebook and next_task. If target_dir already holds a run,
    it is resumed: unchanged units keep their results and only new or changed units are queued.
    check: 'tsc' (fast type-check for intermediate tiers) or 'ng' (full ng build every tier); the last
    tier always uses ng build plus the runtime check. reset=true discards the previous run state.
    rules_path: a custom rulebook .md (default: the bundled one)."""
    key = _key(target_dir)
    job = _setups.get(key)
    if job is not None and job.state == "running":
        return json.dumps({"ok": True, "message": "Setup is already running; call setup_status.", **job.report()})
    job = _setups[key] = SetupJob(str(Path(source_dir).expanduser().resolve()), key)
    _orchestrators.pop(key, None)
    rules = Path(rules_path).expanduser() if rules_path else None
    job.start(check=check, concurrency=concurrency, max_repairs=max_repairs, skip_vitest=skip_vitest, reset=reset,
              rules=rules)
    return json.dumps({"ok": True, "message": "Setup started. Call setup_status(target_dir) until state is ready.",
                       **job.report()}, indent=2)


@server.tool()
async def setup_status(target_dir: str) -> str:
    """Progress of start_migration for target_dir. Waits up to ~25 seconds for the next step before
    answering, so call it again while `state` is `running`. Tell the user the current `step` now and
    then. When `ready`, call get_rulebook then next_task; when `failed`, show the user `error`."""
    key = _key(target_dir)
    job = _setups.get(key)
    if job is None:
        if (Path(key) / ".ng-migrator" / "state.json").exists():
            return json.dumps({"state": "ready", "target_dir": key, "next": "call get_rulebook, then next_task"})
        return json.dumps({"state": "not_started", "target_dir": key, "next": "call start_migration"})
    if job.state == "running":
        job.changed.clear()
        await asyncio.to_thread(job.changed.wait, SETUP_POLL_S)
    if job.state != "running":
        _orchestrators.pop(key, None)  # load the fresh state on the next call
    return json.dumps(job.report(), indent=2)


@server.tool()
def analyze(source_dir: str) -> str:
    """Run Stage 1 static analysis on an AngularJS source tree and return tiers, unit counts,
    third-party dependencies, broken cycles and warnings as JSON. Read-only."""
    m = run_analysis(Path(source_dir).expanduser())
    return json.dumps(
        {
            "files_scanned": m.files_scanned,
            "tiers": [{"tier": t.index, "label": t.label, "waves": t.waves} for t in m.tiers],
            "kinds_per_tier": summarize(m),
            "events": sorted(m.events),
            "third_party": [f"{d.name} ({d.source})" for d in m.third_party],
            "cycles_broken": m.cycles_broken,
            "unpaired_templates": m.unpaired_templates,
            "warnings": m.warnings[:50],
        },
        indent=2,
    )


@server.tool()
@_needs_run
def get_rulebook(target_dir: str) -> str:
    """Return the sanitized Angular 18 migration rulebook (greenfield override applied).
    Call once per conversation and follow it for every unit you write."""
    return _orch(target_dir).rulebook()


@server.tool()
@_needs_run
async def next_task(target_dir: str) -> str:
    """Lease the next unit of work. Returns JSON with `kind`:
    migrate/repair -> follow `instructions`, then call submit_artifact with unit_id and lease_token;
    build -> call run_build; wait -> other tasks are in flight, finish yours first (or, while a build
    runs, call run_build to follow it); done -> report."""
    job = _builds.get(_key(target_dir))
    if job is not None and not job.task.done():
        return WorkTask(kind=TaskKind.WAIT, message=f"A build is running ({job.report()['step']}). Call run_build "
                        "to follow it; it answers within a minute each time.").model_dump_json(indent=2, exclude_none=True)
    task = await _orch(target_dir).next_task()
    return task.model_dump_json(indent=2, exclude_none=True)


@server.tool()
@_needs_run
async def submit_artifact(
    target_dir: str,
    unit_id: str,
    lease_token: str,
    ts_code: str,
    public_interface_summary: str,
    html_code: str = "",
    scss_code: str = "",
    spec_code: str = "",
    ts_file_path: str = "",
    additional_files: list[GeneratedFile] | None = None,
) -> str:
    """Submit the Angular 18 code for a leased migrate/repair task. The server writes ts_code to the
    planned path and html/scss/spec to sibling files with the same stem. public_interface_summary is a
    declaration-only (.d.ts style) summary of the exports that dependent units will import.
    additional_files: optional extra files under src/ (e.g. shared model interfaces)."""
    artifact = MigratedArtifact(
        ts_file_path=ts_file_path,
        ts_code=ts_code,
        html_code=html_code,
        scss_code=scss_code,
        spec_code=spec_code,
        public_interface_summary=public_interface_summary,
        additional_files=additional_files or [],
    )
    try:
        result = await _orch(target_dir).submit(unit_id, lease_token, artifact)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps({"ok": True, **result}, indent=2)


@server.tool()
@_needs_run
async def reclaim_tasks(target_dir: str) -> str:
    """Return every in-flight (leased) task to the queue. Use it when next_task keeps answering `wait` for
    tasks that none of your subagents is working on, e.g. leased in an earlier chat or before your context
    was summarized. Never call it while your own subagents are still working: their submits would fail."""
    return await _orch(target_dir).reclaim()


@server.tool()
@_needs_run
async def reopen_unit(target_dir: str, unit_id: str, reason: str) -> str:
    """Reopen a unit that was already submitted because you found a defect in it (submit_artifact refuses a
    unit you no longer lease). `reason`: the defect and where it is. The unit becomes a repair task that
    next_task hands out first; at most 2 reopens per unit. Not while a build is running."""
    job = _builds.get(_key(target_dir))
    if job is not None and not job.task.done():
        return "A build is running: call run_build until it finishes, then reopen the unit."
    return await _orch(target_dir).reopen(unit_id, reason)


@server.tool()
@_needs_run
async def release_task(target_dir: str, unit_id: str, lease_token: str, reason: str = "") -> str:
    """Return a leased task to the queue without submitting (e.g. you cannot complete it)."""
    return await _orch(target_dir).release(unit_id, lease_token, reason)


class BuildJob:
    """A build (plus the runtime and parity checks after the last tier) running in the background, so no
    single tool call has to outlast the client's timeout."""

    def __init__(self, orch: Orchestrator):
        self.orch = orch
        self.started = time.monotonic()
        self.task = asyncio.create_task(orch.build())

    def report(self) -> dict:
        return {"state": "running", "step": self.orch.progress or "starting",
                "elapsed_s": int(time.monotonic() - self.started)}


_builds: dict[str, BuildJob] = {}
BUILD_POLL_S = 45


@server.tool()
@_needs_run
async def run_build(target_dir: str, api_backend: str = "") -> str:
    """Compile the workspace for the current tier (`ng build`, or `tsc --noEmit` for intermediate
    tiers if configured); after the last tier also load every route (runtime check) and compare it with
    the legacy app (parity check). On failure, errors are mapped to their units and repair tasks are
    queued; units that exhausted their repair attempts are replaced with compiling TODO stubs and logged
    in MANUAL_REVIEW.md. The work runs in the background: this answers within ~45 seconds, either with
    the result or with `state: running` and the current `step`. While it is running, call run_build
    again (it resumes waiting, it does not start another build) until the result comes back.
    api_backend: base URL of the running legacy backend (e.g. https://localhost:44300/cbis), only when the
    user gives one: the runtime and parity checks forward API calls there (kept for later builds). Without
    one, routes that fail only because their API calls can't be served are reported as not verified,
    not as defects; never weaken guards or authorization to make them pass."""
    key = _key(target_dir)
    job = _builds.get(key)
    if job is None:
        orch = _orch(target_dir)
        if api_backend.strip():
            orch.state.api_backend = api_backend.strip().rstrip("/")
            orch.save()
        job = _builds[key] = BuildJob(orch)
    done, _ = await asyncio.wait({job.task}, timeout=BUILD_POLL_S)
    if not done:
        return json.dumps({**job.report(), "next": "call run_build again to keep waiting"}, indent=2)
    _builds.pop(key, None)
    try:
        return json.dumps(job.task.result(), indent=2)
    except Exception as exc:  # report it; the next run_build starts a fresh build
        return json.dumps({"ok": False, "message": f"the build failed to run: {exc}"}, indent=2)


@server.tool()
@_needs_run
def status(target_dir: str) -> str:
    """Progress of the run: per-tier unit statuses, in-flight leases, stubs, build history."""
    return json.dumps(_orch(target_dir).status(), indent=2)


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
