"""Global assets (legacy theme, vendor libraries) and the parity check."""

import json
from pathlib import Path

from ng_migrator import worker as worker_mod
from ng_migrator.analyzer import analyze
from ng_migrator.compiler_loop import BuildResult
from ng_migrator.legacy_assets import (
    _fix_sass_error,
    absolutize_urls,
    add_head_tags,
    bower_main_files,
    build_excludes,
    external_tags,
    fill_injector,
    hosts_css,
    legacy_url,
    vendor_image_copies,
)
from ng_migrator.models import MigratedArtifact, UnitKind, UnitStatus
from ng_migrator.parity import Finding, RouteParity, compare, parity_by_unit, write_report
from ng_migrator.smoke import RouteCheck
from ng_migrator.worker import Orchestrator, TaskKind

RULES = Path(__file__).resolve().parents[1] / "rules" / "angularjs-to-angular-18.instructions.md"


def _pkg(components: Path, name: str, main, deps=None) -> None:
    d = components / name
    d.mkdir(parents=True)
    (d / ".bower.json").write_text(json.dumps({"name": name, "main": main, "dependencies": deps or {}}))
    for m in [main] if isinstance(main, str) else main:
        (d / m).parent.mkdir(parents=True, exist_ok=True)
        (d / m).write_text("/* */")


def test_bower_main_files_order_overrides_excludes_and_angular(tmp_path):
    c = tmp_path / "legacy-vendor" / "bower_components"
    _pkg(c, "jquery", "dist/jquery.js")
    _pkg(c, "slider", ["js/slider.js", "css/slider.css"], {"jquery": "*"})
    _pkg(c, "bootstrap", ["less/bootstrap.less", "dist/js/bootstrap.js"])
    (c / "bootstrap" / "dist" / "css").mkdir(parents=True)
    (c / "bootstrap" / "dist" / "css" / "bootstrap.css").write_text("/* */")
    _pkg(c, "angular", "angular.js")
    _pkg(c, "angular-toastr", "toastr.js", {"angular": "*"})
    _pkg(c, "requirejs", "require.js")
    root = {"dependencies": {"slider": "*", "bootstrap": "*", "angular": "*", "angular-toastr": "*", "requirejs": "*"},
            "overrides": {"bootstrap": {"main": ["dist/css/bootstrap.css", "dist/js/bootstrap.js"]}}}
    css, js, names = bower_main_files(c, root, [r"/bootstrap\.js$", r"/require\.js$"])
    assert [p.name for p in js] == ["jquery.js", "slider.js"]  # dependency first; angular, plugins, excludes out
    assert [p.name for p in css] == ["slider.css", "bootstrap.css"]  # overrides honoured
    assert names == ["jquery", "slider", "bootstrap"]
    _, js_all, _ = bower_main_files(c, root, [r"/require\.js$"], include_angular=True)
    assert "angular.js" in [p.name for p in js_all] and "toastr.js" in [p.name for p in js_all]


def test_build_files_give_excludes_and_vendor_image_copies(tmp_path):
    (tmp_path / "gulp").mkdir()
    (tmp_path / "gulp" / "conf.js").write_text(
        "exports.wiredep = { exclude: [/\\/bootstrap\\.js$/, /\\/bootstrap-sass\\/.*\\.js/], directory: 'bower_components' };")
    (tmp_path / "gulp" / "images.js").write_text("""
gulp.task('copyVendorImages', function () {
  return gulp.src([
      path.join(conf.wiredep.directory, '**/ammap/dist/ammap/images/**/*'),
      path.join(conf.wiredep.directory, '**/leaflet/dist/images/**/*')
    ])
    .pipe(gulp.dest(path.join(conf.paths.tmp, 'serve', '/assets/img/theme/vendor')));
});""")
    ex = build_excludes(tmp_path)
    assert "/bootstrap\\.js$" in ex and "/bootstrap-sass/.*\\.js" in ex and any("require" in e for e in ex)
    assert vendor_image_copies(tmp_path) == [("ammap/dist/ammap/images", "assets/img/theme/vendor"),
                                             ("leaflet/dist/images", "assets/img/theme/vendor")]


def test_injector_imports_partials_no_one_else_imports(tmp_path):
    s = tmp_path / "sass"
    (s / "theme" / "conf").mkdir(parents=True)
    (s / "main.scss").write_text("@import 'common';\n\n// injector\n// endinjector\n")
    (s / "common.scss").write_text("@import 'theme/conf/variables';\n")
    (s / "theme" / "conf" / "_variables.scss").write_text("$c: red;\n")
    (s / "theme" / "_buttons.scss").write_text(".btn { color: $c; }\n")
    (s / "_layout.scss").write_text("body { margin: 0; }\n")
    out = fill_injector(s / "main.scss")
    assert '@import "_layout.scss";' in out and '@import "theme/_buttons.scss";' in out
    assert "variables" not in out.split("// injector")[1]


def test_sass_color_arithmetic_is_rewritten(tmp_path):
    f = tmp_path / "theme" / "_buttons.scss"
    f.parent.mkdir()
    f.write_text("@mixin x($color) {\n  @include styleButton($color, $color - $hover);\n}\n")
    err = """Error: Undefined operation "#209e91 - 24".
   ╷
2  │   @include styleButton($color, $color - $hover);
   │                                ^^^^^^^^^^^^^^^
   ╵
    theme/_buttons.scss 2:32  x()
"""
    assert "rewritten" in _fix_sass_error(err, tmp_path)
    assert "ngm-color-math($color, '-', $hover)" in f.read_text()


def test_theme_urls_become_absolute(tmp_path):
    src = tmp_path / "src"
    (src / "assets" / "img").mkdir(parents=True)
    (src / "assets" / "img" / "bg.jpg").write_text("x")
    (src / "sass").mkdir()
    comps = tmp_path / "c"
    (comps / "ionicons" / "fonts").mkdir(parents=True)
    (comps / "ionicons" / "fonts" / "ion.woff").write_text("x")
    public = tmp_path / "public"
    css, missing = absolutize_urls(
        "a{background:url('../assets/img/bg.jpg')} b{src:url(../fonts/ion.woff?v=2)} c{x:url(data:a)} d{x:url(../nope.png)}",
        src / "sass", src, comps, public)
    assert "url('/assets/img/bg.jpg')" in css
    assert "url(/legacy-vendor-assets/ionicons/fonts/ion.woff?v=2)" in css and (public / "legacy-vendor-assets/ionicons/fonts/ion.woff").exists()
    assert "url(data:a)" in css and "url(/nope.png)" in css and missing == {"../nope.png"}


def _theme_app(root: Path) -> Path:
    (root / "app").mkdir(parents=True)
    (root / "index.html").write_text("""<html><head>
<link href='https://fonts.googleapis.com/css?family=Roboto' rel='stylesheet'>
<script src="https://www.googletagmanager.com/gtm.js"></script>
</head><body><div ui-view></div><script src="http://maps.google.com/maps/api/js"></script></body></html>""")
    (root / "app" / "app.js").write_text("""
angular.module('demo', ['ui.router'])
  .config(['$stateProvider', function ($stateProvider) {
    $stateProvider.state('home', { url: '/home', templateUrl: 'app/home.html' });
  }])
  .directive('topBar', function () { return { restrict: 'E', replace: true, template: '<div class="top">t</div>' }; })
  .directive('chip', function () { return { restrict: 'E', template: '<b>c</b>' }; });
""")
    (root / "app" / "home.html").write_text("<top-bar></top-bar><chip></chip>\n")
    return root


def test_hosts_and_external_tags(tmp_path):
    src = _theme_app(tmp_path / "src")
    m = analyze(src)
    css = hosts_css(m, src)
    assert m.units["directive:topBar"].selector in css and m.units["page:homePage"].selector in css
    assert m.units["directive:chip"].selector not in css and "display: contents" in css
    tags = external_tags((src / "index.html").read_text())
    assert len(tags) == 2 and not any("googletagmanager" in t for t in tags)
    index = tmp_path / "index.html"
    index.write_text("<html><head></head><body></body></html>")
    assert len(add_head_tags(index, tags)) == 2 and add_head_tags(index, tags) == []
    assert legacy_url("http://h:1", "/a/b", "hash") == "http://h:1/index.html#/a/b"
    assert legacy_url("http://h:1", "/a", "hashbang") == "http://h:1/index.html#!/a"
    assert legacy_url("http://h:1", "/a", "path") == "http://h:1/a"


def _artifact(orch: Orchestrator, uid: str) -> MigratedArtifact:
    u = orch.manifest.units[uid]
    ts = f"export class {u.class_name or 'x'} {{}}\n" if u.kind != UnitKind.ROUTING else (
        "import { Routes } from '@angular/router';\nexport const routes: Routes = [{ path: '', redirectTo: 'x', pathMatch: 'full' }];\n")
    return MigratedArtifact(ts_file_path=u.target_ts_path, ts_code=ts, public_interface_summary="x")


def _el(t, **kw):
    base = {"t": t, "tag": "span", "x": 10, "y": 10, "w": 100, "h": 20, "fs": "14px", "fw": "400",
            "c": "rgb(0, 0, 0)", "bg": "rgb(255, 255, 255)", "ff": "Roboto", "owners": []}
    base.update(kw)
    return base


def test_compare_reports_concrete_differences():
    route = RouteCheck("/home", "page:homePage", "app-home-page")
    old = {"text": "Users by country Save 77 %", "height": 900,
           "els": [_el("Users by country", fs="18px"), _el("Save"), _el("77 %"), _el("Feed")],
           "counts": {"charts": 3, "tables": 1, "buttons": 2}}
    new = {"text": "users by country save 81 %", "height": 900,
           "els": [_el("Users by country", fs="14px", owners=["app-panel", "app-home-page"]), _el("Save", c="rgb(200, 0, 0)"),
                   _el("81 %")],
           "counts": {"charts": 0, "tables": 1, "buttons": 2}}
    res = compare(route, old, new, ["legacy error"], ["TypeError: boom"], {"app-panel": "directive:panel"})
    kinds = [(f.kind, f.unit_id) for f in res.findings]
    assert ("missing text", "page:homePage") in kinds  # "Feed"
    assert not any("77" in f.detail for f in res.findings)  # numbers change on every load
    style = [f for f in res.findings if f.kind == "style"]
    assert style[0].unit_id == "directive:panel" and "font-size 18px -> 14px" in style[0].detail
    assert any("color" in f.detail for f in style)
    assert any(f.kind == "missing content" and "charts" in f.detail for f in res.findings)
    assert any(f.kind == "error" and "boom" in f.detail for f in res.findings)
    by_unit = parity_by_unit([res])
    assert set(by_unit) == {"page:homePage", "directive:panel"}


async def test_build_runs_parity_once_per_unit_and_writes_report(tmp_path, monkeypatch):
    src = _theme_app(tmp_path / "src")
    target = tmp_path / "ng"
    (target / "src" / "app").mkdir(parents=True)
    (target / "src" / "app" / "app.config.ts").write_text("export const appConfig = {};\n")
    orch = Orchestrator.initialize(analyze(src), target, RULES, runtime_check=False)

    async def ok_build(workspace, mode="ng"):
        return BuildResult(ok=True, exit_code=0, command="fake", output="", diagnostics=[])

    calls = []

    async def fake_parity(workspace, manifest):
        calls.append(1)
        r = RouteParity(route=RouteCheck("/home", "page:homePage", "app-home-page"))
        r.findings = [Finding("missing text", '"Feed" is shown by the legacy page but not by the new one', "page:homePage"),
                      Finding("visual", "40% differs", "page:homePage", actionable=False)]
        return [r], "parity check: 0/1"

    monkeypatch.setattr(worker_mod, "run_build", ok_build)
    monkeypatch.setattr(worker_mod, "run_parity", fake_parity)
    res = None
    for _ in range(40):
        task = await orch.next_task()
        if task.kind == TaskKind.DONE:
            break
        if task.kind == TaskKind.BUILD:
            res = await orch.build()
            if res.get("repair"):
                assert res["repair"] == ["page:homePage"] and "PARITY.md" in res["message"]
                assert (target / "PARITY.md").exists() and "Feed" in (target / "PARITY.md").read_text()
            continue
        if task.kind == TaskKind.REPAIR:
            assert task.instructions.startswith("# Match the legacy app") and "Feed" in task.instructions
        await orch.submit(task.unit_id, task.lease_token, _artifact(orch, task.unit_id))
    assert task.kind == TaskKind.DONE
    assert len(calls) == 2  # once with the repair, once more after it (the unit has no rounds left)
    assert orch.state.parity_done and orch.state.results["page:homePage"].parity_rounds == 1
    assert orch.state.results["page:homePage"].status == UnitStatus.PASSED
    report = write_report(target, None, "skipped", None)
    assert "skipped" in report.read_text()
