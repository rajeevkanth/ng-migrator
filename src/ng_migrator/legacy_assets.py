"""Global look and feel: the legacy app's vendor libraries, theme stylesheet and vendor images.

An AngularJS app's look rarely lives in its components. It comes from global stylesheets (a Sass theme
compiled by gulp/grunt, bower CSS such as bootstrap and icon fonts) and global scripts (jQuery plugins,
chart and map libraries). This module brings those over unchanged so the migrated app looks the same:

- bower packages are installed into ``<target>/legacy-vendor/`` and their ``main`` files (in dependency
  order, honouring the root bower.json ``overrides`` and the build's wiredep ``exclude`` list) are added to
  angular.json ``styles`` / ``scripts``. AngularJS itself and AngularJS plugins are left out.
- the legacy Sass theme is copied to ``<target>/src/legacy-theme/sass/``, gulp-inject blocks are filled,
  syntax that modern Dart Sass rejects is rewritten, and it is compiled to ``src/legacy-theme/theme.css``
  with url()s made absolute (the static asset folders are served from public/ at the same paths).
- vendor image folders that the legacy build copied (gulp ``copyVendorImages``-style tasks) are copied.
- external stylesheets and scripts in the legacy index.html <head>/<body> (fonts, map APIs) are added to
  the new index.html.
- stylesheets the legacy templates or code link themselves (``<link rel="stylesheet" href="../Css/x.css">``
  in a template, or in markup a directive builds) are copied to ``src/legacy-theme/linked/`` and made
  global. Angular resolves such a tag in a component template at compile time, against the component's
  folder, so a copied legacy tag breaks the build (TS-992008); submissions strip it (``strip_linked_stylesheets``).

It also builds a servable copy of the legacy app (``.ng-migrator/legacy-serve``) for the parity check.
Everything that cannot be brought over is returned as a note and ends up in PARITY.md.
"""

from __future__ import annotations

import glob
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable

from .models import MigrationManifest, UnitKind
from .toolchain import node_env

VENDOR_DIR = "legacy-vendor"
THEME_DIR = "src/legacy-theme"
THEME_CSS = f"{THEME_DIR}/theme.css"
HOSTS_CSS = f"{THEME_DIR}/hosts.css"
LINKED_DIR = f"{THEME_DIR}/linked"
SERVE_DIR = ".ng-migrator/legacy-serve"
ASSETS_JSON = ".ng-migrator/legacy-assets.json"
LEGACY_THEME_URL = "/ngm-legacy-theme.css"
ALWAYS_EXCLUDE = [r"/require\.js$", r"/requirejs/"]  # AMD loaders turn UMD libraries into modules, not globals
COMPAT_SCSS = """\
// ng-migrator: helpers for Sass that libsass/node-sass accepted and Dart Sass rejects.
@function ngm-color-math($a, $op, $b) {
  @if type-of($a) == color and type-of($b) == number {
    $n: $b;
    @if $op == '-' { $n: -$b; }
    @if $op == '*' or $op == '/' {
      $f: if($op == '*', $b, 1 / $b);
      @return rgba(red($a) * $f, green($a) * $f, blue($a) * $f, alpha($a));
    }
    @return rgba(red($a) + $n, green($a) + $n, blue($a) + $n, alpha($a));
  }
  @if type-of($a) == number and type-of($b) == color and $op == '+' {
    @return ngm-color-math($b, '+', $a);
  }
  @if type-of($a) == color and type-of($b) == color {
    $s: if($op == '-', -1, 1);
    @return rgba(red($a) + $s * red($b), green($a) + $s * green($b), blue($a) + $s * blue($b), alpha($a));
  }
  @if $op == '-' { @return $a - $b; }
  @if $op == '*' { @return $a * $b; }
  @if $op == '/' { @return $a / $b; }
  @return $a + $b;
}
"""


@dataclass
class LegacyAssets:
    legacy_root: str = ""
    vendor_css: list[str] = field(default_factory=list)  # workspace-relative
    vendor_js: list[str] = field(default_factory=list)
    vendor_packages: list[str] = field(default_factory=list)  # bower packages loaded as globals
    theme_css: str | None = None
    theme_entry: str | None = None  # legacy path of the Sass entry, relative to the source root
    external: list[str] = field(default_factory=list)  # <link>/<script> tags for external URLs
    linked_css: list[str] = field(default_factory=list)  # src/legacy-theme/linked/... stylesheets templates linked
    vendor_images: list[str] = field(default_factory=list)  # public/ paths copied from bower packages
    legacy_index: str | None = None  # .ng-migrator/legacy-serve/index.html when the legacy app can be served
    legacy_url_mode: str = "hash"  # hash | hashbang | path
    notes: list[str] = field(default_factory=list)

    def save(self, target: Path) -> None:
        (target / ASSETS_JSON).parent.mkdir(parents=True, exist_ok=True)
        (target / ASSETS_JSON).write_text(json.dumps(self.__dict__, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, target: Path) -> "LegacyAssets | None":
        p = target / ASSETS_JSON
        if not p.exists():
            return None
        return cls(**json.loads(p.read_text(encoding="utf-8")))


# --------------------------------------------------------------------------- #
# Locating the legacy project
# --------------------------------------------------------------------------- #


def find_legacy_root(source_root: Path) -> Path:
    """The directory holding bower.json / the build files: the source dir or one of its two parents."""
    for d in (source_root, source_root.parent, source_root.parent.parent):
        if any((d / n).exists() for n in ("bower.json", "gulpfile.js", "Gruntfile.js", "package.json")):
            return d
    return source_root


def _build_files(root: Path) -> list[Path]:
    files = [p for p in (root / "gulpfile.js", root / "Gruntfile.js") if p.exists()]
    for d in ("gulp", "grunt", "tasks", "build"):
        if (root / d).is_dir():
            files += sorted((root / d).rglob("*.js"))
    return files


def build_excludes(root: Path) -> list[str]:
    """Regexes from the build's wiredep `exclude: [/.../, ...]` (files the legacy app did not load)."""
    out = list(ALWAYS_EXCLUDE)
    for f in _build_files(root):
        text = f.read_text(encoding="utf-8", errors="replace")
        for block in re.findall(r"exclude\s*:\s*\[([^\]]*)\]", text):
            out += [m.replace("\\/", "/") for m in re.findall(r"/((?:\\.|[^/\n])+)/[gimsuy]*", block)]
    return list(dict.fromkeys(out))


def vendor_image_copies(root: Path) -> list[tuple[str, str]]:
    """(path under bower_components, destination under the served root) for gulp tasks that copy files out
    of bower_components, e.g. src(['**/ammap/dist/ammap/images/**/*']) -> dest('.../assets/img/theme/vendor')."""
    out: list[tuple[str, str]] = []
    for f in _build_files(root):
        text = f.read_text(encoding="utf-8", errors="replace")
        for src, dest in re.findall(r"\.src\(\s*\[(.*?)\]\s*\)(?:(?!\.src\().)*?\.dest\((.*?)\)\s*\)", text, re.S):
            if "wiredep" not in src and "bower_components" not in src:
                continue
            dests = [d for d in re.findall(r"""['"]([^'"]+)['"]""", dest) if "/" in d and d.strip("/") not in ("serve",)]
            if not dests:
                continue
            target = dests[-1].strip("/")
            for pat in re.findall(r"""['"]([^'"]*\*[^'"]*)['"]""", src):
                parts = [p for p in pat.split("/") if p not in ("**", "")]
                static = []
                for p in parts:
                    if "*" in p:
                        break
                    static.append(p)
                if static:
                    out.append(("/".join(static), target))
    return list(dict.fromkeys(out))


# --------------------------------------------------------------------------- #
# Bower
# --------------------------------------------------------------------------- #


def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _pkg_meta(components: Path, name: str) -> dict:
    d = components / name
    return _read_json(d / ".bower.json") or _read_json(d / "bower.json") or _read_json(d / "package.json")


def is_angularjs_package(name: str, meta: dict) -> bool:
    deps = set((meta.get("dependencies") or {}).keys())
    n = name.lower()
    return n == "angular" or n.startswith(("angular-", "angular.", "ng-", "ngstorage")) or "angular" in deps \
        or bool(re.match(r"^angular", str(meta.get("name", "")).lower()))


def bower_main_files(components: Path, root_bower: dict, excludes: list[str], *,
                     include_angular: bool = False) -> tuple[list[Path], list[Path], list[str]]:
    """(css, js, package names) as wiredep would inject them: dependencies first, overrides honoured,
    excluded paths left out, and AngularJS and its plugins left out unless include_angular."""
    overrides = root_bower.get("overrides") or {}
    seen: set[str] = set()
    order: list[str] = []

    def visit(name: str) -> None:
        if name in seen or not (components / name).is_dir():
            return
        seen.add(name)
        meta = _pkg_meta(components, name)
        deps = (overrides.get(name) or {}).get("dependencies", meta.get("dependencies") or {})
        for dep in sorted(deps):
            visit(dep)
        order.append(name)

    roots = list((root_bower.get("dependencies") or {}).keys())
    for name in sorted(roots, key=lambda n: (n != "jquery", roots.index(n))):
        visit(name)
    css: list[Path] = []
    js: list[Path] = []
    names: list[str] = []
    for name in order:
        meta = _pkg_meta(components, name)
        if not include_angular and is_angularjs_package(name, meta):
            continue
        main = (overrides.get(name) or {}).get("main", meta.get("main") or [])
        mains = [main] if isinstance(main, str) else list(main)
        used = False
        for m in mains:
            pat = re.sub(r"^\./", "", m)
            hits = [components / name / h for h in sorted(glob.glob(pat, root_dir=components / name, recursive=True))] \
                if "*" in pat else [components / name / pat]
            for p in hits:
                rel = "/" + p.relative_to(components.parent).as_posix()
                if not p.is_file() or any(re.search(x, rel) for x in excludes):
                    continue
                if p.suffix == ".css":
                    css.append(p)
                    used = True
                elif p.suffix == ".js":
                    js.append(p)
                    used = True
        if used:
            names.append(name)
    return css, js, names


def bower_install(root: Path, vendor: Path, run: Callable[[list[str], Path], tuple[bool, str]], log) -> tuple[Path | None, list[str]]:
    """Install the legacy bower.json into <vendor>/bower_components. A package that no longer resolves is
    dropped (and noted) so one dead repository does not lose the rest."""
    notes: list[str] = []
    bower = _read_json(root / "bower.json")
    if not bower:
        return None, notes
    components = vendor / "bower_components"
    existing = root / "bower_components"
    vendor.mkdir(parents=True, exist_ok=True)
    if existing.is_dir() and not components.exists():
        log(f"copying the legacy app's bower_components ({existing})")
        shutil.copytree(existing, components, symlinks=False)
        return components, notes
    if components.is_dir() and all((components / n).is_dir() for n in (bower.get("dependencies") or {})
                                   if n not in bower.get("_ngm_dropped", [])):
        return components, notes
    bower = dict(bower)
    bower.pop("devDependencies", None)
    dropped: list[str] = []
    for _ in range(8):
        (vendor / "bower.json").write_text(json.dumps(bower, indent=2), encoding="utf-8")
        (vendor / ".bowerrc").write_text('{"directory": "bower_components"}\n', encoding="utf-8")
        ok, out = run(["npx", "-y", "bower@1.8", "install", "--config.interactive=false", "--allow-root"], vendor)
        if ok:
            break
        bad = re.findall(r"bower\s+([\w.@/-]+?)#\S*\s+E(?:NORESTARGET|NOTFOUND|INVALIDMETA|CONFLICT)", out)
        bad = [b for b in bad if b in (bower.get("dependencies") or {})]
        if not bad:
            notes.append("bower install failed; vendor libraries were not added:\n" + "\n".join(out.splitlines()[-8:]))
            return (components if components.is_dir() else None), notes
        for b in bad:
            bower["dependencies"].pop(b, None)
            dropped.append(b)
            notes.append(f"bower package `{b}` no longer resolves from its registry entry; it was left out "
                         "(install it by hand if the app needs it)")
    bower["_ngm_dropped"] = dropped
    (vendor / "bower.json").write_text(json.dumps(bower, indent=2), encoding="utf-8")
    return (components if components.is_dir() else None), notes


# --------------------------------------------------------------------------- #
# Sass theme
# --------------------------------------------------------------------------- #

_IMPORT_RE = re.compile(r"""@import\s+([^;]+);""")


def _imports(text: str) -> list[str]:
    out = []
    for group in _IMPORT_RE.findall(text):
        out += re.findall(r"""['"]([^'"]+)['"]""", group)
    return out


def _resolve_scss(name: str, base: Path, load_paths: list[Path]) -> Path | None:
    p = Path(name)
    for d in [base, *load_paths]:
        for cand in (d / p.parent / f"_{p.name}.scss", d / p.parent / f"{p.name}.scss", d / p.parent / f"_{p.name}",
                     d / p.parent / p.name, d / p.parent / f"{p.name}.sass", d / p.parent / f"_{p.name}.sass"):
            if cand.is_file():
                return cand
    return None


def find_theme_entry(source_root: Path) -> Path | None:
    """The app's main stylesheet: a non-partial .scss with a gulp-inject block, else one named main/app/
    style(s)/index outside component folders."""
    cands = [p for p in sorted(source_root.rglob("*.scss"))
             if not p.name.startswith("_") and not any(x in p.parts for x in ("node_modules", "bower_components"))]
    for p in cands:
        if "// injector" in p.read_text(encoding="utf-8", errors="replace"):
            return p
    for stem in ("main", "app", "styles", "style", "index"):
        for p in cands:
            if p.stem == stem:
                return p
    return None


def fill_injector(entry: Path) -> str:
    """Fill `// injector ... // endinjector` with every partial under the entry's folder that no other
    stylesheet imports (what gulp-inject did: imported partials such as variables stay where they are)."""
    text = entry.read_text(encoding="utf-8", errors="replace")
    if "// injector" not in text:
        return text
    base = entry.parent
    files = [p for p in sorted(base.rglob("*.scss")) if p != entry]

    def imports_of(f: Path) -> set[Path]:
        out = set()
        src = f.read_text(encoding="utf-8", errors="replace")
        if f == entry.resolve():  # what a previous fill put between the injector tags does not count
            src = re.sub(r"// injector.*?// endinjector", "", src, flags=re.S)
        for name in _imports(src):
            r = _resolve_scss(name, f.parent, [base])
            if r:
                out.add(r.resolve())
        return out

    # Only what the entry itself loads (directly or through other files) and what partials import counts:
    # another entry such as auth.scss importing theme/_layout.scss does not keep it out of main.scss.
    imported: set[Path] = set()
    todo, seen = [entry.resolve()], set()
    while todo:
        f = todo.pop()
        if f in seen:
            continue
        seen.add(f)
        found = imports_of(f)
        imported |= found
        todo += [g for g in found if not g.name.startswith("_")]
    for f in files:
        if f.name.startswith("_"):
            imported |= imports_of(f)
    partials = [p for p in files if p.name.startswith("_") and p.resolve() not in imported]
    lines = [f'@import "{p.relative_to(base).as_posix()}";' for p in partials]
    return re.sub(r"// injector.*?// endinjector", lambda _: "// injector\n" + "\n".join(lines) + "\n// endinjector",
                  text, flags=re.S)


_ERR_LOC = re.compile(r"^\s+(\S+\.s[ac]ss) (\d+):(\d+)\s", re.M)


def _fix_sass_error(err: str, sass_dir: Path) -> str | None:
    """Rewrite the construct a Dart Sass error points at. Returns a description, or None if unfixable."""
    loc = _ERR_LOC.search(err)
    if not loc:
        return None
    path = (sass_dir / loc.group(1)) if not Path(loc.group(1)).is_absolute() else Path(loc.group(1))
    if not path.exists():
        path = next((p for p in sass_dir.rglob(Path(loc.group(1)).name)), path)
    if not path.exists():
        return None
    lines = path.read_text(encoding="utf-8").split("\n")
    ln, col = int(loc.group(2)) - 1, int(loc.group(3)) - 1
    if ln >= len(lines):
        return None
    line = lines[ln]
    carets = re.search(r"│(\s*)(\^+)", err)
    length = len(carets.group(2)) if carets else 0
    op = re.search(r'Undefined operation "(.+?) ([-+*/]) (.+?)"', err)
    if op and length:
        expr = line[col: col + length]
        parts = re.split(rf"\s+{re.escape(op.group(2))}\s+", expr, maxsplit=1)
        if len(parts) == 2:
            lines[ln] = line[:col] + f"ngm-color-math({parts[0]}, '{op.group(2)}', {parts[1]})" + line[col + length:]
            path.write_text("\n".join(lines), encoding="utf-8")
            return f"{path.name}:{ln + 1}: color arithmetic `{expr}` rewritten for Dart Sass"
    stripped = line.strip()
    if stripped.endswith(";") or stripped.startswith("@import"):
        first = err.strip().splitlines()[0][:160]
        lines[ln] = f"// ng-migrator: removed, Dart Sass rejects it ({first}): {stripped}"
        path.write_text("\n".join(lines), encoding="utf-8")
        return f"{path.name}:{ln + 1}: `{stripped}` removed ({first})"
    return None


def compile_theme(entry: Path, source_root: Path, target: Path, components: Path | None,
                  sass_bin: list[str], log) -> tuple[str | None, list[str]]:
    """Copy the theme into the workspace, compile it, make url()s absolute. Returns (css path, notes)."""
    notes: list[str] = []
    src_dir = entry.parent
    dest = target / THEME_DIR / "sass"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src_dir, dest, ignore=shutil.ignore_patterns("*.css", "*.map"))
    (dest / "_ngm-compat.scss").write_text(COMPAT_SCSS, encoding="utf-8")
    main = dest / entry.name
    main.write_text('@import "ngm-compat";\n' + fill_injector(entry), encoding="utf-8")
    out = target / THEME_CSS
    out.parent.mkdir(parents=True, exist_ok=True)
    load = [f"--load-path={dest}"] + ([f"--load-path={components}"] if components else [])
    fixes: list[str] = []
    for _ in range(80):
        proc = subprocess.run([*sass_bin, "--no-source-map", "--quiet", *load, str(main), str(out)],
                              text=True, capture_output=True, env=node_env())
        if proc.returncode == 0:
            break
        fix = _fix_sass_error(proc.stderr, dest)
        if fix is None:
            notes.append("the legacy Sass theme does not compile with Dart Sass and could not be fixed "
                         "automatically:\n" + "\n".join(proc.stderr.strip().splitlines()[:8]))
            return None, notes
        fixes.append(fix)
    else:
        notes.append("the legacy Sass theme needed too many rewrites; it was not compiled")
        return None, notes
    if fixes:
        notes.append(f"{len(fixes)} Sass construct(s) rewritten for Dart Sass (see src/legacy-theme/sass): "
                     + "; ".join(fixes[:6]) + (" ..." if len(fixes) > 6 else ""))
    css, missing = absolutize_urls(out.read_text(encoding="utf-8"), entry.parent, source_root, components,
                                   target / "public")
    out.write_text(css, encoding="utf-8")
    if missing:
        notes.append("theme url()s that point to no file in the legacy app (missing there too, kept as absolute paths): " + ", ".join(sorted(missing)[:10]))
    log(f"compiled the legacy theme {entry.relative_to(source_root)} -> {THEME_CSS}")
    return THEME_CSS, notes


def absolutize_urls(css: str, entry_dir: Path, source_root: Path, components: Path | None,
                   public: Path | None = None) -> tuple[str, set[str]]:
    """Relative url()s in the compiled theme were relative to wherever the legacy build served the CSS.
    Resolve each against the legacy source tree and make it absolute (public/ keeps the same paths). A file
    found only in a bower package is copied to public/legacy-vendor-assets/."""
    missing: set[str] = set()
    root = source_root.resolve()

    def fix(m: re.Match) -> str:
        quote, url = m.group(1), m.group(2).strip()
        if not url or re.match(r"^(data:|https?:|//|/|#|about:)", url):
            return m.group(0)
        path, suffix = re.match(r"^([^?#]*)(.*)$", url).groups()
        bare = re.sub(r"^(\./|\.\./)+", "", path)
        for cand in ((root / bare).resolve(), (entry_dir / path).resolve()):
            if cand.is_file() and cand.is_relative_to(root):
                return f"url({quote}/{cand.relative_to(root).as_posix()}{suffix}{quote})"
        if public is not None and (public / bare).is_file():  # e.g. vendor images the build copied
            return f"url({quote}/{bare}{suffix}{quote})"
        if components is not None:
            hit = next(iter(sorted(components.glob(f"*/{bare}"))), None)
            if hit is not None:
                rel = hit.relative_to(components).as_posix()
                if public is not None:
                    out = public / f"{VENDOR_DIR}-assets" / rel
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(hit, out)
                return f"url({quote}/{VENDOR_DIR}-assets/{rel}{suffix}{quote})"
        missing.add(url)
        # Absolute, so the Angular build passes it through (it 404s at runtime, as it did in the legacy app).
        return f"url({quote}/{bare}{suffix}{quote})"

    return re.sub(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""", fix, css), missing


def rewrite_element_selectors(css: str, manifest: MigrationManifest) -> tuple[str, list[str]]:
    """Theme rules that target a legacy directive's element name (`ba-sidebar .x`) must target the new
    component's selector (`app-ba-sidebar .x`, or `aside[appBaSidebar]` for replace: true hosts)."""
    from .analyzer import kebab

    names: dict[str, str] = {}
    for u in manifest.units.values():
        if u.kind not in (UnitKind.DIRECTIVE, UnitKind.COMPONENT) or not u.selector or u.inlined:
            continue
        legacy = kebab(u.name)
        if u.host_tag:
            names[legacy] = f"{u.host_tag}{u.selector}"
        elif not u.selector.startswith("[") and legacy != u.selector:
            names[legacy] = u.selector
    if not names:
        return css, []
    hits: list[str] = []
    pattern = re.compile(r"(?<![\w\-.#:\[=\"'])(" + "|".join(sorted(map(re.escape, names), key=len, reverse=True))
                         + r")(?![\w-])")

    def prelude(m: re.Match) -> str:
        text = m.group(1)
        if text.lstrip().startswith("@"):
            return m.group(0)

        def sub(mm: re.Match) -> str:
            hits.append(mm.group(1))
            return names[mm.group(1)]
        return pattern.sub(sub, text) + "{"

    out = re.sub(r"([^{};]+)\{", prelude, css)
    return out, sorted(set(hits))


# --------------------------------------------------------------------------- #
# Component hosts and legacy element names
# --------------------------------------------------------------------------- #


def hosts_css(manifest: MigrationManifest, source_root: Path) -> str:
    """Angular wraps every component in its host element; AngularJS `replace: true` directives and ui-view
    templates had no wrapper. `display: contents` takes the wrapper out of layout, so the legacy CSS (child
    combinators, flex/grid parents) sees the same box tree."""
    rules = []
    routed = {r.page_unit for u in manifest.units.values() for r in u.routes if r.page_unit}
    routed |= {c.id for u in manifest.units.values() for r in u.routes for c in manifest.units.values()
               if r.controller and c.name == r.controller and c.kind == UnitKind.CONTROLLER}
    for u in sorted(manifest.units.values(), key=lambda x: x.id):
        if not u.selector or u.kind == UnitKind.FILTER or u.inlined or u.selector.startswith("["):
            continue
        src = ""
        for sp in u.spans:
            p = source_root / sp.file
            if p.exists():
                src += p.read_bytes()[sp.start_byte: sp.end_byte].decode("utf-8", "replace")
        if u.id in routed or re.search(r"\breplace\s*:\s*true", src):
            rules.append(u.selector)
    if not rules:
        return ""
    return ("/* ng-migrator: host elements the legacy DOM did not have (replace: true directives, routed views) */\n"
            + ",\n".join(rules) + " {\n  display: contents;\n}\n")


# --------------------------------------------------------------------------- #
# index.html
# --------------------------------------------------------------------------- #


def external_tags(index_html: str) -> list[str]:
    """Stylesheets and scripts the legacy shell loads from other hosts (web fonts, map APIs)."""
    tags = re.findall(r"""<link\b[^>]*\bhref=["'](?:https?:)?//[^"']+["'][^>]*>""", index_html, re.I)
    tags = [t for t in tags if re.search(r"stylesheet", t, re.I)]
    tags += [t + "</script>" for t in re.findall(r"""<script\b[^>]*\bsrc=["'](?:https?:)?//[^"']+["'][^>]*>""", index_html, re.I)
             if "googletagmanager" not in t and "google-analytics" not in t]
    return tags


def add_head_tags(index_path: Path, tags: list[str]) -> list[str]:
    html = index_path.read_text(encoding="utf-8")
    added = []
    for tag in tags:
        url = re.search(r"""(?:href|src)=["']([^"']+)""", tag).group(1)
        if url in html:
            continue
        html = html.replace("</head>", f"  {tag}\n</head>", 1)
        added.append(url)
    if added:
        index_path.write_text(html, encoding="utf-8")
    return added


def update_angular_json(target: Path, styles: list[str], scripts: list[str]) -> None:
    from .scaffolder import read_jsonc, write_json
    path = target / "angular.json"
    cfg = read_jsonc(path)
    for proj in (cfg.get("projects") or {}).values():
        build = ((proj.get("architect") or {}).get("build") or {})
        opts = build.setdefault("options", {})
        keep_styles = [s for s in opts.get("styles", []) if not str(s).startswith((VENDOR_DIR, THEME_DIR))]
        keep_scripts = [s for s in opts.get("scripts", []) if not str(s).startswith(VENDOR_DIR)]
        opts["styles"] = styles + keep_styles
        opts["scripts"] = scripts + keep_scripts
        for conf in (build.get("configurations") or {}).values():
            for b in conf.get("budgets", []) or []:
                if b.get("type") == "initial":  # global vendor libraries are large
                    b["maximumWarning"], b["maximumError"] = "8mb", "16mb"
    write_json(path, cfg)


# --------------------------------------------------------------------------- #
# Stylesheets linked from templates and code
# --------------------------------------------------------------------------- #

_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.I)
_HREF_RE = re.compile(r"""\bhref\s*=\s*(['"])([^'"]*)\1""", re.I)
_REL_STYLESHEET_RE = re.compile(r"""\brel\s*=\s*['"]?\s*stylesheet\b""", re.I)


def stylesheet_links(text: str) -> list[tuple[str, str]]:
    """(tag, href) of each ``<link rel="stylesheet">`` in markup, or in HTML a script builds in a string."""
    out = []
    for tag in _LINK_TAG_RE.findall(text):
        m = _HREF_RE.search(tag)
        if m and _REL_STYLESHEET_RE.search(tag):
            out.append((tag, m.group(2).strip()))
    return out


def is_local_href(href: str) -> bool:
    return bool(href) and not re.match(r"^([a-z][a-z0-9+.-]*:|//|#)", href, re.I) and "{{" not in href and "${" not in href


def resolve_ci(base: Path, rel: str) -> Path | None:
    """Resolve a relative path, matching each segment case-insensitively when the exact name is missing
    (legacy IIS apps write ``../Css/x.css`` and ``../css/x.css`` for the same file)."""
    cur = base
    for part in PurePosixPath(rel).parts:
        if part in ("", ".", "/"):
            continue
        if part == "..":
            cur = cur.parent
            continue
        nxt = cur / part
        if not nxt.exists():
            if not cur.is_dir():
                return None
            nxt = next((c for c in sorted(cur.iterdir()) if c.name.lower() == part.lower()), None)
            if nxt is None:
                return None
        cur = nxt
    return cur if cur.is_file() else None


def _resolve_href(href: str, file_dir: Path, root: Path, source_root: Path) -> Path | None:
    """A legacy <link> href is relative to the page URL, which the template's folder only sometimes matches:
    try the template's folder, then the web root and the source root with the leading ./ and ../ dropped."""
    path = re.match(r"^([^?#]*)", href).group(1)
    bare = re.sub(r"^(\./|\.\./)+", "", path.lstrip("/"))
    bases = [] if path.startswith("/") else [(file_dir, path)]
    for base, rel in bases + [(root, bare), (source_root, bare)]:
        hit = resolve_ci(base, rel)
        if hit is not None and hit.resolve().is_relative_to(root.resolve()):
            return hit
    return None


def _precedence_order(seqs: list[list[str]]) -> list[str]:
    """Merge per-file orders (bootstrap before its customisations) into one, by first appearance otherwise."""
    first: dict[str, int] = {}
    after: dict[str, set[str]] = {}
    for seq in seqs:
        for i, k in enumerate(seq):
            first.setdefault(k, len(first))
            after.setdefault(k, set()).update(j for j in seq[i + 1:] if j != k)
    indeg = {k: 0 for k in first}
    for js in after.values():
        for j in js:
            indeg[j] += 1
    ready = sorted((k for k in first if indeg[k] == 0), key=first.get)
    out: list[str] = []
    while ready:
        k = ready.pop(0)
        out.append(k)
        for j in after.get(k, ()):
            indeg[j] -= 1
            if indeg[j] == 0:
                ready.append(j)
        ready.sort(key=first.get)
    return out + sorted((k for k in first if k not in out), key=first.get)  # contradictory orders


def linked_stylesheets(manifest: MigrationManifest, source_root: Path, root: Path) -> tuple[list[Path], list[str]]:
    """The local stylesheets legacy templates and scripts link with <link rel="stylesheet">, in cascade order,
    and the hrefs that resolve to no file."""
    rels = set(manifest.html_files) | set(manifest.js_files)
    for u in manifest.units.values():
        rels.update(u.template_files)
    seqs: list[list[str]] = []
    found: dict[str, Path] = {}
    missing: set[str] = set()
    for rel in sorted(rels):
        f = source_root / rel
        if not f.is_file():
            continue
        seq = []
        for _tag, href in stylesheet_links(f.read_text(encoding="utf-8", errors="replace")):
            if not is_local_href(href):
                continue
            hit = _resolve_href(href, f.parent, root, source_root)
            if hit is None:
                missing.add(href)
                continue
            key = hit.resolve().relative_to(root.resolve()).as_posix().lower()
            found.setdefault(key, hit)
            seq.append(key)
        if seq:
            seqs.append(list(dict.fromkeys(seq)))
    return [found[k] for k in _precedence_order(seqs)], sorted(missing)


def copy_linked_stylesheets(target: Path, files: list[Path], root: Path) -> tuple[list[str], list[str]]:
    """Copy each stylesheet to src/legacy-theme/linked/<path under the web root>. Its url()s become absolute,
    and the files they name are copied to public/ at the same path. Returns (workspace paths, notes)."""
    out_dir = target / LINKED_DIR
    if out_dir.exists():
        shutil.rmtree(out_dir)
    root_r = root.resolve()
    public = target / "public"
    paths: list[str] = []
    missing: set[str] = set()
    for f in files:
        rel = f.resolve().relative_to(root_r).as_posix()

        def fix(m: re.Match, f=f) -> str:
            quote, url = m.group(1), m.group(2).strip()
            if not url or re.match(r"^(data:|[a-z][a-z0-9+.-]*:|//|/|#)", url, re.I):
                return m.group(0)
            path, suffix = re.match(r"^([^?#]*)(.*)$", url).groups()
            hit = resolve_ci(f.parent, path)
            if hit is not None and hit.resolve().is_relative_to(root_r):
                asset = hit.resolve().relative_to(root_r).as_posix()
                dest = public / asset
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(hit, dest)
                return f"url({quote}/{asset}{suffix}{quote})"
            missing.add(url)
            bare = re.sub(r"^(\./|\.\./)+", "", path)
            return f"url({quote}/{bare}{suffix}{quote})"

        css = re.sub(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""", fix, f.read_text(encoding="utf-8", errors="replace"))
        dest = out_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(css, encoding="utf-8")
        paths.append(f"{LINKED_DIR}/{rel}")
    notes = []
    if missing:
        notes.append("url()s in linked legacy stylesheets that point to no file (kept as absolute paths): "
                     + ", ".join(sorted(missing)[:10]))
    return paths, notes


def strip_linked_stylesheets(html: str, globals_: list[str], exists: Callable[[str], bool]) -> tuple[str, list[str], list[str]]:
    """Component templates: drop <link rel="stylesheet"> tags whose file is now a global stylesheet (matched by
    file name, case-insensitively). Returns (html, dropped hrefs, hrefs of local links whose file is missing);
    ``exists(href)`` says whether a link's file exists next to the component."""
    names = {PurePosixPath(g).name.lower() for g in globals_}
    dropped: list[str] = []
    broken: list[str] = []

    def fix(m: re.Match) -> str:
        tag = m.group(0)
        links = stylesheet_links(tag)
        if not links or not is_local_href(links[0][1]):
            return tag
        href = links[0][1]
        name = PurePosixPath(re.match(r"^([^?#]*)", href).group(1)).name.lower()
        if name in names:
            dropped.append(href)
            return ""
        if not exists(href):
            broken.append(href)
        return tag

    out = _LINK_TAG_RE.sub(fix, html)
    if dropped:
        out = re.sub(r"\A[ \t]*\r?\n", "", out)  # the tag usually sat alone on the first line
    return out, dropped, broken


# --------------------------------------------------------------------------- #
# A servable copy of the legacy app (for the parity check)
# --------------------------------------------------------------------------- #


def url_mode(manifest: MigrationManifest, source_root: Path, components: Path | None) -> str:
    text = ""
    for rel in manifest.js_files:
        p = source_root / rel
        if p.exists():
            text += p.read_text(encoding="utf-8", errors="replace")
    if re.search(r"html5Mode\s*\(\s*(true|\{[^}]*enabled\s*:\s*true)", text):
        return "path"
    m = re.search(r"""hashPrefix\(\s*['"]([^'"]*)['"]""", text)
    if m:
        return "hashbang" if m.group(1) == "!" else "hash"
    ver = _read_json(components / "angular" / ".bower.json").get("version", "") if components else ""
    nums = [int(x) for x in re.findall(r"\d+", ver)[:2]] or [1, 5]
    return "hashbang" if nums >= [1, 6] else "hash"


def legacy_url(base: str, path: str, mode: str) -> str:
    if mode == "path":
        return base.rstrip("/") + path
    return base.rstrip("/") + "/index.html#" + ("!" if mode == "hashbang" else "") + path


def build_legacy_serve(target: Path, source_root: Path, manifest: MigrationManifest, assets: LegacyAssets,
                       components: Path | None) -> str | None:
    """index.html with the build's injection blocks filled (bower files, app scripts, compiled theme).
    The server overlays this folder on the legacy source tree."""
    shell = next((source_root / p for p in ("index.html", "app/index.html") if (source_root / p).exists()), None)
    if shell is None:
        assets.notes.append("no legacy index.html found: the legacy app cannot be served for the parity check")
        return None
    serve = target / SERVE_DIR
    serve.mkdir(parents=True, exist_ok=True)
    html = shell.read_text(encoding="utf-8", errors="replace")
    vroot = target / VENDOR_DIR
    # The legacy app also needs AngularJS and its plugins, which the new app leaves out.
    css_all: list[Path] = []
    js_all: list[Path] = []
    if components is not None:
        css_all, js_all, _ = bower_main_files(
            components, _read_json(vroot / "bower.json") or _read_json(Path(assets.legacy_root) / "bower.json"),
            build_excludes(Path(assets.legacy_root)), include_angular=True)
    css_tags = "\n".join(f'<link rel="stylesheet" href="/{p.relative_to(vroot).as_posix()}">' for p in css_all)
    js_tags = "\n".join(f'<script src="/{p.relative_to(vroot).as_posix()}"></script>' for p in js_all)
    html = re.sub(r"<!--\s*bower:css\s*-->.*?<!--\s*endbower\s*-->", lambda _: css_tags, html, flags=re.S)
    html = re.sub(r"<!--\s*bower:js\s*-->.*?<!--\s*endbower\s*-->", lambda _: js_tags, html, flags=re.S)
    if "inject:js" in html:
        defining = _module_defining_files(manifest, source_root)
        order = sorted(manifest.js_files, key=lambda r: (r not in defining, r))
        tags = "\n".join(f'<script src="/{r}"></script>' for r in order if r.endswith(".js"))
        html = re.sub(r"<!--\s*inject:js\s*-->.*?<!--\s*endinject\s*-->", lambda _: tags, html, count=1, flags=re.S)
    theme = f'<link rel="stylesheet" href="{LEGACY_THEME_URL}">' if assets.theme_css else ""
    if "inject:css" in html:
        html = re.sub(r"<!--\s*inject:css\s*-->.*?<!--\s*endinject\s*-->", lambda _: theme, html, count=1, flags=re.S)
    elif theme:
        html = html.replace("</head>", theme + "\n</head>", 1)
    # Tag what each directive renders (legacy_dom): loaded right after angular.js, before the app's scripts.
    from .legacy_dom import INSTRUMENT_JS, INSTRUMENT_URL

    instrument = f'<script src="{INSTRUMENT_URL}"></script>'
    m = re.search(r'<script[^>]+src="[^"]*/angular(\.min)?\.js"[^>]*>\s*</script>', html)
    if m:
        html = html[:m.end()] + "\n" + instrument + html[m.end():]
    else:
        assets.notes.append("angular.js was not found in the legacy index.html: legacy DOM capture cannot tag directives")
    (serve / INSTRUMENT_URL.lstrip("/")).write_text(INSTRUMENT_JS, encoding="utf-8")
    (serve / "index.html").write_text(html, encoding="utf-8")
    if assets.theme_css:
        shutil.copy2(target / assets.theme_css, serve / LEGACY_THEME_URL.lstrip("/"))
    return f"{SERVE_DIR}/index.html"


def _module_defining_files(manifest: MigrationManifest, source_root: Path) -> set[str]:
    out = set()
    for rel in manifest.js_files:
        p = source_root / rel
        if p.exists() and re.search(r"""angular\s*\.\s*module\s*\(\s*['"][^'"]+['"]\s*,\s*\[""",
                                    p.read_text(encoding="utf-8", errors="replace")):
            out.add(rel)
    return out


# --------------------------------------------------------------------------- #
# The stage
# --------------------------------------------------------------------------- #


def migrate_global_assets(target: Path, manifest: MigrationManifest, *, log=print, install: bool = True) -> LegacyAssets:
    target = target.resolve()
    source_root = Path(manifest.source_root).resolve()
    root = find_legacy_root(source_root)
    assets = LegacyAssets(legacy_root=str(root))

    def run(cmd: list[str], cwd: Path) -> tuple[bool, str]:
        log("$ " + " ".join(cmd))
        try:
            proc = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, env=node_env(), timeout=900)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, str(exc)
        return proc.returncode == 0, proc.stdout + proc.stderr

    components: Path | None = None
    vendor = target / VENDOR_DIR
    if (root / "bower.json").exists():
        if install:
            log("Global assets: installing the legacy bower packages (vendor CSS and scripts)")
            components, notes = bower_install(root, vendor, run, log)
            assets.notes += notes
        elif (vendor / "bower_components").is_dir():
            components = vendor / "bower_components"
    if components is not None:
        bower = _read_json(vendor / "bower.json") or _read_json(root / "bower.json")
        css, js, names = bower_main_files(components, bower, build_excludes(root))
        assets.vendor_css = [p.relative_to(target).as_posix() for p in css]
        assets.vendor_js = [p.relative_to(target).as_posix() for p in js]
        assets.vendor_packages = names
        for sub, dest in vendor_image_copies(root):
            src = components / sub
            if src.is_dir():
                shutil.copytree(src, target / "public" / dest / sub, dirs_exist_ok=True)
                assets.vendor_images.append(f"{dest}/{sub}")

    entry = find_theme_entry(source_root)
    if entry is not None:
        assets.theme_entry = entry.relative_to(source_root).as_posix()
        sass = target / "node_modules" / ".bin" / "sass"
        sass_bin = [str(sass)] if sass.exists() else ["npx", "-y", "sass@1.77"]
        theme, notes = compile_theme(entry, source_root, target, components, sass_bin, log)
        assets.theme_css, assets.notes = theme, assets.notes + notes
        if theme:
            css, renamed = rewrite_element_selectors((target / theme).read_text(encoding="utf-8"), manifest)
            if renamed:
                (target / theme).write_text(css, encoding="utf-8")
                assets.notes.append("theme selectors for legacy elements renamed to the new components: "
                                    + ", ".join(renamed))
    elif any(source_root.rglob("*.less")):
        assets.notes.append("the legacy app uses LESS stylesheets; they are not migrated automatically")

    hosts = hosts_css(manifest, source_root)
    if hosts:
        (target / HOSTS_CSS).parent.mkdir(parents=True, exist_ok=True)
        (target / HOSTS_CSS).write_text(hosts, encoding="utf-8")

    shell = next((source_root / p for p in ("index.html", "app/index.html") if (source_root / p).exists()), None)
    if shell is not None and (target / "src" / "index.html").exists():
        assets.external = external_tags(shell.read_text(encoding="utf-8", errors="replace"))
        add_head_tags(target / "src" / "index.html", assets.external)

    linked, missing = linked_stylesheets(manifest, source_root, root)
    assets.linked_css, notes = copy_linked_stylesheets(target, linked, root)
    assets.notes += notes
    if missing:
        assets.notes.append("stylesheets linked from legacy templates or code that resolve to no file: "
                            + ", ".join(missing[:10]))

    styles = (assets.vendor_css + assets.linked_css + ([assets.theme_css] if assets.theme_css else [])
              + ([HOSTS_CSS] if hosts else []))
    if (target / "angular.json").exists():
        update_angular_json(target, styles, assets.vendor_js)
    assets.legacy_url_mode = url_mode(manifest, source_root, components)
    assets.legacy_index = build_legacy_serve(target, source_root, manifest, assets, components)
    assets.save(target)
    log(f"Global assets: {len(assets.vendor_css)} vendor stylesheet(s), {len(assets.vendor_js)} vendor script(s), "
        f"{len(assets.linked_css)} linked stylesheet(s), theme {'compiled' if assets.theme_css else 'not found'}, "
        f"{len(assets.notes)} note(s)")
    return assets


def scripts_guidance(target: Path) -> str | None:
    """For prompts: which legacy libraries are loaded as globals in the new app."""
    a = LegacyAssets.load(target)
    if a is None or not (a.vendor_packages or a.theme_css or a.linked_css):
        return None
    parts = []
    if a.vendor_packages:
        parts.append("Loaded globally, as in the legacy app (angular.json `scripts`/`styles`): "
                     + ", ".join(f"`{n}`" for n in a.vendor_packages)
                     + ". Use a library's global as the legacy code does (`declare const AmCharts: any;`, "
                       "`declare const $: any;`), creating it in `ngAfterViewInit` and destroying it in `ngOnDestroy`.")
    if a.theme_css:
        parts.append("The legacy theme stylesheet is global. Keep the legacy markup structure and class names exactly "
                     "(including wrapper elements) so it styles the new component the same way; add component "
                     "styles only where the legacy app had them.")
    if a.linked_css:
        parts.append("The stylesheets legacy templates linked themselves are global now: "
                     + ", ".join(f"`{PurePosixPath(p).name}`" for p in a.linked_css)
                     + ". Leave their `<link rel=\"stylesheet\">` tags out of html_code (Angular would try to "
                       "compile them as component styles), and keep the legacy class names they style.")
    return " ".join(parts)
