"""Rulebook sanitizer, compiler-output parser and the MCP work-queue state machine."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ng_migrator import worker as worker_mod
from ng_migrator.analyzer import analyze
from ng_migrator.compiler_loop import assign_to_units, parse_diagnostics, render_stub
from ng_migrator.models import BuildResult, MigratedArtifact, TaskKind, UnitStatus
from ng_migrator.rulebook import GREENFIELD_OVERRIDE, load_rulebook, sanitize
from ng_migrator.worker import Orchestrator

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "rules" / "angularjs-to-angular-18.instructions.md"
FIXTURE = Path(__file__).parent / "fixtures" / "sample_app"


# --------------------------------------------------------------------------- #
# Rulebook
# --------------------------------------------------------------------------- #

SAMPLE_RULES = """---
description: 'hybrid by default'
---
# Rules
## Migration paths
### Path A: Big-bang rewrite
Avoid this.
### Path B: ngUpgrade hybrid
Use UpgradeModule.
## Anti-patterns
### Mode C: Migration-specific mistakes
#### C-001: Recommending big-bang rewrite without considering ngUpgrade
Use downgradeComponent.
```ts
# not a heading inside a fence
```
#### C-009: Translating `$rootScope.$broadcast` literally
Use a service with a signal.
## Common ngUpgrade gotchas
Bootstrap order.
## Signals
Use signal().
"""


def test_sanitize_removes_hybrid_sections_and_keeps_the_rest():
    text, removed = sanitize(SAMPLE_RULES)
    assert "Migration paths" in removed and "Common ngUpgrade gotchas" in removed
    assert any(r.startswith("C-001") for r in removed)
    assert "UpgradeModule" not in text and "downgradeComponent" not in text
    assert "C-009" in text and "Use signal()." in text and "## Anti-patterns" in text
    assert "description:" not in text


@pytest.mark.skipif(not RULES.exists(), reason="rulebook not present")
def test_real_rulebook_sanitized():
    rb = load_rulebook(RULES)
    assert rb.text.rstrip().endswith("does not apply to this engine.")
    assert GREENFIELD_OVERRIDE in rb.text
    for gone in ("Path B: ngUpgrade hybrid", "C-004:", "C-006:", "Common ngUpgrade gotchas"):
        assert gone not in rb.text
    for kept in ("B-001", "A-005", "C-009", "Canonical Angular 18 component"):
        assert kept in rb.text
    assert load_rulebook(RULES).text == rb.text  # byte-stable


# --------------------------------------------------------------------------- #
# Compiler output parsing
# --------------------------------------------------------------------------- #

ESBUILD_OUTPUT = """\
Application bundle generation failed. [2.113 seconds]

✘ [ERROR] TS2339: Property 'lst' does not exist on type 'UserService'. [plugin angular-compiler]

    src/app/users/user-list.component.ts:21:22:
      21 │     this.userService.lst().subscribe();
         ╵                      ~~~

✘ [ERROR] NG8001: 'app-user-crd' is not a known element:
1. If 'app-user-crd' is an Angular component, then verify that it is included in the '@Component.imports' of this component. [plugin angular-compiler]

    src/app/users/user-list.component.html:2:2:
      2 │   <app-user-crd [user]="u" />
        ╵   ~~~~~~~~~~~~~~

✘ [ERROR] TS5023: Unknown compiler option 'foo'. [plugin angular-compiler]
"""

TSC_OUTPUT = """\
src/app/core/user.service.ts(4,10): error TS2305: Module '"./api-url.constant"' has no exported member 'API'.
src/app/core/session.service.ts(12,5): error TS7006: Parameter 'u' implicitly has an 'any' type.
"""


def test_parse_esbuild_diagnostics():
    diags = parse_diagnostics(ESBUILD_OUTPUT)
    assert [(d.code, d.file, d.line) for d in diags] == [
        ("TS2339", "src/app/users/user-list.component.ts", 21),
        ("NG8001", "src/app/users/user-list.component.html", 2),
        ("TS5023", None, None),
    ]
    assert "is not a known element" in diags[1].message


def test_parse_tsc_diagnostics_and_assign():
    diags = parse_diagnostics(TSC_OUTPUT)
    assert [(d.code, d.file, d.line, d.column) for d in diags] == [
        ("TS2305", "src/app/core/user.service.ts", 4, 10),
        ("TS7006", "src/app/core/session.service.ts", 12, 5),
    ]
    by_unit, unowned = assign_to_units(diags, {"src/app/core/user.service.ts": "service:UserService"})
    assert list(by_unit) == ["service:UserService"]
    assert [d.code for d in unowned] == ["TS7006"]


def test_stub_keeps_public_symbol():
    m = analyze(FIXTURE)
    svc = render_stub(m.units["service:UserService"])
    assert "export class UserService" in svc and "[member: string]: any;" in svc
    pipe = render_stub(m.units["filter:capitalize"], "@Pipe({ name: 'capitalize', standalone: true })")
    assert "name: 'capitalize'" in pipe and "export class CapitalizePipe" in pipe
    comp = render_stub(m.units["component:userCard"])
    assert "selector: 'app-user-card'" in comp and "export class UserCardComponent" in comp


# --------------------------------------------------------------------------- #
# Work queue (Copilot-facing state machine), with the build mocked
# --------------------------------------------------------------------------- #


def _artifact(orch: Orchestrator, uid: str, broken: bool = False) -> MigratedArtifact:
    unit = orch.manifest.units[uid]
    name = unit.class_name or "helper"
    code = f"export class {name} {{}}\n" if not broken else f"export class {name} {{ x: number = 'no'; }}\n"
    return MigratedArtifact(
        ts_file_path=unit.target_ts_path,
        ts_code=f"```ts\n{code}```",
        public_interface_summary=f"// import from '{unit.target_ts_path}'\nexport declare class {name} {{}}",
    )


@pytest.fixture
def orch(tmp_path) -> Orchestrator:
    m = analyze(FIXTURE)
    target = tmp_path / "modern-app"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    return Orchestrator.initialize(m, target, RULES, concurrency=2, check="tsc", max_repairs=1)


async def _drain_tier(orch: Orchestrator, broken: set[str] = frozenset()) -> list[str]:
    """Lease and submit every task until the queue asks for a build. Returns unit ids handled."""
    handled = []
    while True:
        task = await orch.next_task()
        if task.kind in (TaskKind.MIGRATE, TaskKind.REPAIR):
            assert task.instructions and task.lease_token
            res = await orch.submit(task.unit_id, task.lease_token, _artifact(orch, task.unit_id, task.unit_id in broken))
            assert res["written"]
            handled.append(task.unit_id)
        else:
            return handled + [task.kind.value]


async def test_queue_runs_tiers_in_order_and_self_heals(orch, monkeypatch):
    builds: list[str] = []

    async def fake_build(workspace: Path, mode: str = "ng") -> BuildResult:
        builds.append(mode)
        bad = []
        for uid, r in orch.state.results.items():
            for f in r.written_files:
                if "'no'" in (workspace / f).read_text():
                    bad.append(f"{f}(1,1): error TS2322: Type 'string' is not assignable to type 'number'.")
        out = "\n".join(bad)
        return BuildResult(ok=not bad, exit_code=1 if bad else 0, command=f"fake {mode}", output=out,
                           diagnostics=parse_diagnostics(out))

    monkeypatch.setattr(worker_mod, "run_build", fake_build)

    # Tier 0: the event bus is generated by the engine; constants + utility come from the agent.
    handled = await _drain_tier(orch)
    assert handled == ["constant:API_URL", "utility:strings", "build"]
    bus = (orch.target / "src/app/core/event-bus.service.ts").read_text()
    assert "'session:changed'" in bus or '"session:changed"' in bus
    assert (await orch.build())["ok"] is True

    # Fences are stripped before writing.
    assert (orch.target / "src/app/core/api-url.constant.ts").read_text().startswith("export class API_URL")

    # Tier 1 with a broken unit: repaired once (max_repairs=1), still broken -> stubbed.
    assert await _drain_tier(orch, broken={"service:UserService"}) == ["service:UserService", "build"]
    first = await orch.build()
    assert first["ok"] is False and first["repair"] == ["service:UserService"]
    task = await orch.next_task()
    assert task.kind == TaskKind.REPAIR and "TS2322" in task.instructions
    await orch.submit(task.unit_id, task.lease_token, _artifact(orch, task.unit_id, broken=True))
    second = await orch.build()
    assert second["stubbed"] == ["service:UserService"]
    assert orch.state.results["service:UserService"].status == UnitStatus.STUBBED
    assert (orch.target / "MANUAL_REVIEW.md").read_text().count("service:UserService") >= 1
    assert any(p.name == "user.service.ts" for p in (orch.dir / "broken").rglob("*.ts"))
    assert (await orch.build())["ok"] is True  # stub compiles

    # Remaining tiers; tier 3 waves are served in dependency order.
    for _ in range(3):
        handled = await _drain_tier(orch)
        assert handled[-1] == "build"
        assert (await orch.build())["ok"] is True
    assert (await orch.next_task()).kind == TaskKind.DONE
    assert builds[-1] == "ng" and builds[0] == "tsc"  # final tier always uses ng build


async def test_wave_ordering_and_concurrency(orch, monkeypatch):
    async def ok_build(workspace, mode="ng"):
        return BuildResult(ok=True, exit_code=0, command="fake", output="")

    monkeypatch.setattr(worker_mod, "run_build", ok_build)
    for _ in range(3):  # tiers 0-2
        await _drain_tier(orch)
        await orch.build()

    # Tier 3 wave 0 has only the pipe; the next wave must wait for it.
    t1 = await orch.next_task()
    assert t1.unit_id == "filter:capitalize"
    t2 = await orch.next_task()
    assert t2.kind == TaskKind.WAIT
    await orch.submit(t1.unit_id, t1.lease_token, _artifact(orch, t1.unit_id))
    t3 = await orch.next_task()
    assert t3.unit_id == "component:userCard"
    # The prompt carries the pipe's interface with a relative import path.
    assert "from `'./capitalize.pipe'`" in t3.instructions
    assert "export declare class CapitalizePipe" in t3.instructions
    # Bad lease tokens are rejected.
    with pytest.raises(ValueError):
        await orch.submit(t3.unit_id, "wrong", _artifact(orch, t3.unit_id))


async def test_prompt_context_is_minimal(orch):
    task = await orch.next_task()  # constant:API_URL
    assert "angular.module('sampleApp').constant" in task.instructions
    assert "UserService" not in task.instructions  # no unrelated source


def test_status_shape(orch):
    st = orch.status()
    assert [t["tier"] for t in st["tiers"]] == [0, 1, 2, 3, 4]
    assert json.dumps(st)


# --------------------------------------------------------------------------- #
# Packaging / launcher
# --------------------------------------------------------------------------- #

from ng_migrator import launcher as launch  # noqa: E402
from ng_migrator.rulebook import default_rules_path  # noqa: E402


def test_default_rules_path_resolves():
    assert default_rules_path().name == "angularjs-to-angular-18.instructions.md"


def test_launcher_from_git_install():
    du = {"url": "https://github.com/acme/angular-migrator",
          "vcs_info": {"vcs": "git", "commit_id": "abc123", "requested_revision": "main"}}
    l = launch.from_direct_url(du)
    assert l.mode == "git"
    assert l.args("mcp") == ["--from", "git+https://github.com/acme/angular-migrator@main", "ng-migrator", "mcp"]
    assert launch.from_direct_url(du, pin=True).args()[1].endswith("@abc123")
    no_rev = {"url": "https://github.com/acme/angular-migrator", "vcs_info": {"vcs": "git", "commit_id": "abc"}}
    assert launch.from_direct_url(no_rev).shell("mcp") == "uvx --from git+https://github.com/acme/angular-migrator ng-migrator mcp"


def test_launcher_pypi_and_local():
    assert launch.from_direct_url(None).shell("mcp") == "uvx ng-migrator mcp"
    editable = {"url": "file:///x", "dir_info": {"editable": True}}
    assert launch.from_direct_url(editable).mode == "local"


def test_parse_hyphenated_ts_code():
    out = (
        "✘ [ERROR] TS-992008: Could not find stylesheet file './content-top.component.scss'. [plugin angular-compiler]\n"
        "\n"
        "    src/app/theme/components/content-top/content-top.component.ts:11:12:\n"
        "      11 │   styleUrl: './content-top.component.scss',\n"
    )
    diags = parse_diagnostics(out)
    assert [(d.code, d.file, d.line) for d in diags] == [
        ("TS-992008", "src/app/theme/components/content-top/content-top.component.ts", 11)
    ]


async def _lease(orch: Orchestrator, uid: str):
    while True:
        task = await orch.next_task()
        assert task.kind in (TaskKind.MIGRATE, TaskKind.REPAIR), task.kind
        if task.unit_id == uid:
            return task
        await orch.submit(task.unit_id, task.lease_token, _artifact(orch, task.unit_id))


async def test_submit_writes_empty_stylesheet_and_requires_template(orch):
    uid = "constant:API_URL"
    unit = orch.manifest.units[uid]
    stem = Path(unit.target_ts_path).name[: -len(".ts")]
    ts = (f"@Component({{ selector: 'x', templateUrl: './{stem}.html', styleUrl: './{stem}.scss' }})\n"
          f"export class {unit.class_name} {{}}\n")
    task = await _lease(orch, uid)
    base = dict(ts_file_path=unit.target_ts_path, ts_code=ts, public_interface_summary="x")
    with pytest.raises(ValueError, match="html_code is empty"):
        await orch.submit(uid, task.lease_token, MigratedArtifact(**base))
    res = await orch.submit(uid, task.lease_token, MigratedArtifact(**base, html_code="<p>hi</p>"))
    scss = unit.target_ts_path[: -len(".ts")] + ".scss"
    assert scss in res["written"] and any("empty stylesheet" in n for n in res["notes"])
    assert (orch.target / scss).read_text().startswith("/*")


NG_NEW_ANGULAR_JSON = {
    "projects": {"demo": {"architect": {
        "build": {"options": {"styles": ["src/styles.scss"]}, "configurations": {
            "production": {"budgets": [{"type": "initial", "maximumError": "1mb"}], "outputHashing": "all"},
            "development": {"optimization": False}}, "defaultConfiguration": "production"},
        "serve": {"configurations": {"production": {"buildTarget": "demo:build:production"},
                                     "development": {"buildTarget": "demo:build:development"}},
                  "defaultConfiguration": "development"}}}}}


def test_scaffold_writes_an_environment_per_build_configuration(tmp_path, monkeypatch):
    import json as _json
    from ng_migrator.scaffolder import APP_CONFIG_TS, Scaffolder

    monkeypatch.setenv("NG_MIGRATOR_API_BACKEND", "https://legacy.example:8443")
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "angular.json").write_text(_json.dumps(NG_NEW_ANGULAR_JSON))
    (tmp_path / "README.md").write_text("# Demo\n")
    Scaffolder(tmp_path, log=lambda _m: None).write_engine_files()

    envs = sorted(p.name for p in (tmp_path / "src" / "environments").iterdir())
    assert envs == ["environment.development.ts", "environment.test.ts", "environment.ts", "environment.uat.ts"]
    assert "name: 'uat'" in (tmp_path / "src/environments/environment.uat.ts").read_text()
    assert "apiBaseUrlInterceptor" in APP_CONFIG_TS and "withInterceptors([apiBaseUrlInterceptor])" in (
        tmp_path / "src/app/app.config.ts").read_text()
    assert "export const apiBaseUrlInterceptor" in (tmp_path / "src/app/core/api-base-url.interceptor.ts").read_text()
    assert _json.loads((tmp_path / "proxy.conf.json").read_text())["/api"]["target"] == "https://legacy.example:8443"

    arch = _json.loads((tmp_path / "angular.json").read_text())["projects"]["demo"]["architect"]
    confs = arch["build"]["configurations"]
    swap = lambda env: confs[env]["fileReplacements"][-1]  # noqa: E731
    assert swap("development") == {"replace": "src/environments/environment.ts",
                                   "with": "src/environments/environment.development.ts"}
    assert swap("uat")["with"] == "src/environments/environment.uat.ts"
    assert confs["test"]["outputHashing"] == "all" and confs["development"]["optimization"] is False
    assert "fileReplacements" not in confs["production"]
    serve = arch["serve"]["configurations"]
    assert serve["uat"] == {"buildTarget": "demo:build:uat"}
    assert serve["development"]["proxyConfig"] == "proxy.conf.json"
    assert "## Environments and backend API" in (tmp_path / "README.md").read_text()

    # A second run keeps the URLs people set and does not duplicate anything.
    env = tmp_path / "src/environments/environment.test.ts"
    env.write_text(env.read_text().replace("apiBaseUrl: ''", "apiBaseUrl: 'https://api.test.example'"))
    Scaffolder(tmp_path, log=lambda _m: None).write_environments()
    assert "https://api.test.example" in env.read_text()
    again = _json.loads((tmp_path / "angular.json").read_text())["projects"]["demo"]["architect"]
    assert len(again["build"]["configurations"]["uat"]["fileReplacements"]) == 1
    assert (tmp_path / "README.md").read_text().count("## Environments and backend API") == 1
