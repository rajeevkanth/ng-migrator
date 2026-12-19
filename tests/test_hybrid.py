"""Hybrid apps: existing Angular services (downgradeInjectable) and the files they import are ported, not invented.
Also: the runtime check survives pages that open dialogs."""

import asyncio
import json
import time
from pathlib import Path

import pytest

from ng_migrator import smoke
from ng_migrator.analyzer import analyze
import ng_migrator.worker as worker_mod
from ng_migrator.models import BuildResult, UnitStatus
from ng_migrator.smoke import RouteCheck
from ng_migrator.worker import Orchestrator, TaskKind

RULES = Path(__file__).resolve().parents[1] / "rules" / "angularjs-to-angular-18.instructions.md"


def _hybrid(root: Path) -> Path:
    files = {
        "package.json": "{}",
        "App/Angular/index.ts": """import * as angular from 'angular';
import { downgradeInjectable } from '@angular/upgrade/static';
import { HomeService } from './Service/home.service';
angular.module('app').factory('homeService', downgradeInjectable(HomeService));
""",
        "App/Angular/Service/home.service.ts": """﻿import { Injectable } from '@angular/core';
import { ApiService } from './Common/api.service';
import { IHome } from './Model/home.model';
@Injectable({ providedIn: 'root' })
export class HomeService {
    constructor(private api: ApiService) { }
    public getHome(id) { return this.api.get<IHome>('../api/Home?id=' + id); }
}
""",
        "App/Angular/Service/Common/api.service.ts": """import { Injectable } from '@angular/core';
import { HttpClient } from '@angular/common/http';
@Injectable({ providedIn: 'root' })
export class ApiService {
    constructor(private http: HttpClient) { }
    get<T>(url) { return this.http.get<T>(url).toPromise(); }
}
""",
        "App/Angular/Service/Model/home.model.ts": "export interface IHome { Name: string; }\nexport enum Kind { A, B }\n",
        "App/Angular1/app.module.ts": """import * as angular from 'angular';
import { homeComponent } from './Home/home.component';
angular.module('app', []).component('home', homeComponent);
""",
        "App/Angular1/Home/home.component.ts": """import { IHome } from '../../Angular/Service/Model/home.model';
class HomeController {
    static $inject = ['homeService'];
    home: IHome;
    constructor(private homeService: any) { }
    $onInit() { this.homeService.getHome(1).then((h: IHome) => this.home = h); }
}
export const homeComponent = { controller: HomeController, template: '<h1>{{$ctrl.home.Name}}</h1>' };
""",
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root / "App" / "Angular1"


def test_downgraded_services_and_their_imports_are_ported(tmp_path):
    m = analyze(_hybrid(tmp_path))
    home = m.units["service:homeService"]
    assert home.ported_from == "../Angular/Service/home.service.ts" and not home.ported_copy
    assert home.class_name == "HomeService"
    assert home.target_ts_path == "src/app/ported/App/Angular/Service/home.service.ts"
    api = m.units["service:apiService"]
    assert api.target_ts_path == "src/app/ported/App/Angular/Service/Common/api.service.ts"
    model = m.units["utility:home.model"]
    assert model.ported_copy and model.target_ts_path == "src/app/ported/App/Angular/Service/Model/home.model.ts"
    # relative imports between ported files keep working: same layout
    assert set(home.internal_deps) == {"service:apiService", "utility:home.model"}
    assert home.tier == 2 and api.tier == 1 and model.tier == 0
    comp = m.units["component:home"]
    assert "service:homeService" in comp.internal_deps and "utility:home.model" in comp.internal_deps
    assert comp.external_deps == []
    assert any("hybrid app: 3 existing Angular file(s)" in w for w in m.warnings)


def test_ported_units_are_copied_or_ported_and_stubs_keep_the_original(tmp_path, monkeypatch):
    async def fake_build(workspace, mode="ng"):
        return BuildResult(ok=True, exit_code=0, command="fake", output="")

    monkeypatch.setattr(worker_mod, "run_build", fake_build)
    m = analyze(_hybrid(tmp_path / "src"))
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(m, target, RULES)

    async def go():
        task = await orch.next_task()  # the types-only model is copied by the engine, no task
        copied = target / "src/app/ported/App/Angular/Service/Model/home.model.ts"
        assert copied.read_text() == "export interface IHome { Name: string; }\nexport enum Kind { A, B }\n"
        assert orch.state.results["utility:home.model"].status == UnitStatus.GENERATED
        assert task.kind == TaskKind.BUILD  # tier 0 held only the copied file
        assert (await orch.build())["ok"]
        task = await orch.next_task()
        assert task.kind == TaskKind.MIGRATE and task.unit_id == "service:apiService", task
        assert "EXISTING ANGULAR code" in task.instructions
        assert "Existing Angular source (`../Angular/Service/Common/api.service.ts`)" in task.instructions
        assert "toPromise" in task.instructions
        for i in range(3):
            await orch.release(task.unit_id, task.lease_token, "cannot")
            if i < 2:
                task = await orch.next_task()
                assert task.unit_id == "service:apiService"
        stub = (target / "src/app/ported/App/Angular/Service/Common/api.service.ts").read_text()
        assert stub.startswith("// TODO(ng-migrator)") and "// @ts-nocheck\n" in stub
        assert "export class ApiService" in stub and "toPromise" in stub

    asyncio.run(go())


chrome_only = pytest.mark.skipif(smoke.find_chrome() is None, reason="needs Chrome")


@chrome_only
def test_runtime_check_accepts_dialogs_instead_of_hanging(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "index.html").write_text("""<!doctype html><html><body><script>
      alert('Application Updated');
      if (confirm('Continue?')) document.body.innerHTML = '<app-home><h1>Home</h1></app-home>';
    </script></body></html>""")
    check = RouteCheck(path="/home", unit_id="component:home", selector="app-home")

    async def go():
        with smoke.StaticServer(root) as server:
            async with smoke.Chrome(smoke.find_chrome()) as chrome:
                return await smoke._check(chrome, server.base_url, check, asyncio.Semaphore(1))

    start = time.monotonic()
    result = asyncio.run(go())
    assert time.monotonic() - start < 30
    assert result.dialogs == ["alert: Application Updated", "confirm: Continue?"]
    assert result.rendered and not result.errors


@chrome_only
def test_api_calls_without_a_backend_make_routes_unverified_and_a_backend_is_proxied(tmp_path):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    root = tmp_path / "out"
    root.mkdir()
    # a guard-like page: renders only when the authorization API says yes
    (root / "index.html").write_text("""<!doctype html><html><body><script>
      fetch('../api/Authorization/IsAuthorized', {headers: {Accept: 'application/json'}})
        .then(r => r.ok ? r.json() : Promise.reject(r.status))
        .then(j => { if (j.ok) document.body.innerHTML = '<app-home><h1>Home</h1></app-home>'; })
        .catch(e => alert('not authorized ' + e));
    </script></body></html>""")
    check = RouteCheck(path="/Home/Tasks", unit_id="component:home", selector="app-home")

    class Backend(BaseHTTPRequestHandler):
        seen: list[str] = []

        def log_message(self, *a):
            pass

        def do_GET(self):
            Backend.seen.append(self.path)
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    async def go(backend):
        with smoke.StaticServer(root, backend) as server:
            async with smoke.Chrome(smoke.find_chrome()) as chrome:
                return await smoke._check(chrome, server.base_url, check, asyncio.Semaphore(1))

    alone = asyncio.run(go(None))
    assert not alone.rendered and alone.unverified
    assert alone.no_backend and alone.no_backend[0].endswith("/api/Authorization/IsAuthorized")
    assert alone.dialogs == ["alert: not authorized 503"]

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        proxied = asyncio.run(go(f"http://127.0.0.1:{httpd.server_address[1]}/cbis"))
    finally:
        httpd.shutdown()
    assert proxied.ok and not proxied.no_backend
    assert Backend.seen == ["/cbis/api/Authorization/IsAuthorized"]


def test_unverified_routes_produce_no_repairs(tmp_path):
    m = analyze(_hybrid(tmp_path / "src"))
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(m, target, RULES)
    check = RouteCheck(path="/home", unit_id="component:home", selector="app-home")
    res = smoke.RouteResult(check, rendered=False, no_backend=["http://x/api/a"], errors=["ERROR boom"])
    assert res.unverified and orch._runtime_diagnostics([res]) == []
    broken = smoke.RouteResult(check, rendered=False)
    assert not broken.unverified and orch._runtime_diagnostics([broken])
