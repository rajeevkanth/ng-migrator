"""Coverage (page units, includes, resume) and the runtime check (routes in headless Chrome)."""

import asyncio
import base64
import json
from pathlib import Path

import pytest

from ng_migrator import smoke
from ng_migrator.analyzer import analyze
from ng_migrator.compiler_loop import incomplete_routes
from ng_migrator.models import MigratedArtifact, UnitKind, UnitStatus
from ng_migrator.smoke import RouteCheck, RouteResult, SourceMaps, route_checks
from ng_migrator.worker import Orchestrator, TaskKind

RULES = Path(__file__).resolve().parents[1] / "rules" / "angularjs-to-angular-18.instructions.md"

APP_JS = """
angular.module('demo', ['ui.router'])
  .config(['$stateProvider', function ($stateProvider) {
    $stateProvider
      .state('pages', { url: '/pages', abstract: true, template: '<div ui-view></div>' })
      .state('pages.home', { url: '/home', templateUrl: 'app/home/home.html' })
      .state('pages.users', { url: '/users', templateUrl: 'app/users/users.html', controller: 'UsersCtrl' });
  }])
  .component('userBadge', { templateUrl: 'app/badge/badge.html', bindings: { name: '<' } })
  .controller('UsersCtrl', ['$scope', function ($scope) { $scope.users = []; }]);
"""


def _app(root: Path, with_home: bool = True) -> Path:
    files = {
        "app/app.js": APP_JS if with_home else APP_JS.replace(
            ".state('pages.home', { url: '/home', templateUrl: 'app/home/home.html' })\n      ", ""),
        "app/home/home.html": "<h1>Home</h1>\n<user-badge name=\"'x'\"></user-badge>\n<div ng-include=\"'app/home/part.html'\"></div>\n",
        "app/home/part.html": "<p>partial</p>\n",
        "app/users/users.html": "<ul><li ng-repeat=\"u in users\">{{u}}</li></ul>\n",
        "app/badge/badge.html": "<span>{{$ctrl.name}}</span>\n",
        "index.html": "<html ng-app=\"demo\"><body><div ui-view></div></body></html>\n",
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


# --------------------------------------------------------------------------- #
# Coverage
# --------------------------------------------------------------------------- #


def test_template_only_route_gets_a_page_unit(tmp_path):
    m = analyze(_app(tmp_path / "src"))
    page = m.units["page:pagesHomePage"]
    assert page.kind == UnitKind.PAGE and page.tier == 3
    assert page.template_files == ["app/home/home.html", "app/home/part.html"]  # the ng-include partial joins it
    assert page.target_ts_path == "src/app/home/pages-home-page.component.ts"
    assert page.class_name == "PagesHomePageComponent" and page.selector == "app-pages-home-page"
    assert "component:userBadge" in page.internal_deps
    routing = m.units["routing:AppRoutes"]
    home = next(r for r in routing.routes if r.state_name == "pages.home")
    assert home.page_unit == page.id and page.id in routing.internal_deps
    users = next(r for r in routing.routes if r.state_name == "pages.users")
    assert users.page_unit is None and users.controller == "UsersCtrl"  # controller routes are unchanged
    assert not [w for w in m.warnings if "without a controller" in w]


def test_route_checks_join_ui_router_urls(tmp_path):
    m = analyze(_app(tmp_path / "src"))
    checks = {c.path: c for c in route_checks(m)}
    assert set(checks) == {"/pages/home", "/pages/users"}  # the abstract parent is not loaded itself
    assert checks["/pages/home"].selector == "app-pages-home-page"
    assert checks["/pages/users"].unit_id == "controller:UsersCtrl"


def _artifact(orch: Orchestrator, uid: str) -> MigratedArtifact:
    u = orch.manifest.units[uid]
    name = u.class_name or "x"
    ts = f"export class {name} {{}}\n" if u.kind != UnitKind.ROUTING else (
        "import { Routes } from '@angular/router';\nexport const routes: Routes = [{ path: '', redirectTo: 'x', pathMatch: 'full' }];\n")
    return MigratedArtifact(ts_file_path=u.target_ts_path, ts_code=ts, public_interface_summary="x")


async def _finish(orch: Orchestrator) -> None:
    async def fake_build(workspace, mode="ng"):
        from ng_migrator.models import BuildResult
        return BuildResult(ok=True, exit_code=0, command="fake", output="")

    import ng_migrator.worker as worker_mod
    original = worker_mod.run_build
    worker_mod.run_build = fake_build
    try:
        for _ in range(200):
            task = await orch.next_task()
            if task.kind in (TaskKind.MIGRATE, TaskKind.REPAIR):
                await orch.submit(task.unit_id, task.lease_token, _artifact(orch, task.unit_id))
            elif task.kind == TaskKind.BUILD:
                assert (await orch.build())["ok"]
            elif task.kind == TaskKind.DONE:
                return
        raise AssertionError("queue did not finish")
    finally:
        worker_mod.run_build = original


def test_resume_queues_new_and_changed_units_only(tmp_path):
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    before = analyze(_app(tmp_path / "old", with_home=False))
    orch = Orchestrator.initialize(before, target, RULES, runtime_check=False)
    asyncio.run(_finish(orch))
    assert orch.state.finished

    after = analyze(_app(tmp_path / "old", with_home=True))  # same source root, now with the page route
    orch = Orchestrator.initialize(after, target, RULES, runtime_check=False)
    res = orch.state.results
    assert res["page:pagesHomePage"].status == UnitStatus.PENDING
    assert res["routing:AppRoutes"].status == UnitStatus.PENDING  # its routes and deps changed
    assert res["controller:UsersCtrl"].status == UnitStatus.PASSED  # untouched
    assert res["component:userBadge"].status == UnitStatus.PASSED
    assert not orch.state.finished and 3 not in orch.state.completed_tiers and 0 in orch.state.completed_tiers
    assert orch.state.build_history[-1].startswith("resume: 2 new or changed unit(s)")

    # Resuming again with the same analysis changes nothing.
    orch = Orchestrator.initialize(after, target, RULES, runtime_check=False)
    assert not orch.state.build_history[-1].startswith("resume: ") or orch.state.build_history.count(
        orch.state.build_history[-1]) == 1


# --------------------------------------------------------------------------- #
# Submit-time checks
# --------------------------------------------------------------------------- #


def test_incomplete_routes():
    ts = """
    export const routes: Routes = [
      { path: '', redirectTo: '/dashboard', pathMatch: 'full' },
      { path: 'charts', title: 'Charts', data: { sidebarMeta: { order: 1 } }, children: [
          { path: 'am', title: 'am', data: { x: { path: 'not-a-route' } } },
          { path: 'js', loadComponent: () => import('./js').then((m) => m.Js) },
      ] },
      // { path: 'commented', title: 'x' },
      { path: 'dashboard', title: 'Dashboard, with { braces }' },
      { path: '**', redirectTo: '/dashboard' },
    ];
    """
    assert incomplete_routes(ts) == ["am", "dashboard"]


def test_submit_rejects_nullish_track(tmp_path):
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(analyze(_app(tmp_path / "src")), target, RULES)

    async def go():
        while True:
            task = await orch.next_task()
            assert task.kind == TaskKind.MIGRATE
            if task.unit_id == "component:userBadge":
                break
            await orch.submit(task.unit_id, task.lease_token, _artifact(orch, task.unit_id))
        bad = MigratedArtifact(
            ts_file_path="", ts_code="export class UserBadgeComponent {}\n", public_interface_summary="x",
            html_code="@for (u of users; track u.id ?? $index) { <b>{{ u }}</b> }",
        )
        with pytest.raises(ValueError, match="tmp_N_N"):
            await orch.submit(task.unit_id, task.lease_token, bad)

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# Runtime check: source maps and error -> unit mapping
# --------------------------------------------------------------------------- #


def _vlq_encode(n: int) -> str:
    chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    v = (-n << 1) | 1 if n < 0 else n << 1
    out = ""
    while True:
        digit = v & 31
        v >>= 5
        out += chars[digit | (32 if v else 0)]
        if not v:
            return out


def test_source_map_lookup(tmp_path):
    # main.js line 1: col 0 -> a.ts:1, col 10 -> b.html:5 ; line 2: col 4 -> a.ts:3
    seg = lambda *v: "".join(_vlq_encode(x) for x in v)  # noqa: E731
    mappings = seg(0, 0, 0, 0) + "," + seg(10, 1, 4, 0) + ";" + seg(4, -1, -2, 0)
    (tmp_path / "main.js.map").write_text(json.dumps(
        {"version": 3, "sources": ["src/app/a.ts", "src/app/b.html"], "mappings": mappings}))
    sm = SourceMaps(tmp_path)
    assert sm.lookup("main.js", 1, 5) == ("src/app/a.ts", 1)
    assert sm.lookup("main.js", 1, 12) == ("src/app/b.html", 5)
    assert sm.lookup("main.js", 2, 9) == ("src/app/a.ts", 3)
    err = "ReferenceError: x\n    at f (http://127.0.0.1:1234/main.js:1:12)\n    at g (http://127.0.0.1:1234/main.js:2:9)"
    assert sm.frames(err) == [("src/app/b.html", 5), ("src/app/a.ts", 3)]


def test_runtime_diagnostics_map_to_units(tmp_path):
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(analyze(_app(tmp_path / "src")), target, RULES)
    for uid in ("page:pagesHomePage", "controller:UsersCtrl", "routing:AppRoutes", "app_root:AppComponent"):
        orch.state.results[uid].written_files = [orch.manifest.units[uid].target_ts_path]
    home = RouteCheck("/pages/home", "page:pagesHomePage", "app-pages-home-page")
    users = RouteCheck("/pages/users", "controller:UsersCtrl", "app-users")
    results = [
        RouteResult(home, errors=["ERROR RuntimeError: NG04014: Invalid configuration of route 'x'",
                                  "ERROR TypeError: shell broke"], rendered=False),
        RouteResult(users, errors=["ERROR TypeError: shell broke",
                                   "ERROR NullInjectorError: R3InjectorError(Environment Injector)[_ToastrService]",
                                   "Error: UsersComponent exploded"], missing_resources=["http://h/assets/a.png"]),
    ]
    by_file = {}
    for d in orch._runtime_diagnostics(results):
        by_file.setdefault(d.file, []).append(d.message)
    routes, root = "src/app/app.routes.ts", "src/app/app.component.ts"
    users_ts = orch.manifest.units["controller:UsersCtrl"].target_ts_path
    assert any("NG04014" in m for m in by_file[routes])
    assert any("did not render <app-pages-home-page>" in m for m in by_file[routes])
    assert any("shell broke" in m and "every route" in m for m in by_file[root])
    assert any("NullInjectorError" in m and "app.config.ts" in m for m in by_file[root])
    assert any("UsersComponent exploded" in m for m in by_file[users_ts])
    assert any("404" in m for m in by_file[None])


# --------------------------------------------------------------------------- #
# Runtime check end to end (needs a local Chrome / Chromium / Edge)
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(smoke.find_chrome() is None, reason="no Chrome/Chromium/Edge installed")
def test_run_smoke_in_headless_chrome(tmp_path):
    m = analyze(_app(tmp_path / "src"))
    ws = tmp_path / "ng"
    out = ws / "dist" / "demo" / "browser"
    out.mkdir(parents=True)
    (ws / "angular.json").write_text(json.dumps(
        {"projects": {"demo": {"architect": {"build": {"options": {"outputPath": "dist/demo"}}}}}}))
    (out / "index.html").write_text("""<!doctype html><html><body><script>
      setTimeout(() => {
        if (location.pathname === '/pages/home') {
          document.body.innerHTML = '<app-pages-home-page><h1>Home</h1></app-pages-home-page>';
          console.error('ERROR Error: boom on home');
        } else {
          document.body.innerHTML = '<app-users></app-users>';
        }
      }, 300);
    </script></body></html>""")
    results, note = asyncio.run(smoke.run_smoke(ws, m))
    assert results is not None, note
    by_path = {r.route.path: r for r in results}
    home, users = by_path["/pages/home"], by_path["/pages/users"]
    assert home.rendered and not home.empty and any("boom on home" in e for e in home.errors)
    assert users.rendered and users.empty and not users.errors
    assert note == "runtime check: 0/2 route(s) clean"


def test_controller_shared_by_two_route_templates(tmp_path):
    root = tmp_path / "src"
    (root / "app").mkdir(parents=True)
    (root / "app" / "app.js").write_text("""
angular.module('demo', ['ui.router'])
  .config(['$stateProvider', function ($stateProvider) {
    $stateProvider
      .state('alerts', { url: '/alerts', templateUrl: 'app/alerts.html', controller: 'AlertsCtrl' })
      .state('panels', { url: '/panels', templateUrl: 'app/panels.html', controller: 'AlertsCtrl' });
  }])
  .controller('AlertsCtrl', ['$scope', function ($scope) { $scope.n = 1; }]);
""")
    (root / "app" / "alerts.html").write_text("<p>{{n}} alerts</p>\n")
    (root / "app" / "panels.html").write_text("<section>panels {{n}}</section>\n")
    m = analyze(root)
    assert m.units["controller:AlertsCtrl"].template_files == ["app/alerts.html"]
    page = m.units["page:panelsPage"]
    assert page.template_files == ["app/panels.html"] and page.spans  # carries the controller's code
    routes = {r.state_name: r for r in m.units["routing:AppRoutes"].routes}
    assert routes["panels"].page_unit == page.id and routes["alerts"].page_unit is None
    assert {c.path: c.unit_id for c in route_checks(m)} == {"/alerts": "controller:AlertsCtrl", "/panels": page.id}


def test_start_migration_tool_runs_setup_in_background(tmp_path, monkeypatch):
    from ng_migrator import mcp_server
    from ng_migrator.scaffolder import ScaffoldReport, Scaffolder

    def fake_scaffold(self, manifest):
        (self.target / "src" / "app").mkdir(parents=True, exist_ok=True)
        (self.target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
        self.log("scaffolded (fake)")
        return ScaffoldReport()

    monkeypatch.setattr(Scaffolder, "scaffold", fake_scaffold)
    monkeypatch.setattr(mcp_server, "SETUP_POLL_S", 5)
    src, target = _app(tmp_path / "src"), tmp_path / "ng"

    async def go():
        assert json.loads(await mcp_server.setup_status(str(target)))["state"] == "not_started"
        started = json.loads(mcp_server.start_migration(str(src), str(target)))
        assert started["ok"] and started["state"] in ("running", "ready")
        for _ in range(20):
            report = json.loads(await mcp_server.setup_status(str(target)))
            if report["state"] != "running":
                break
        assert report["state"] == "ready", report
        assert report["summary"]["units"] >= 5 and any("scaffolded (fake)" in line for line in report["log_tail"])
        task = json.loads(await mcp_server.next_task(str(target)))
        assert task["kind"] == "migrate"

    monkeypatch.setattr("ng_migrator.doctor.npm_checks", lambda: [])
    asyncio.run(go())


def test_start_migration_reports_failure(tmp_path, monkeypatch):
    from ng_migrator import doctor, mcp_server

    monkeypatch.setattr(mcp_server, "SETUP_POLL_S", 5)
    monkeypatch.setattr(doctor, "npm_checks", lambda: [doctor.Check("Node.js", False, "v16.0.0 (needs >= 18.19.0)", "Upgrade")])

    async def go():
        mcp_server.start_migration(str(_app(tmp_path / "src")), str(tmp_path / "ng2"))
        for _ in range(20):
            report = json.loads(await mcp_server.setup_status(str(tmp_path / "ng2")))
            if report["state"] != "running":
                break
        assert report["state"] == "failed" and "Node.js: v16.0.0" in report["error"]

    asyncio.run(go())


def _include_app(root: Path) -> Path:
    (root / "app" / "w").mkdir(parents=True)
    (root / "app" / "app.js").write_text("""
angular.module('demo', ['ui.router'])
  .config(['$stateProvider', function ($stateProvider) {
    $stateProvider.state('icons', { url: '/icons', templateUrl: 'app/icons.html' });
  }])
  .directive('includeWithScope', function () {
    return { restrict: 'AE', templateUrl: function (ele, attrs) { return attrs.includeWithScope; } };
  })
  .directive('badge', function () { return { restrict: 'E', template: '<b>badge</b>' }; });
""")
    (root / "app" / "icons.html").write_text('<div include-with-scope="app/w/kameleon.html"></div>\n')
    (root / "app" / "w" / "kameleon.html").write_text("<badge></badge><i>k</i>\n")
    return root


def test_include_loader_directive_is_engine_handled(tmp_path):
    m = analyze(_include_app(tmp_path / "src"))
    loader = m.units["directive:includeWithScope"]
    assert loader.inlined and "include-with-scope" in loader.inlined
    page = m.units["page:iconsPage"]
    assert page.template_files == ["app/icons.html", "app/w/kameleon.html"]
    assert "directive:includeWithScope" not in page.internal_deps
    assert "directive:badge" in page.internal_deps  # used inside the inlined partial

    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(m, target, RULES)

    async def go():
        leased = []
        while True:
            task = await orch.next_task()
            if task.kind != TaskKind.MIGRATE:
                break
            leased.append(task.unit_id)
            if task.unit_id == "page:iconsPage":
                assert "paste its migrated markup" in task.instructions and "`include-with-scope`" in task.instructions
            await orch.submit(task.unit_id, task.lease_token, _artifact(orch, task.unit_id))
        assert "directive:includeWithScope" not in leased
        assert orch.state.results["directive:includeWithScope"].status == UnitStatus.PASSED

    asyncio.run(go())


def test_repeatedly_released_task_is_stubbed(tmp_path):
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(analyze(_app(tmp_path / "src")), target, RULES)

    async def go():
        uid = None
        for i in range(3):
            task = await orch.next_task()
            assert task.kind == TaskKind.MIGRATE
            uid = uid or task.unit_id
            assert task.unit_id == uid  # the same task comes back after a release
            msg = await orch.release(uid, task.lease_token, "cannot do this")
        assert "replaced with a compiling stub" in msg
        assert orch.state.results[uid].status == UnitStatus.STUBBED
        assert uid in (target / "MANUAL_REVIEW.md").read_text()
        assert (await orch.next_task()).unit_id != uid  # the queue moves on

    asyncio.run(go())


def _gaps_app(root: Path) -> Path:
    """The context gaps that made Copilot give tasks back on blur-admin."""
    for d in ("tables", "mail", "modals", "charts/bar", "wizard"):
        (root / "app" / d).mkdir(parents=True, exist_ok=True)
    (root / "app" / "app.js").write_text("""
angular.module('demo', ['ui.router', 'ui.bootstrap'])
  .config(['$stateProvider', function ($stateProvider) {
    $stateProvider
      .state('tables', { url: '/tables', abstract: true, template: '<ui-view></ui-view>', controller: 'TablesPageCtrl' })
      .state('tables.basic', { url: '/basic', templateUrl: 'app/tables/basic.html' })
      .state('modals', { url: '/modals', templateUrl: 'app/modals/modals.html', controller: 'ModalsPageCtrl' })
      .state('charts', { url: '/charts', templateUrl: 'app/charts/charts.html' })
      .state('wizard', { url: '/wizard', templateUrl: 'app/wizard/wizard.html' });
  }])
  .controller('TablesPageCtrl', ['$scope', function ($scope) { $scope.rows = [1, 2]; }])
  .service('composeModal', ['$uibModal', function ($uibModal) {
    this.open = function () {
      return $uibModal.open({ templateUrl: 'app/mail/compose.html', controller: 'composeBoxCtrl', controllerAs: 'box' });
    };
  }])
  .controller('composeBoxCtrl', function () { this.subject = ''; })
  .controller('ModalsPageCtrl', ['$scope', '$uibModal', function ($scope, $uibModal) {
    $scope.open = function (page) { $uibModal.open({ templateUrl: page }); };
  }])
  .controller('BarChartCtrl', ['$scope', function ($scope) { $scope.bars = []; }])
  .directive('baWizard', function () {
    return { restrict: 'E', transclude: true, templateUrl: 'app/wizard/ba-wizard.html',
             controller: function () { this.addTab = function (t) {}; } };
  })
  .directive('baWizardStep', function () {
    return { restrict: 'E', require: '^baWizard', link: function (s, e, a, wizard) { wizard.addTab(s); } };
  })
  .directive('panel', function () {
    return { restrict: 'A', template: function () { return '<div zoom-in>x</div>'; } };
  })
  .directive('zoomIn', function () { return { restrict: 'A', link: function () {} }; })
  .directive('neverUsed', function () { return { restrict: 'E', template: '<p>unused</p>' }; });
""")
    (root / "app" / "tables" / "basic.html").write_text('<table><tr ng-repeat="r in rows"><td>{{r}}</td></tr></table>\n')
    (root / "app" / "mail" / "compose.html").write_text('<input ng-model="box.subject">\n')
    (root / "app" / "modals" / "modals.html").write_text(
        """<button ng-click="open('app/modals/basicModal.html')">Open</button>\n"""
        """<div ng-include="'app/charts/bar/bar.html'"></div>\n""")
    (root / "app" / "modals" / "basicModal.html").write_text('<div class="modal-body">Hi</div>\n')
    (root / "app" / "charts" / "charts.html").write_text(
        """<div panel><div ng-include="'app/charts/bar/bar.html'"></div></div>\n""")
    (root / "app" / "charts" / "bar" / "bar.html").write_text('<div ng-controller="BarChartCtrl"></div>\n')
    (root / "app" / "wizard" / "wizard.html").write_text('<ba-wizard><ba-wizard-step>1</ba-wizard-step></ba-wizard>\n')
    (root / "app" / "wizard" / "ba-wizard.html").write_text('<div ng-transclude></div>\n')
    return root


def test_analyzer_gives_units_the_context_they_need(tmp_path):
    m = analyze(_gaps_app(tmp_path / "src"))
    u = m.units
    # Abstract parent state with a controller: its code goes to the child page, the parent renders children.
    page = u["page:tablesBasicPage"]
    assert any(sp.file == "app/app.js" for sp in page.spans) and "$scope" in page.di_tokens
    assert u["controller:TablesPageCtrl"].inlined
    tables = next(r for r in u["routing:AppRoutes"].routes if r.state_name == "tables")
    assert tables.controller is None
    # A dialog opened by a service is migrated with that service.
    assert u["service:composeModal"].template_files == ["app/mail/compose.html"]
    assert u["controller:composeBoxCtrl"].inlined and not u["controller:composeBoxCtrl"].template_files
    # A dialog template chosen in the view joins the opener's templates.
    assert "app/modals/basicModal.html" in u["controller:ModalsPageCtrl"].template_files
    # A partial owned by another unit becomes a dependency on that unit.
    assert u["page:chartsPage"].included_units == {"app/charts/bar/bar.html": "controller:BarChartCtrl"}
    assert "controller:BarChartCtrl" in u["page:chartsPage"].internal_deps
    assert "controller:BarChartCtrl" in u["controller:ModalsPageCtrl"].internal_deps
    # require: '^baWizard'
    assert u["directive:baWizardStep"].requires == ["directive:baWizard"]
    assert "directive:baWizard" in u["directive:baWizardStep"].internal_deps
    # Unused directives get no task; markup built in JavaScript counts as a use.
    assert u["directive:neverUsed"].inlined
    assert not u["directive:zoomIn"].inlined and not u["directive:panel"].inlined


def test_prompts_carry_partials_require_contracts_and_state_paths(tmp_path):
    m = analyze(_gaps_app(tmp_path / "src"))
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(m, target, RULES)
    parent = orch.render_migrate_prompt(m.units["directive:baWizard"])
    assert "## Units that require this one" in parent and "wizard.addTab(s)" in parent
    child = orch.render_migrate_prompt(m.units["directive:baWizardStep"])
    assert "## Ancestor directives" in child and "inject(" in child
    charts = orch.render_migrate_prompt(m.units["page:chartsPage"])
    bar = m.units["controller:BarChartCtrl"]
    assert "## Partials rendered by other units" in charts and f"<{bar.selector}>" in charts
    modals = orch.render_migrate_prompt(m.units["controller:ModalsPageCtrl"])
    assert "ng-template" in modals  # dialog template guidance
    assert "## Legacy states" not in charts
    (tmp_path / "src" / "app" / "tables" / "basic.html").write_text('<a ui-sref="modals">m</a>\n')
    assert "| `modals` | `/modals` |" in orch.render_migrate_prompt(m.units["page:tablesBasicPage"])


def test_stale_leases_are_reclaimed(tmp_path):
    src = _app(tmp_path / "src")
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(analyze(src), target, RULES, concurrency=1)

    async def go():
        first = await orch.next_task()
        assert first.kind == TaskKind.MIGRATE
        wait = await orch.next_task()
        assert wait.kind == TaskKind.WAIT and first.unit_id in wait.message and "reclaim_tasks" in wait.message
        msg = await orch.reclaim()
        assert first.unit_id in msg
        again = await orch.next_task()
        assert again.unit_id == first.unit_id
        assert "No active lease" in await orch.release(first.unit_id, first.lease_token)
        return again

    held = asyncio.run(go())
    # A new start (resume) also frees leases taken by an earlier chat.
    orch2 = Orchestrator.initialize(analyze(src), target, RULES, concurrency=1)
    assert orch2.state.results[held.unit_id].status == UnitStatus.PENDING


def test_released_stubs_get_another_try_on_resume(tmp_path):
    src = _app(tmp_path / "src")
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(analyze(src), target, RULES)

    async def go():
        for _ in range(3):
            task = await orch.next_task()
            await orch.release(task.unit_id, task.lease_token, "missing context")
        return task.unit_id

    uid = asyncio.run(go())
    assert orch.state.results[uid].status == UnitStatus.STUBBED
    orch2 = Orchestrator.initialize(analyze(src), target, RULES)
    r = orch2.state.results[uid]
    assert r.status == UnitStatus.PENDING and r.releases == 0


def _panel_app(root: Path, wrapper: bool = True) -> Path:
    (root / "app").mkdir(parents=True)
    panel = ("restrict: 'A', transclude: true, template: function (el, attrs) {"
             " return '<div class=\"panel-heading\">' + attrs.baPanelTitle + '</div><div class=\"panel-body\" ng-transclude></div>'; }"
             if wrapper else "restrict: 'A', link: function (s, el) { el.addClass('panel'); }")
    (root / "app" / "app.js").write_text(f"""
angular.module('demo', ['ui.router'])
  .config(['$stateProvider', function ($stateProvider) {{
    $stateProvider.state('dash', {{ url: '/dash', templateUrl: 'app/dash.html' }});
  }}])
  .directive('baPanel', function () {{ return {{ {panel} }}; }})
  .directive('pieChart', function () {{ return {{ restrict: 'E', template: function () {{ return '<canvas></canvas>'; }} }}; }});
""")
    (root / "app" / "dash.html").write_text(
        '<div class="col-lg-6" ba-panel ba-panel-title="Revenue" ba-panel-class="medium-panel"><pie-chart></pie-chart></div>\n')
    return root


def test_wrapping_attribute_directive_becomes_attribute_component(tmp_path):
    m = analyze(_panel_app(tmp_path / "src"))
    panel, pie = m.units["directive:baPanel"], m.units["directive:pieChart"]
    assert panel.attribute_component and panel.selector == "[appBaPanel]" and panel.target_ts_path.endswith(".component.ts")
    assert pie.has_view and not pie.attribute_component and pie.selector == "app-pie-chart"  # template function
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(m, target, RULES)
    own = orch.render_migrate_prompt(panel)
    assert "attribute selector `[appBaPanel]`" in own and "<ng-content>" in own and "never set `class`" in own
    user = orch.render_migrate_prompt(m.units["page:dashPage"])
    assert "keeping that element's classes" in user and "never a second `class`" in user


def test_submit_rejects_duplicate_attributes(tmp_path):
    from ng_migrator.compiler_loop import duplicate_attributes
    assert duplicate_attributes('<div class="col-lg-6" appBaPanel class="medium-panel"></div>') == ["<div> class"]
    assert duplicate_attributes('<div class="a" [class.b]="x" (click)="f(\'>\')" title="a>b"></div><!-- <p a a> -->') == []
    m = analyze(_panel_app(tmp_path / "src"))
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(m, target, RULES)

    async def go():
        for _ in range(10):
            task = await orch.next_task()
            if task.unit_id == "page:dashPage":
                break
            await orch.submit(task.unit_id, task.lease_token, _artifact(orch, task.unit_id))
        u = m.units["page:dashPage"]
        bad = MigratedArtifact(ts_file_path=u.target_ts_path, ts_code=f"export class {u.class_name} {{}}\n",
                               html_code='<div class="col-lg-6" appBaPanel class="medium-panel"></div>',
                               public_interface_summary="x")
        with pytest.raises(ValueError, match="repeats an attribute"):
            await orch.submit(task.unit_id, task.lease_token, bad)

    asyncio.run(go())


def test_resume_reopens_users_of_a_reshaped_dependency(tmp_path):
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(analyze(_panel_app(tmp_path / "old", wrapper=False)), target, RULES, runtime_check=False,
                                   parity_check=False)
    asyncio.run(_finish(orch))
    assert orch.state.results["page:dashPage"].status == UnitStatus.PASSED
    again = Orchestrator.initialize(analyze(_panel_app(tmp_path / "new", wrapper=True)), target, RULES,
                                    runtime_check=False, parity_check=False)
    res = again.state.results
    assert res["directive:baPanel"].status == UnitStatus.PENDING
    assert res["page:dashPage"].status == UnitStatus.PENDING  # it uses the panel, whose shape changed


async def test_run_build_runs_in_the_background_and_is_polled(tmp_path, monkeypatch):
    from ng_migrator import mcp_server

    src = _gaps_app(tmp_path / "src")
    m = analyze(src)
    target = tmp_path / "out"
    Orchestrator.initialize(m, target, RULES)
    gate = asyncio.Event()

    async def slow_build(self):
        self.progress = "tier 4: parity check"
        await gate.wait()
        return {"ok": True, "tier": 4}

    monkeypatch.setattr(Orchestrator, "build", slow_build)
    monkeypatch.setattr(mcp_server, "BUILD_POLL_S", 0.2)
    first = json.loads(await mcp_server.run_build(str(target)))
    assert first["state"] == "running" and first["step"] == "tier 4: parity check"
    waiting = json.loads(await mcp_server.next_task(str(target)))
    assert waiting["kind"] == "wait" and "run_build" in waiting["message"]
    again = json.loads(await mcp_server.run_build(str(target)))  # resumes waiting on the same build
    assert again["state"] == "running" and len(mcp_server._builds) == 1
    gate.set()
    assert json.loads(await mcp_server.run_build(str(target))) == {"ok": True, "tier": 4}
    assert not mcp_server._builds


async def test_agent_can_reopen_a_submitted_unit(tmp_path):
    from ng_migrator.worker import MAX_REOPENS

    m = analyze(_gaps_app(tmp_path / "src"))
    orch = Orchestrator.initialize(m, tmp_path / "out", RULES)
    task = await orch.next_task()
    uid = task.unit_id
    await orch.submit(uid, task.lease_token, _artifact(orch, uid))
    with pytest.raises(ValueError, match="reopen_unit"):
        await orch.submit(uid, task.lease_token, _artifact(orch, uid))
    assert "reopened (1/" in await orch.reopen(uid, "the error page ignores HTTP 404 details")
    assert orch.state.results[uid].status == UnitStatus.NEEDS_REPAIR
    again = await orch.next_task()
    assert again.unit_id == uid and again.kind == TaskKind.REPAIR
    assert "a defect reported during the migration" in again.instructions
    assert "ignores HTTP 404 details" in again.instructions
    assert "is leased" in await orch.reopen(uid, "x")  # the repair task is out: submit with its lease
    orch.state.results[uid].reopens = MAX_REOPENS
    orch.state.results[uid].status = UnitStatus.GENERATED
    assert "not reopened again" in await orch.reopen(uid, "again")


async def test_tools_on_an_empty_target_say_start_migration(tmp_path):
    from ng_migrator import mcp_server

    t = str(tmp_path / "empty")
    for answer in (mcp_server.status(t), await mcp_server.next_task(t), await mcp_server.run_build(t),
                   await mcp_server.reopen_unit(t, "component:x", "why")):
        j = json.loads(answer)
        assert j["state"] == "not_started" and "start_migration" in j["next"]


def test_submit_strips_legacy_stylesheet_links(tmp_path):
    from ng_migrator.legacy_assets import LegacyAssets

    m = analyze(_app(tmp_path / "src"))
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    LegacyAssets(linked_css=["src/legacy-theme/linked/Css/bootstrapcustom.css"]).save(target)
    orch = Orchestrator.initialize(m, target, RULES)
    assert "`bootstrapcustom.css`" in orch.render_migrate_prompt(m.units["component:userBadge"])

    async def go():
        for _ in range(20):
            task = await orch.next_task()
            if task.unit_id == "component:userBadge":
                break
            await orch.submit(task.unit_id, task.lease_token, _artifact(orch, task.unit_id))
        u = m.units["component:userBadge"]
        name = Path(u.target_ts_path).name.replace(".ts", "")

        def art(html: str = "", ts_extra: str = "") -> MigratedArtifact:
            return MigratedArtifact(
                ts_file_path=u.target_ts_path, public_interface_summary="x", html_code=html,
                ts_code=f"@Component({{templateUrl: './{name}.html'{ts_extra}}})\nexport class {u.class_name} {{}}\n")

        with pytest.raises(ValueError, match="TS-992008"):
            await orch.submit(task.unit_id, task.lease_token, art('<link rel="stylesheet" href="../Css/other.css"><b>x</b>'))
        with pytest.raises(ValueError, match="styleUrl `../Css/bootstrapcustom.css` names no file"):
            await orch.submit(task.unit_id, task.lease_token,
                              art("<b>x</b>", ", styleUrls: ['../Css/bootstrapcustom.css']"))
        res = await orch.submit(task.unit_id, task.lease_token,
                                art('<link href="../css/BootstrapCustom.css" rel="stylesheet" />\n<b>x</b>\n'))
        assert any("loaded globally" in n for n in res["notes"])
        assert (target / u.target_ts_path.replace(".ts", ".html")).read_text() == "<b>x</b>\n"

    asyncio.run(go())


def test_app_root_must_keep_the_api_interceptor(tmp_path):
    from ng_migrator.models import GeneratedFile
    from ng_migrator.scaffolder import APP_CONFIG_TS

    m = analyze(_app(tmp_path / "src"))
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text(APP_CONFIG_TS)
    orch = Orchestrator.initialize(m, target, RULES, runtime_check=False, parity_check=False)
    root = m.units["app_root:AppComponent"]
    assert "keep `withInterceptors([apiBaseUrlInterceptor])`" in orch.render_migrate_prompt(root)
    sample = analyze(Path(__file__).parent / "fixtures" / "sample_app")
    other = tmp_path / "ng2"
    (other / "src" / "app").mkdir(parents=True)
    (other / "src" / "app" / "app.config.ts").write_text(APP_CONFIG_TS)
    http_prompt = Orchestrator.initialize(sample, other, RULES).render_migrate_prompt(sample.units["service:UserService"])
    assert "never read `environment` for API URLs" in http_prompt  # the $http guidance
    owners = orch._owners()
    dropped = GeneratedFile(path="src/app/app.config.ts", content="export const appConfig = { providers: [] };\n")
    with pytest.raises(ValueError, match="must keep"):
        orch._validate_extra(root, dropped, owners)
    kept = GeneratedFile(path="src/app/app.config.ts", content=APP_CONFIG_TS.replace("];", "  provideX(),\n  ];"))
    assert orch._validate_extra(root, kept, owners) == "src/app/app.config.ts"
    with pytest.raises(ValueError, match="engine-owned"):
        orch._validate_extra(root, GeneratedFile(path="src/environments/environment.ts", content="x"), owners)
