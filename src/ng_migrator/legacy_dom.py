"""What the legacy app actually renders, per unit, captured at runtime.

A template file says little about the final markup: template functions build HTML in JavaScript,
`replace: true` swaps elements, transclusion moves content, ng-repeat multiplies it. To match the legacy
look exactly, the agent needs the real DOM. Setup serves the legacy app with a small instrumentation script
that tags every element a directive compiles (`data-ngm-unit`), loads every route in headless Chrome, and
saves a cleaned snapshot of each unit's rendered markup to `.ng-migrator/legacy-dom/`. Prompts include it.

The same serializer runs in both apps during the parity check, so the structure of each unit (tags and
classes) can be compared line by line.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path

from .models import MigrationManifest, UnitKind

DOM_DIR = ".ng-migrator/legacy-dom"
INSTRUMENT_URL = "/ngm-instrument.js"
MAX_SNAPSHOT = 7000

# Wraps angular.module(...).directive so each directive tags the elements it compiles. Loaded right after
# angular.js, before the app's own scripts. Components are found by their element name instead.
INSTRUMENT_JS = r"""(function () {
  if (!window.angular || angular.__ngm) return;
  angular.__ngm = true;
  function tag(el, name) {
    if (!el || el.nodeType !== 1) return;
    var cur = el.getAttribute('data-ngm-unit');
    var list = cur ? cur.split(' ') : [];
    if (list.indexOf(name) < 0) { list.push(name); el.setAttribute('data-ngm-unit', list.join(' ')); }
  }
  function annotate(fn) {
    if (angular.isArray(fn)) return fn.slice(0, -1);
    if (fn.$inject) return fn.$inject;
    try { return angular.injector.$$annotate(fn); } catch (e) { return []; }
  }
  function wrap(name, factory) {
    var fn = angular.isArray(factory) ? factory[factory.length - 1] : factory;
    if (typeof fn !== 'function') return factory;
    var deps = annotate(factory);
    return deps.concat([function () {
      var ddo = fn.apply(this, arguments);
      if (typeof ddo === 'function') ddo = { link: ddo };
      if (!ddo || typeof ddo !== 'object') return ddo;
      var compile = ddo.compile, link = ddo.link;
      ddo.compile = function (tEl) {
        try { tag(tEl && tEl[0], name); } catch (e) {}
        if (compile) return compile.apply(this, arguments);
        return link;
      };
      return ddo;
    }]);
  }
  var original = angular.module;
  angular.module = function () {
    var m = original.apply(this, arguments);
    if (m.__ngm) return m;
    m.__ngm = true;
    var directive = m.directive;
    m.directive = function (name, factory) {
      if (angular.isObject(name) && !angular.isArray(name)) {
        angular.forEach(name, function (f, n) { m.directive(n, f); });
        return m;
      }
      return directive.call(m, name, wrap(name, factory));
    };
    return m;
  };
})();
"""

# window.__ngmSerialize(root, labelOf, asFragment): cleaned markup and a tag.class skeleton. Nested units are
# replaced by a placeholder, runs of similar siblings are collapsed, framework noise is dropped.
SERIALIZE_JS = r"""window.__ngmSerialize = function (root, labelOf, fragment) {
  var DROP_ATTR = /^(_ngcontent|_nghost|ng-reflect|ng-version|data-ngm-unit$|ng-star-inserted|ng-|data-ng-|x-ng-)/;
  var DROP_CLASS = /^(ng-scope|ng-isolate-scope|ng-binding|ng-pristine|ng-dirty|ng-valid.*|ng-invalid.*|ng-touched|ng-untouched|ng-not-empty|ng-empty|ng-animate.*|ng-star-inserted|ng-hide-animate)$/;
  var out = [], skel = [];
  function classes(el) { return [].slice.call(el.classList).filter(function (c) { return !DROP_CLASS.test(c); }); }
  function attrs(el) {
    var s = '';
    for (var i = 0; i < el.attributes.length; i++) {
      var a = el.attributes[i];
      if (DROP_ATTR.test(a.name)) continue;
      var v = a.name === 'class' ? classes(el).join(' ') : a.value;
      if (a.name === 'class' && !v) continue;
      if (a.name === 'style' && v.length > 80) v = v.slice(0, 80) + '...';
      if (v.length > 120) v = v.slice(0, 120) + '...';
      s += ' ' + a.name + (v === '' ? '' : '="' + v.replace(/"/g, '&quot;') + '"');
    }
    return s;
  }
  function sig(el) { return el.tagName + '.' + classes(el).join('.'); }
  function text(el) {
    var t = '';
    for (var i = 0; i < el.childNodes.length; i++) if (el.childNodes[i].nodeType === 3) t += el.childNodes[i].textContent;
    t = t.replace(/\s+/g, ' ').trim();
    return t.length > 80 ? t.slice(0, 80) + '...' : t;
  }
  function walk(el, depth, top) {
    if (depth > 14 || out.length > 400) return;
    var tagName = el.tagName.toLowerCase();
    if (tagName === 'script' || tagName === 'style' || tagName === 'noscript') return;
    if (!top && getComputedStyle(el).display === 'none') return;
    var pad = new Array(depth + 1).join('  ');
    var label = top ? null : labelOf(el);
    if (label) { out.push(pad + '<!-- ' + label + ' -->'); skel.push(pad + '[' + label + ']'); return; }
    var cls = classes(el);
    skel.push(pad + tagName + (cls.length ? '.' + cls.join('.') : ''));
    var t = text(el), kids = [].slice.call(el.children);
    if (tagName === 'svg' || tagName === 'canvas') { out.push(pad + '<' + tagName + attrs(el) + '>...</' + tagName + '>'); return; }
    if (!kids.length) { out.push(pad + '<' + tagName + attrs(el) + '>' + t + '</' + tagName + '>'); return; }
    out.push(pad + '<' + tagName + attrs(el) + '>' + t);
    children(kids, depth + 1);
    out.push(pad + '</' + tagName + '>');
  }
  function children(kids, depth) {
    var i = 0;
    while (i < kids.length) {
      var j = i;
      while (j + 1 < kids.length && sig(kids[j + 1]) === sig(kids[i])) j++;
      var run = j - i + 1;
      if (run > 3) {
        walk(kids[i], depth); walk(kids[i + 1], depth);
        out.push(new Array(depth + 1).join('  ') + '<!-- ... ' + (run - 2) + ' more like the one above -->');
        skel.push(new Array(depth + 1).join('  ') + '...x' + (run - 2));
      } else {
        for (var k = i; k <= j; k++) walk(kids[k], depth);
      }
      i = j + 1;
    }
  }
  if (fragment) children([].slice.call(root.children), 0); else walk(root, 0, true);
  return { html: out.join('\n'), skeleton: skel.join('\n') };
};
"""


def legacy_labels(manifest: MigrationManifest) -> dict[str, str]:
    """Label the legacy page uses for a unit (directive name, ctrl:Name, component tag) -> unit id."""
    from .analyzer import kebab

    out: dict[str, str] = {}
    for uid, u in sorted(manifest.units.items()):
        if u.inlined:
            continue
        if u.kind == UnitKind.DIRECTIVE and u.has_view or u.kind == UnitKind.DIRECTIVE and (u.template_files or u.inline_template):
            out[u.name] = uid
        elif u.kind == UnitKind.COMPONENT:
            out["tag:" + kebab(u.name)] = uid
        elif u.kind == UnitKind.CONTROLLER:
            out["ctrl:" + u.name] = uid
    return out


def new_labels(manifest: MigrationManifest) -> dict[str, str]:
    """Selector in the new app -> unit id (element selectors and attribute selectors)."""
    out: dict[str, str] = {}
    for uid, u in sorted(manifest.units.items()):
        if u.selector and u.kind != UnitKind.FILTER and not u.inlined and (u.has_view or u.template_files or u.inline_template
                                                                           or u.kind in (UnitKind.COMPONENT, UnitKind.CONTROLLER, UnitKind.PAGE)):
            out[u.selector] = uid
    return out


def legacy_probe_js(labels: dict[str, str]) -> str:
    """JS returning {label: {html, skeleton}} for the first instance of every unit on the current legacy page,
    plus '__page__' for the route's view (the innermost filled ui-view / ng-view)."""
    return SERIALIZE_JS + r"""
(function (labels) {
  function labelOf(el) {
    var names = (el.getAttribute('data-ngm-unit') || '').split(' ');
    for (var i = 0; i < names.length; i++) if (labels[names[i]]) return names[i];
    var c = el.getAttribute('ng-controller');
    if (c) { c = 'ctrl:' + c.split(' as ')[0].trim(); if (labels[c]) return c; }
    var t = 'tag:' + el.tagName.toLowerCase();
    return labels[t] ? t : null;
  }
  var out = {};
  var all = document.querySelectorAll('body *');
  for (var i = 0; i < all.length; i++) {
    var l = labelOf(all[i]);
    if (l && !out[l]) out[l] = window.__ngmSerialize(all[i], labelOf, false);
  }
  var views = [].slice.call(document.querySelectorAll('[ui-view], ui-view, [ng-view], ng-view')).filter(function (v) { return v.children.length; });
  if (views.length) out.__page__ = window.__ngmSerialize(views[views.length - 1], labelOf, true);
  return out;
})(""" + json.dumps({k: 1 for k in labels}) + ")"


def new_probe_js(labels: dict[str, str]) -> str:
    """JS returning {selector: {html, skeleton, box}} for the first instance of every unit in the new app."""
    return SERIALIZE_JS + r"""
(function (labels) {
  var sels = Object.keys(labels);
  function labelOf(el) {
    var tag = el.tagName.toLowerCase();
    for (var i = 0; i < sels.length; i++) {
      var s = sels[i];
      if (s.charAt(0) === '[') { if (el.hasAttribute(s.slice(1, -1).toLowerCase())) return s; }
      else if (tag === s) return s;
    }
    return null;
  }
  function box(el) {
    var r = el.getBoundingClientRect();
    if (getComputedStyle(el).display === 'contents' || (r.width === 0 && r.height === 0)) {
      var x1 = 1e9, y1 = 1e9, x2 = -1e9, y2 = -1e9;
      [].slice.call(el.children).forEach(function (c) { var q = c.getBoundingClientRect();
        if (q.width || q.height) { x1 = Math.min(x1, q.left); y1 = Math.min(y1, q.top); x2 = Math.max(x2, q.right); y2 = Math.max(y2, q.bottom); } });
      if (x2 < x1) return null;
      return { x: x1 + scrollX, y: y1 + scrollY, w: x2 - x1, h: y2 - y1 };
    }
    return { x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height };
  }
  var out = {};
  var all = document.querySelectorAll('body *');
  for (var i = 0; i < all.length; i++) {
    var l = labelOf(all[i]);
    if (l && !out[l]) {
      var host = all[i], frag = getComputedStyle(host).display === 'contents' && !host.hasAttribute(l.slice(1, -1).toLowerCase());
      var s = window.__ngmSerialize(host, labelOf, frag);
      s.box = box(host);
      out[l] = s;
    }
  }
  return out;
})(""" + json.dumps({k: 1 for k in labels}) + ")"


def boxes_js(labels: dict[str, str]) -> str:
    """Boxes of every unit instance in the new app (page coordinates), for mapping screen differences."""
    return r"""(function (sels) {
  var out = [];
  function box(el) {
    var r = el.getBoundingClientRect();
    if (getComputedStyle(el).display === 'contents' || (r.width === 0 && r.height === 0)) {
      var x1 = 1e9, y1 = 1e9, x2 = -1e9, y2 = -1e9;
      [].slice.call(el.children).forEach(function (c) { var q = c.getBoundingClientRect();
        if (q.width || q.height) { x1 = Math.min(x1, q.left); y1 = Math.min(y1, q.top); x2 = Math.max(x2, q.right); y2 = Math.max(y2, q.bottom); } });
      return x2 < x1 ? null : { x: x1 + scrollX, y: y1 + scrollY, w: x2 - x1, h: y2 - y1 };
    }
    return { x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height };
  }
  sels.forEach(function (s) {
    var q = s.charAt(0) === '[' ? '[' + s.slice(1, -1).toLowerCase() + ']' : s;
    [].slice.call(document.querySelectorAll(q)).forEach(function (el) { var b = box(el); if (b && b.w > 4 && b.h > 4) { b.label = s; out.push(b); } });
  });
  return out;
})(""" + json.dumps(sorted(labels)) + ")"


def source_fingerprint(manifest: MigrationManifest) -> str:
    root = Path(manifest.source_root)
    h = hashlib.sha1()
    for rel in sorted(manifest.js_files + manifest.html_files):
        p = root / rel
        if p.exists():
            st = p.stat()
            h.update(f"{rel}:{st.st_size}:{int(st.st_mtime)}".encode())
    return h.hexdigest()


def _safe(uid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", uid)


def snapshot(target: Path, uid: str) -> str | None:
    p = target / DOM_DIR / f"{_safe(uid)}.html"
    return p.read_text(encoding="utf-8") if p.exists() else None


async def capture_legacy_dom(target: Path, manifest: MigrationManifest, log=print) -> str:
    """Load every legacy route and save each unit's rendered markup. Returns a one-line note."""
    from .legacy_assets import SERVE_DIR, VENDOR_DIR, LegacyAssets, legacy_url
    from .parity import visit_page
    from .smoke import Chrome, StaticServer, find_chrome, route_checks

    if sys.platform == "win32":
        return "legacy DOM capture skipped: not supported on Windows yet"
    chrome = find_chrome()
    assets = LegacyAssets.load(target)
    if chrome is None or assets is None or not assets.legacy_index:
        return "legacy DOM capture skipped: needs Chrome and a servable legacy app"
    out_dir = target / DOM_DIR
    index_path = out_dir / "index.json"
    fp = source_fingerprint(manifest)
    if index_path.exists() and json.loads(index_path.read_text(encoding="utf-8")).get("source") == fp:
        return "legacy DOM snapshots are up to date"
    out_dir.mkdir(parents=True, exist_ok=True)
    labels = legacy_labels(manifest)
    probe = legacy_probe_js(labels)
    checks = route_checks(manifest)
    roots = [target / SERVE_DIR, target / VENDOR_DIR, Path(manifest.source_root), target / "public"]
    captured: dict[str, dict] = {}
    sem = asyncio.Semaphore(3)
    with StaticServer(roots) as server:
        async with Chrome(chrome) as browser:
            async def one(check):
                async with sem:
                    page = await visit_page(browser, legacy_url(server.base_url, check.path, assets.legacy_url_mode),
                                            "legacy", probes={"dom": probe})
                    return check, page.extra.get("dom") or {}

            for check, found in await asyncio.gather(*(one(c) for c in checks)):
                for label, snap in sorted(found.items()):
                    uid = check.unit_id if label == "__page__" else labels.get(label)
                    if not uid or uid in captured or not snap.get("html"):
                        continue
                    captured[uid] = {"route": check.path, **snap}
    for uid, snap in captured.items():
        html = snap["html"]
        if len(html) > MAX_SNAPSHOT:
            html = html[:MAX_SNAPSHOT] + "\n<!-- ... truncated -->"
        (out_dir / f"{_safe(uid)}.html").write_text(f"<!-- legacy route {snap['route']} -->\n{html}\n", encoding="utf-8")
        (out_dir / f"{_safe(uid)}.skeleton.txt").write_text(snap["skeleton"], encoding="utf-8")
    index_path.write_text(json.dumps({"source": fp, "units": {u: s["route"] for u, s in sorted(captured.items())}},
                                     indent=1), encoding="utf-8")
    views = [u for u in manifest.units.values() if u.selector and not u.inlined and u.kind != UnitKind.FILTER]
    note = f"legacy DOM captured for {len(captured)} of {len(views)} view unit(s)"
    log(note)
    return note
