"""Stages 1-2 as one function: preflight, analysis, scaffolding and queue setup.

Used by `ng-migrator run` (terminal) and by the MCP `start_migration` tool, which runs it in a
background thread so Copilot can start a migration from chat without a separate terminal step.
"""

from __future__ import annotations

import asyncio

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import doctor as doc
from .analyzer import analyze
from .models import MigrationManifest
from .rulebook import default_rules_path
from .legacy_assets import migrate_global_assets
from .legacy_dom import capture_legacy_dom
from .scaffolder import ScaffoldReport, Scaffolder


class SetupError(RuntimeError):
    pass


@dataclass
class Prepared:
    manifest: MigrationManifest
    report: ScaffoldReport
    target: Path
    resumed: str | None  # the "resume: ..." note when an existing run was resumed


def prepare(
    source_dir: Path,
    target: Path,
    *,
    rules: Path | None = None,
    concurrency: int = 5,
    check: str = "ng",
    max_repairs: int = 3,
    skip_install: bool = False,
    skip_vitest: bool = False,
    skip_checks: bool = False,
    reset: bool = False,
    runtime_check: bool = True,
    parity_check: bool = True,
    log: Callable[[str], None] = print,
    manifest: MigrationManifest | None = None,
) -> Prepared:
    """Run Stages 1-2 and initialize (or resume) the work queue. Raises SetupError on failure."""
    from .worker import Orchestrator

    source_dir, target = source_dir.expanduser().resolve(), target.expanduser().resolve()
    if check not in ("ng", "tsc"):
        raise SetupError("check must be 'ng' or 'tsc'")
    if not source_dir.is_dir():
        raise SetupError(f"source directory not found: {source_dir}")

    if not skip_checks:
        log("Preflight: checking Node.js, npm and the npm registry")
        failed = [c for c in doc.npm_checks() if c.required and not c.ok]
        if failed:
            raise SetupError("Preflight failed:\n" + "\n".join(
                f"- {c.name}: {c.detail}" + (f" ({c.hint})" if c.hint else "") for c in failed))

    if manifest is None:
        log(f"Stage 1: analyzing {source_dir}")
        manifest = analyze(source_dir)
    log(f"Stage 1: {len(manifest.units)} units in {len([t for t in manifest.tiers if t.unit_ids])} tiers")

    if reset:
        (target / ".ng-migrator" / "state.json").unlink(missing_ok=True)
    log("Stage 2: scaffolding the Angular 18 workspace (ng new and npm install can take a few minutes)")
    scaffolder = Scaffolder(target, skip_install=skip_install, skip_vitest=skip_vitest, log=log)
    try:
        report = scaffolder.scaffold(manifest)
    except RuntimeError as exc:
        raise SetupError(f"Scaffolding failed: {exc}") from exc

    log("Global assets: legacy theme, vendor stylesheets and scripts, vendor images")
    try:
        assets = migrate_global_assets(target, manifest, log=log, install=not skip_install)
        for note in assets.notes:
            log(f"note: {note.splitlines()[0]}")
    except Exception as exc:  # the look matters, but the migration can proceed without it
        log(f"warning: global assets were not migrated: {exc}")

    if parity_check:
        log("Legacy DOM: loading every legacy route to record what each unit renders")
        try:
            log(asyncio.run(capture_legacy_dom(target, manifest, log=lambda _m: None)))
        except Exception as exc:  # prompts fall back to the templates
            log(f"warning: legacy DOM was not captured: {exc}")

    orch = Orchestrator.initialize(
        manifest, target, rules or default_rules_path(), concurrency=concurrency, check=check,
        max_repairs=max_repairs, reset=reset, runtime_check=runtime_check, parity_check=parity_check,
    )
    last = orch.state.build_history[-1] if orch.state.build_history else ""
    resumed = last if last.startswith("resume:") else None
    if resumed:
        log(resumed)
    log("Ready: the work queue is set up")
    return Prepared(manifest=manifest, report=report, target=orch.target, resumed=resumed)


@dataclass
class SetupJob:
    """A prepare() call running in a background thread, with a log the MCP tools can read."""

    source_dir: str
    target_dir: str
    state: str = "running"  # running | ready | failed
    log: list[str] = field(default_factory=list)
    error: str = ""
    started: float = field(default_factory=time.time)
    finished: float | None = None
    summary: dict = field(default_factory=dict)
    changed: threading.Event = field(default_factory=threading.Event)

    def add(self, line: str) -> None:
        self.log.append(line)
        self.changed.set()

    def run(self, **kwargs) -> None:
        try:
            p = prepare(Path(self.source_dir), Path(self.target_dir), log=self.add, **kwargs)
            self.summary = {
                "units": len(p.manifest.units),
                "tiers": [{"tier": t.index, "label": t.label, "units": len(t.unit_ids)} for t in p.manifest.tiers if t.unit_ids],
                "warnings": p.report.warnings[:10],
                "resumed": p.resumed,
            }
            self.state = "ready"
        except SetupError as exc:
            self.error, self.state = str(exc), "failed"
        except Exception as exc:  # unexpected: report it instead of leaving the job running forever
            self.error, self.state = f"{type(exc).__name__}: {exc}", "failed"
        finally:
            self.finished = time.time()
            self.changed.set()

    def start(self, **kwargs) -> None:
        threading.Thread(target=self.run, kwargs=kwargs, daemon=True).start()

    def report(self) -> dict:
        out = {
            "state": self.state,
            "source_dir": self.source_dir,
            "target_dir": self.target_dir,
            "elapsed_s": round((self.finished or time.time()) - self.started),
            "step": self.log[-1] if self.log else "starting",
            "log_tail": self.log[-12:],
        }
        if self.state == "failed":
            out["error"] = self.error
        if self.state == "ready":
            out["summary"] = self.summary
            out["next"] = "call get_rulebook(target_dir) once, then next_task(target_dir)"
        return out
