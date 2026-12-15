"""MCP server (stdio) that lets GitHub Copilot agent mode drive a migration.

Copilot's model does the code generation; this server supplies deterministic analysis,
minimal-context work items, file writing, the build/repair loop and the circuit breaker.

Tools
-----
analyze(source_dir)                 Stage 1 summary (tiers, counts, third-party deps).
get_rulebook(target_dir)            The sanitized Angular 18 rulebook (load once per conversation).
next_task(target_dir)               migrate | repair | build | wait | done.
submit_artifact(...)                Hand back generated code for a leased unit.
release_task(...)                   Give a lease back without submitting.
run_build(target_dir)               Tier build + error mapping + repair queueing + stubs.
status(target_dir)                  Progress per tier.
"""

from __future__ import annotations

import json
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from .analyzer import analyze as run_analysis
from .analyzer import summarize
from .models import GeneratedFile, MigratedArtifact
from .worker import Orchestrator

INSTRUCTIONS = """\
ng-migrator migrates an AngularJS 1.x codebase into a new standalone Angular 18 workspace.
You (the agent) write the Angular code; the server plans the work, writes files and compiles.
Loop: next_task -> (migrate|repair: write code, submit_artifact) | (build: run_build) |
(wait: let in-flight subagents finish) | (done: report). Load get_rulebook once and follow it.
"""

server = MCPServer(name="ng-migrator", instructions=INSTRUCTIONS)
_orchestrators: dict[str, Orchestrator] = {}


def _orch(target_dir: str) -> Orchestrator:
    key = str(Path(target_dir).expanduser().resolve())
    orch = _orchestrators.get(key)
    if orch is None or (orch.is_stale() and not orch.lock.locked()):
        orch = _orchestrators[key] = Orchestrator(Path(key))
    return orch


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
def get_rulebook(target_dir: str) -> str:
    """Return the sanitized Angular 18 migration rulebook (greenfield override applied).
    Call once per conversation and follow it for every unit you write."""
    return _orch(target_dir).rulebook()


@server.tool()
async def next_task(target_dir: str) -> str:
    """Lease the next unit of work. Returns JSON with `kind`:
    migrate/repair -> follow `instructions`, then call submit_artifact with unit_id and lease_token;
    build -> call run_build; wait -> other tasks are in flight, finish yours first; done -> report."""
    task = await _orch(target_dir).next_task()
    return task.model_dump_json(indent=2, exclude_none=True)


@server.tool()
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
async def release_task(target_dir: str, unit_id: str, lease_token: str, reason: str = "") -> str:
    """Return a leased task to the queue without submitting (e.g. you cannot complete it)."""
    return await _orch(target_dir).release(unit_id, lease_token, reason)


@server.tool()
async def run_build(target_dir: str) -> str:
    """Compile the workspace for the current tier (`ng build`, or `tsc --noEmit` for intermediate
    tiers if configured). On failure, errors are mapped to their units and repair tasks are queued;
    units that exhausted their repair attempts are replaced with compiling TODO stubs and logged in
    MANUAL_REVIEW.md. Can take a few minutes."""
    return json.dumps(await _orch(target_dir).build(), indent=2)


@server.tool()
def status(target_dir: str) -> str:
    """Progress of the run: per-tier unit statuses, in-flight leases, stubs, build history."""
    return json.dumps(_orch(target_dir).status(), indent=2)


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
