"""Stage 1 tests: a sample AngularJS app must produce exactly the expected tiers and pairings."""

from __future__ import annotations

from pathlib import Path

import pytest

from ng_migrator.analyzer import analyze, render_unit_source
from ng_migrator.models import UnitKind

FIXTURE = Path(__file__).parent / "fixtures" / "sample_app"


@pytest.fixture(scope="module")
def manifest():
    return analyze(FIXTURE)


def test_exact_topological_tiers(manifest):
    assert {t.index: t.waves for t in manifest.tiers} == {
        0: [["constant:API_URL", "event_bus:EventBusService", "utility:strings"]],
        1: [["service:UserService"]],
        2: [["factory:SessionService"]],
        3: [["filter:capitalize"], ["component:userCard"], ["controller:UserListController"]],
        4: [["routing:AppRoutes"], ["app_root:AppComponent"]],
    }


def test_ignored_directories_are_skipped(manifest):
    assert not any("node_modules" in f for f in manifest.js_files)
    assert "service:ShouldNotAppear" not in manifest.units


def test_di_extraction_array_and_inject_styles(manifest):
    # $inject + named function declaration
    assert manifest.units["service:UserService"].di_tokens == ["$http", "API_URL"]
    # inline array annotation
    session = manifest.units["factory:SessionService"]
    assert session.di_tokens == ["$rootScope", "$q", "UserService"]
    assert session.builtin_deps == ["$rootScope", "$q"]
    assert "service:UserService" in session.internal_deps


def test_controller_is_paired_with_route_template(manifest):
    ctrl = manifest.units["controller:UserListController"]
    assert ctrl.kind is UnitKind.CONTROLLER
    assert ctrl.template_files == ["app/users/user-list.html"]
    assert manifest.units["component:userCard"].template_files == ["app/shared/user-card.html"]
    assert manifest.units["app_root:AppComponent"].template_files == ["index.html"]
    assert manifest.unpaired_templates == []


def test_template_usage_creates_intra_tier_dependencies(manifest):
    deps = manifest.units["controller:UserListController"].internal_deps
    assert "component:userCard" in deps and "filter:capitalize" in deps


def test_event_contracts_are_cataloged(manifest):
    assert set(manifest.events) == {"session:changed"}  # $destroy is a framework event
    contract = manifest.events["session:changed"]
    assert contract.emitters == ["factory:SessionService"]
    assert contract.listeners == ["controller:UserListController"]
    assert contract.via_root_scope is True


def test_routes_extracted_in_source_order(manifest):
    routes = manifest.units["routing:AppRoutes"].routes
    assert [(r.path, r.controller, r.template_file, r.redirect_to) for r in routes] == [
        ("/users", "UserListController", "app/users/user-list.html", None),
        ("**", None, None, "/users"),
    ]


def test_target_plan(manifest):
    u = manifest.units
    assert (u["service:UserService"].target_ts_path, u["service:UserService"].class_name) == (
        "src/app/core/user.service.ts",
        "UserService",
    )
    assert (u["controller:UserListController"].target_ts_path, u["controller:UserListController"].selector) == (
        "src/app/users/user-list.component.ts",
        "app-user-list",
    )
    assert (u["filter:capitalize"].class_name, u["filter:capitalize"].selector) == ("CapitalizePipe", "capitalize")
    assert u["routing:AppRoutes"].target_ts_path == "src/app/app.routes.ts"


def test_third_party_dependencies(manifest):
    names = {(d.name, d.source) for d in manifest.third_party}
    assert ("angular-ui-bootstrap", "package.json") in names
    assert ("moment", "package.json") in names
    assert ("ngRoute", "angular.module") in names
    assert ("ui.bootstrap", "angular.module") in names


def test_unit_source_is_minimal(manifest):
    src = render_unit_source(FIXTURE, manifest.units["service:UserService"])
    assert "function UserService($http, API_URL)" in src
    assert "UserService.$inject" in src
    assert "SessionService" not in src  # nothing from other files


def test_deterministic(manifest):
    again = analyze(FIXTURE)
    assert again.model_dump_json() == manifest.model_dump_json()


def test_circular_dependencies_are_broken(tmp_path):
    (tmp_path / "a.js").write_text(
        "angular.module('m', []).service('AService', ['BService', function (B) {}]);\n"
    )
    (tmp_path / "b.js").write_text(
        "angular.module('m').service('BService', ['AService', '$http', function (A, $http) {}]);\n"
    )
    m = analyze(tmp_path)
    assert m.cycles_broken == [["service:BService", "service:AService"]]
    assert m.units["service:BService"].deferred_deps == ["service:AService"]
    # AService still depends on BService -> composite tier, one wave after BService
    assert m.units["service:BService"].tier == 1
    assert m.units["service:AService"].tier == 2


def test_component_absorbs_named_controller(tmp_path):
    (tmp_path / "c.js").write_text(
        "angular.module('m', [])\n"
        "  .controller('ProfileCtrl', ['$http', function ($http) {}])\n"
        "  .component('profile', { controller: 'ProfileCtrl', template: '<p>hi</p>' });\n"
    )
    m = analyze(tmp_path)
    assert "controller:ProfileCtrl" not in m.units
    comp = m.units["component:profile"]
    assert comp.di_tokens == ["$http"]
    assert comp.inline_template == "<p>hi</p>"
