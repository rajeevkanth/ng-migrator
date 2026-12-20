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
    (s / "auth.scss").write_text("@import 'common';\n@import '_layout.scss';\n")  # another entry
    out = fill_injector(s / "main.scss")
    assert '@import "_layout.scss";' in out and '@import "theme/_buttons.scss";' in out
    assert "variables" not in out.split("// injector")[1]
    (s / "main.scss").write_text(out)  # filling again gives the same list
    assert fill_injector(s / "main.scss") == out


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
    top = m.units["directive:topBar"]
    assert top.host_tag == "div" and top.host_attrs == 'class="top"' and top.selector == "[appTopBar]"
    assert top.selector not in css and m.units["page:homePage"].selector in css  # no extra host to hide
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

    async def fake_parity(workspace, manifest, backend=None):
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


# --------------------------------------------------------------------------- #
# Legacy DOM snapshots, structure and region diffs
# --------------------------------------------------------------------------- #

import pytest

from ng_migrator.legacy_assets import LegacyAssets, build_legacy_serve, rewrite_element_selectors
from ng_migrator.legacy_dom import DOM_DIR, SERIALIZE_JS, legacy_labels, new_labels, new_probe_js
from ng_migrator.parity import compare_structure, diff_images, skeleton_lines
from ng_migrator.smoke import Chrome, StaticServer, find_chrome


def _view_app(root: Path) -> Path:
    (root / "app").mkdir(parents=True)
    (root / "index.html").write_text(
        '<html><head><script src="../bower_components/angular/angular.js"></script></head>'
        '<body ng-app="app"><ba-sidebar></ba-sidebar><div ui-view></div></body></html>')
    (root / "app" / "app.js").write_text(
        "angular.module('app', ['ui.router']).config(function($stateProvider) {\n"
        "  $stateProvider.state('home', {url: '/home', templateUrl: 'app/home.html'});\n})\n"
        ".directive('baSidebar', function() { return {restrict: 'E', replace: true, "
        "template: '<aside class=\"al-sidebar\"><ul></ul></aside>'}; });\n")
    (root / "app" / "home.html").write_text('<div class="home"><h1>Home</h1></div>')
    return root


def test_legacy_serve_loads_the_instrumentation_after_angular(tmp_path):
    src = _view_app(tmp_path / "src")
    m = analyze(src)
    target = tmp_path / "out"
    assets = LegacyAssets(legacy_root=str(src))
    assert build_legacy_serve(target, src, m, assets, None)
    html = (target / ".ng-migrator/legacy-serve/index.html").read_text()
    assert html.index("angular.js") < html.index("/ngm-instrument.js")
    assert "angular.module = function" in (target / ".ng-migrator/legacy-serve/ngm-instrument.js").read_text()


def test_theme_selectors_follow_the_new_hosts(tmp_path):
    m = analyze(_view_app(tmp_path / "src"))
    css, renamed = rewrite_element_selectors("ba-sidebar .x, .y > ba-sidebar{color:red} .ba-sidebar{}", m)
    assert "ba-sidebar" in " ".join(renamed)
    assert ".ba-sidebar{}" in css and "aside[appBaSidebar] .x" in css


def test_snapshot_goes_into_the_prompt(tmp_path):
    src = _view_app(tmp_path / "src")
    m = analyze(src)
    orch = Orchestrator.initialize(m, tmp_path / "out", RULES)
    uid = next(u for u in m.units if u.endswith("baSidebar"))
    (orch.target / DOM_DIR).mkdir(parents=True)
    (orch.target / DOM_DIR / f"{uid.replace(':', '_')}.html").write_text('<aside class="al-sidebar">\n  <ul></ul>\n</aside>')
    prompt = orch.render_migrate_prompt(m.units[uid])
    assert "What the legacy app renders (captured at runtime)" in prompt
    assert '<aside class="al-sidebar">' in prompt


def test_structure_compare_maps_labels_and_reports_real_changes():
    route = RouteCheck("/home", "page:home", "app-home-page")
    old_labels = {"baPanel": "directive:baPanel"}
    nu_labels = {"[appBaPanel]": "directive:baPanel", "app-home-page": "page:home"}
    legacy = {"__page__": {"skeleton": "div.row\n  div.col-md-6\n    [baPanel]\n  div.col-md-6\n    h3.title\n    ul.list\n      li\n      ...x4"}}
    same = {"app-home-page": {"skeleton": "div.row\n  div.col-md-6\n    [[appBaPanel]]\n  div.col-md-6\n    h3.title\n    ul.list\n      li\n      ...x9"}}
    assert skeleton_lines("ba-x.a\n  [baPanel]\n  ...x3", old_labels) == ["host.a", "[directive:baPanel]", "..."]
    assert compare_structure(route, legacy, same, old_labels, nu_labels) == []
    changed = {"app-home-page": {"skeleton": "div.container\n  table.table\n    tr\n    tr"}}
    found = compare_structure(route, legacy, changed, old_labels, nu_labels)
    assert len(found) == 1 and found[0].unit_id == "page:home" and found[0].kind == "structure"
    assert "-div.row" in found[0].detail.replace(" ", "")


chrome_only = pytest.mark.skipif(find_chrome() is None, reason="needs Chrome")


@chrome_only
async def test_region_diff_blames_the_innermost_changed_unit(tmp_path):
    def page(color: str) -> str:
        return ('<html><body style="margin:0"><app-outer style="display:block;width:400px;height:300px">'
                f'<app-inner style="display:block;width:200px;height:100px;background:{color}"></app-inner>'
                '</app-outer></body></html>')

    (tmp_path / "a.html").write_text(page("#fff"))
    (tmp_path / "b.html").write_text(page("#000"))
    from ng_migrator.legacy_dom import boxes_js
    from ng_migrator.parity import visit_page

    labels = {"app-outer": "c:outer", "app-inner": "c:inner"}
    with StaticServer(tmp_path) as srv:
        async with Chrome(find_chrome()) as b:
            import ng_migrator.parity as P

            old_wait = dict(P.MIN_WAIT)
            P.MIN_WAIT.update(legacy=0.5, new=0.5)
            try:
                a = await visit_page(b, srv.base_url + "/a.html", "legacy", viewports=[(800, 600)])
                n = await visit_page(b, srv.base_url + "/b.html", "new", viewports=[(800, 600)], boxes=boxes_js(labels),
                                     probes={"dom": new_probe_js(labels)})
            finally:
                P.MIN_WAIT.update(old_wait)
            d = await diff_images(b, a.shots["800x600"], n.shots["800x600"], n.boxes["800x600"], 0.15)
    assert d["units"]["app-inner"]["share"] > 0.9
    assert d["units"]["app-outer"]["share"] < 0.05  # the child's pixels are not counted again
    assert list(d["crops"]) == ["app-inner"] and d["crops"]["app-inner"][:4] == b"\x89PNG"
    assert "app-inner" in n.extra["dom"]["app-outer"]["skeleton"] or "[app-inner]" in n.extra["dom"]["app-outer"]["skeleton"]


def test_hidden_text_is_blamed_on_its_legacy_unit_and_contrast_is_checked():
    from ng_migrator.parity import contrast

    route = RouteCheck("/dashboard", "page:dashboard", "app-dashboard-page")
    el = {"t": "Components", "tag": "span", "x": 10, "y": 10, "w": 80, "h": 20, "fs": "13px", "fw": "400",
          "c": "rgb(255, 255, 255)", "bg": "rgb(40, 50, 60)", "ff": "Roboto", "owners": [], "units": ["baSidebar"]}
    title = dict(el, t="Acquisition Channels", units=[])
    old = {"els": [el, title], "text": "Components Acquisition Channels", "vtext": "Components Acquisition Channels"}
    new = {"els": [dict(title, c="rgb(250, 250, 250)", bg="rgb(255, 255, 255)", owners=["app-traffic-chart"])],
           "text": "Components Acquisition Channels", "vtext": "Acquisition Channels"}
    res = compare(route, old, new, [], [], {"app-traffic-chart": "directive:trafficChart"},
                  {"baSidebar": "directive:baSidebar"})
    hidden = [f for f in res.findings if f.kind == "missing text"]
    assert len(hidden) == 1 and hidden[0].unit_id == "directive:baSidebar" and "not visible" in hidden[0].detail
    style = [f for f in res.findings if f.kind == "style"]
    assert style and style[0].unit_id == "directive:trafficChart" and "unreadable" in style[0].detail
    assert contrast("rgb(0, 0, 0)", "rgb(255, 255, 255)") == 21.0


def _linked_css_app(web: Path) -> Path:
    """An ASP.NET-style web root: stylesheets in Css/, the AngularJS code in App/Angular1, templates that link
    the stylesheets themselves (with inconsistent case) and a directive that builds the links in a string."""
    files = {
        "package.json": "{}",
        "Css/bootstrap.min.css": ".btn{color:red}",
        "Css/bootstrapcustom.css": ".panel{background:url(../Images/bg.png)} .x{background:url('../Images/gone.png')}",
        "Images/bg.png": "png",
        "App/Angular1/app.js": """
angular.module('cbis', [])
  .component('addressSearch', { templateUrl: 'App/Angular1/Search/address-search.html' })
  .component('offenderSearch', { templateUrl: 'App/Angular1/Search/offender-search.html' })
  .directive('ng2Css', function () {
    return { restrict: 'E', link: function (s, el) {
      el.append('<link href="../Css/bootstrap.min.css" rel="stylesheet" /><link href="../Css/bootstrapcustom.css" rel="stylesheet" />');
      el.append('<link rel="stylesheet" href="./styles/missing.css">');
    } };
  });
""",
        "App/Angular1/Search/address-search.html": '<link href="../Css/bootstrapcustom.css" rel="stylesheet" />\n<div class="panel">a</div>\n',
        "App/Angular1/Search/offender-search.html": '<link href="../css/BootstrapCustom.css" rel="stylesheet" />\n<div>o</div>\n'
                                                    '<link rel="stylesheet" href="https://cdn.example/x.css">\n',
    }
    for rel, text in files.items():
        p = web / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return web / "App" / "Angular1"


def test_stylesheets_linked_from_templates_become_global(tmp_path):
    from ng_migrator.legacy_assets import copy_linked_stylesheets, find_legacy_root, linked_stylesheets

    src = _linked_css_app(tmp_path / "web")
    m = analyze(src)
    root = find_legacy_root(src)
    assert root == tmp_path / "web"
    files, missing = linked_stylesheets(m, src, root)
    # one file despite ../Css vs ../css/BootstrapCustom; the directive's order puts bootstrap first
    assert [f.name.lower() for f in files] == ["bootstrap.min.css", "bootstrapcustom.css"]
    assert missing == ["./styles/missing.css"]  # the CDN link is not local
    target = tmp_path / "ng"
    paths, notes = copy_linked_stylesheets(target, files, root)
    assert [p.lower() for p in paths] == ["src/legacy-theme/linked/css/bootstrap.min.css",
                                          "src/legacy-theme/linked/css/bootstrapcustom.css"]
    custom = (target / paths[1]).read_text()
    assert "url(/Images/bg.png)" in custom and (target / "public" / "Images" / "bg.png").exists()
    assert "url('/Images/gone.png')" in custom and "../Images/gone.png" in notes[0]


def test_strip_linked_stylesheets():
    from ng_migrator.legacy_assets import strip_linked_stylesheets

    html = ('<link href="../Css/bootstrapcustom.css" rel="stylesheet" />\n<div>x</div>\n'
            '<link rel="stylesheet" href="https://cdn.example/x.css"><link rel="stylesheet" href="./own.css">'
            '<link rel="icon" href="../fav.ico">')
    out, dropped, broken = strip_linked_stylesheets(html, ["src/legacy-theme/linked/Css/BootstrapCustom.css"],
                                                    lambda href: False)
    assert out.startswith("<div>x</div>") and "cdn.example" in out and "fav.ico" in out
    assert dropped == ["../Css/bootstrapcustom.css"] and broken == ["./own.css"]
