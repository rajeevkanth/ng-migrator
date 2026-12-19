"""Parity check: the legacy app and the migrated app side by side, route by route.

Both apps are served locally and every legacy leaf route is loaded in headless Chrome in each. For every
route the check records:

- a screenshot of each app and a diff image, plus the share of the screen that differs;
- text the legacy page shows that the new page does not;
- elements with the same text whose look differs (font size/weight, colour, background, horizontal
  position, width), attributed to the new component that renders them;
- kinds of content that disappeared (charts, tables, form controls, images, icons, buttons);
- console errors and failed requests that only the new app has.

Everything goes to PARITY.md. Concrete, fixable differences also come back as repair tasks for the unit
that renders them (one parity round per unit), so the agent can bring the markup back in line.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .legacy_assets import SERVE_DIR, VENDOR_DIR, LegacyAssets, legacy_url
from .models import MigrationManifest, UnitKind
from .smoke import Chrome, RouteCheck, StaticServer, _remote_text, dist_dir, find_chrome, route_checks

PARITY_MD = "PARITY.md"
SHOTS_DIR = ".ng-migrator/parity"
VIEWPORT = (1440, 900)  # the primary viewport: text, style and structure are compared here
VIEWPORTS = [(1440, 900), (1920, 1080), (768, 1024), (375, 812)]  # screenshots and visual diffs
VIEWPORT_SETTLE_S = 1.5
MAX_SHOT_H = 6000
UNIT_VISUAL_SHARE = 0.15  # a unit whose box differs this much (at any viewport) gets a repair
STRUCTURE_RATIO = 0.7  # legacy vs new skeleton similarity below this is a repair
PARALLEL = 3
MIN_WAIT = {"legacy": 8.0, "new": 8.0}  # apps often hold a preloader for several seconds (the new one copies it)
STABLE_S = 2.0
MAX_WAIT_S = 25.0
MAX_LINES_PER_UNIT = 30

PROBE = r"""(() => {
  // Visible: has a box, is not hidden, and no ancestor with overflow clipping cuts it away entirely.
  const vis = el => { const r = el.getBoundingClientRect(); if (r.width < 1 || r.height < 1) return false;
    const s = getComputedStyle(el); if (s.visibility === 'hidden' || s.display === 'none' || +s.opacity <= 0.05) return false;
    for (let a = el.parentElement; a && a !== document.body; a = a.parentElement) {
      const as = getComputedStyle(a);
      if (+as.opacity <= 0.05) return false;
      if (as.overflow === 'visible' && as.overflowX === 'visible' && as.overflowY === 'visible') continue;
      const q = a.getBoundingClientRect();
      if (Math.min(r.right, q.right) - Math.max(r.left, q.left) < 1 || Math.min(r.bottom, q.bottom) - Math.max(r.top, q.top) < 1) return false;
    }
    return true; };
  // Legacy units around an element (innermost first): directives tagged by the instrumentation, ng-controller, custom tags.
  const unitsOf = el => { const out = [];
    for (let e = el; e && e !== document.body; e = e.parentElement) {
      for (const n of (e.getAttribute('data-ngm-unit') || '').split(' ')) if (n) out.push(n);
      const c = e.getAttribute('ng-controller'); if (c) out.push('ctrl:' + c.split(' as ')[0].trim());
      if (e.tagName.includes('-')) out.push('tag:' + e.tagName.toLowerCase());
    } return out; };
  const bgOf = el => { for (let e = el; e; e = e.parentElement) { const b = getComputedStyle(e).backgroundColor;
    if (b && b !== 'transparent' && !/rgba\(.*,\s*0\)$/.test(b)) return b; } return 'rgb(255, 255, 255)'; };
  const els = [], vtext = [];
  for (const el of document.querySelectorAll('body *')) {
    if (els.length >= 800) break;
    if (['SCRIPT', 'STYLE', 'NOSCRIPT'].includes(el.tagName)) continue;
    const own = [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').replace(/\s+/g, ' ').trim();
    if (!own || !vis(el)) continue;
    vtext.push(own);
    if (own.length > 80) continue;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    const owners = []; for (let e = el; e && e !== document.body; e = e.parentElement) if (e.tagName.includes('-')) owners.push(e.tagName.toLowerCase());
    els.push({ t: own, tag: el.tagName.toLowerCase(), x: Math.round(r.left + scrollX), y: Math.round(r.top + scrollY),
      w: Math.round(r.width), h: Math.round(r.height), fs: s.fontSize, fw: s.fontWeight, c: s.color, bg: bgOf(el),
      ff: s.fontFamily.split(',')[0].replace(/["']/g, '').trim(), owners, units: unitsOf(el) });
  }
  const n = sel => [...document.querySelectorAll(sel)].filter(vis).length;
  return { els, text: (document.body.innerText || '').replace(/\s+/g, ' ').trim(), vtext: vtext.join(' ').replace(/\s+/g, ' '),
    height: document.documentElement.scrollHeight,
    counts: { charts: n('canvas, svg, .amcharts-chart-div, .ct-chart, .morris-chart, .leaflet-container'),
      tables: n('table'), rows: n('tr'), 'form controls': n('input, select, textarea'), buttons: n('button, .btn'),
      images: n('img'), icons: n('i[class], .icon, [class*="ion-"], [class*="fa-"]'), links: n('a[href]') } };
})()"""

# Same page, same pixels: seeded Math.random, a fixed (but advancing) clock, no CSS transitions/animations.
DETERMINISTIC_JS = r"""(function () {
  var seed = 42;
  Math.random = function () { seed = (seed * 16807) % 2147483647; return (seed - 1) / 2147483646; };
  var D = Date, t0 = D.UTC(2026, 0, 15, 10, 0, 0), start = D.now();
  function F() {
    if (!(this instanceof F)) return new D(F.now()).toString();
    var a = [].slice.call(arguments);
    return a.length ? new (Function.prototype.bind.apply(D, [null].concat(a)))() : new D(F.now());
  }
  F.now = function () { return t0 + (D.now() - start); };
  F.UTC = D.UTC; F.parse = D.parse; F.prototype = D.prototype;
  window.Date = F;
  var css = '*,*::before,*::after{transition:none!important;animation-duration:0s!important;' +
    'animation-delay:0s!important;caret-color:transparent!important;scroll-behavior:auto!important}';
  function add() { var st = document.createElement('style'); st.textContent = css; (document.head || document.documentElement).appendChild(st); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', add); else add();
})();"""

# Diff two full-page screenshots without stretching (canvas = the larger of both). With unit boxes, also the
# share of each unit's box that changed (smallest boxes claim their pixels first, so a parent is not blamed
# for a child's difference) and a legacy | new | diff crop for the units over the threshold.
DIFF_JS = r"""(async (a, b, boxes, threshold) => {
  const load = s => new Promise((ok, bad) => { const i = new Image(); i.onload = () => ok(i); i.onerror = bad; i.src = s; });
  const [A, B] = await Promise.all([load(a), load(b)]);
  const W = Math.max(A.width, B.width), H = Math.max(A.height, B.height);
  const c = document.createElement('canvas'); c.width = W; c.height = H;
  const x = c.getContext('2d');
  x.fillStyle = '#fff'; x.fillRect(0, 0, W, H); x.drawImage(A, 0, 0); const da = x.getImageData(0, 0, W, H).data;
  x.fillRect(0, 0, W, H); x.drawImage(B, 0, 0); const db = x.getImageData(0, 0, W, H).data;
  const out = x.createImageData(W, H), mask = new Uint8Array(W * H); let changed = 0;
  for (let p = 0, i = 0; p < W * H; p++, i += 4) {
    const d = (Math.abs(da[i] - db[i]) + Math.abs(da[i + 1] - db[i + 1]) + Math.abs(da[i + 2] - db[i + 2])) / 3;
    const g = (da[i] + da[i + 1] + da[i + 2]) / 3 * 0.35 + 140;
    if (d > 40) { changed++; mask[p] = 1; out.data[i] = 230; out.data[i + 1] = 30; out.data[i + 2] = 30; }
    else { out.data[i] = g; out.data[i + 1] = g; out.data[i + 2] = g; }
    out.data[i + 3] = 255;
  }
  x.putImageData(out, 0, 0);
  const diff = c.toDataURL('image/png');
  const units = {};
  const sorted = (boxes || []).slice().sort((p, q) => p.w * p.h - q.w * q.h);
  for (const bx of sorted) {
    const x0 = Math.max(0, Math.floor(bx.x)), y0 = Math.max(0, Math.floor(bx.y));
    const x1 = Math.min(W, Math.ceil(bx.x + bx.w)), y1 = Math.min(H, Math.ceil(bx.y + bx.h));
    if (x1 <= x0 || y1 <= y0) continue;
    let n = 0;
    for (let yy = y0; yy < y1; yy++) for (let p = yy * W + x0, e = yy * W + x1; p < e; p++) if (mask[p] === 1) { n++; mask[p] = 2; }
    const u = units[bx.label] || (units[bx.label] = { changed: 0, area: 0, box: null });
    u.changed += n; u.area += (x1 - x0) * (y1 - y0);
    if (!u.box || (x1 - x0) * (y1 - y0) > u.box.w * u.box.h) u.box = { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
  }
  const crops = {};
  for (const [label, u] of Object.entries(units)) {
    u.share = u.area ? u.changed / u.area : 0;
    if (u.share < threshold || u.area < 2000) continue;
    const bx = u.box, h = Math.min(bx.h, 1500), cc = document.createElement('canvas');
    cc.width = bx.w * 3 + 16; cc.height = h;
    const cx = cc.getContext('2d'); cx.fillStyle = '#fff'; cx.fillRect(0, 0, cc.width, h);
    cx.drawImage(A, bx.x, bx.y, bx.w, h, 0, 0, bx.w, h);
    cx.drawImage(B, bx.x, bx.y, bx.w, h, bx.w + 8, 0, bx.w, h);
    cx.drawImage(c, bx.x, bx.y, bx.w, h, bx.w * 2 + 16, 0, bx.w, h);
    crops[label] = cc.toDataURL('image/png');
  }
  return { changed: changed / (W * H), diff, units, crops };
})"""


@dataclass
class PageVisit:
    probe: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    shots: dict[str, bytes] = field(default_factory=dict)  # "1440x900" -> full-page PNG
    boxes: dict[str, list[dict]] = field(default_factory=dict)  # viewport -> unit boxes (when asked for)
    extra: dict = field(default_factory=dict)  # name -> result of each extra probe (first viewport)


@dataclass
class Finding:
    kind: str  # error | missing text | style | missing content | visual | structure
    detail: str
    unit_id: str | None = None
    actionable: bool = True


@dataclass
class RouteParity:
    route: RouteCheck
    changed: dict[str, float] = field(default_factory=dict)  # viewport -> share of the full page that differs
    text_match: float = 1.0
    heights: tuple[int, int] = (0, 0)
    findings: list[Finding] = field(default_factory=list)
    legacy_errors: list[str] = field(default_factory=list)
    new_errors: list[str] = field(default_factory=list)
    shots: dict[str, str] = field(default_factory=dict)
    crops: dict[str, str] = field(default_factory=dict)  # unit id -> crop image of its worst viewport


# --------------------------------------------------------------------------- #
# Browser
# --------------------------------------------------------------------------- #


def vp_key(vp: tuple[int, int]) -> str:
    return f"{vp[0]}x{vp[1]}"


async def visit_page(chrome: Chrome, url: str, which: str, probes: dict[str, str] | None = None,
                     viewports: list[tuple[int, int]] | None = None, boxes: str | None = None,
                     deterministic: bool = True) -> PageVisit:
    """Load a page deterministically, wait until it settles, run the probes at the first viewport, then take a
    full-page screenshot (and unit boxes, if `boxes` is given) at every viewport."""
    viewports = viewports or [VIEWPORT]
    page = PageVisit()
    errors = page.errors
    target = (await chrome.send("Target.createTarget", {"url": "about:blank"}))["targetId"]
    session = (await chrome.send("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]

    def on_event(method: str, params: dict) -> None:
        if method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "assert"):
            errors.append(" ".join(_remote_text(a) for a in params.get("args", []))[:300])
        elif method == "Runtime.exceptionThrown":
            d = params.get("exceptionDetails", {})
            errors.append((_remote_text(d.get("exception", {})) or d.get("text", "uncaught exception"))[:300])
        elif method == "Network.responseReceived":
            resp = params.get("response", {})
            if resp.get("status", 200) >= 400 and not re.search(r"googletagmanager|google-analytics|favicon", resp.get("url", "")):
                where = re.sub(r"^https?://127\.0\.0\.1:\d+", "", resp.get("url", ""))[:200]
                errors.append(f"HTTP {resp.get('status')} {where}")

    async def evaluate(expr: str):
        r = await chrome.send("Runtime.evaluate", {"expression": expr, "returnByValue": True}, session=session)
        return r.get("result", {}).get("value")

    async def metrics(vp: tuple[int, int]) -> None:
        await chrome.send("Emulation.setDeviceMetricsOverride", {"width": vp[0], "height": vp[1],
                          "deviceScaleFactor": 1, "mobile": vp[0] < 600}, session=session)

    chrome.listeners[session] = [on_event]
    try:
        for domain in ("Runtime.enable", "Network.enable", "Page.enable"):
            await chrome.send(domain, session=session)
        if deterministic:
            await chrome.send("Page.addScriptToEvaluateOnNewDocument", {"source": DETERMINISTIC_JS}, session=session)
        await metrics(viewports[0])
        await chrome.send("Page.navigate", {"url": url}, session=session)
        waited, last, stable = 0.0, None, 0.0
        sig = "document.body ? document.body.innerText.length + ':' + document.getElementsByTagName('*').length : ''"
        while waited < MAX_WAIT_S:
            await asyncio.sleep(0.5)
            waited += 0.5
            cur = await evaluate(sig)
            stable = stable + 0.5 if cur == last else 0.0
            last = cur
            if waited >= MIN_WAIT[which] and stable >= STABLE_S:
                break
        page.probe = await evaluate(PROBE) or {}
        for name, js in (probes or {}).items():
            try:
                page.extra[name] = await evaluate(js)
            except Exception as exc:
                errors.append(f"parity probe {name} failed: {exc}")
        for i, vp in enumerate(viewports):
            if i:
                await metrics(vp)
                await asyncio.sleep(VIEWPORT_SETTLE_S)
            if boxes:
                page.boxes[vp_key(vp)] = await evaluate(boxes) or []
            height = await evaluate("Math.max(document.documentElement.scrollHeight, "
                                    "document.body ? document.body.scrollHeight : 0)") or vp[1]
            height = max(min(int(height), MAX_SHOT_H), vp[1])
            img = await chrome.send("Page.captureScreenshot", {
                "format": "png", "captureBeyondViewport": True,
                "clip": {"x": 0, "y": 0, "width": vp[0], "height": height, "scale": 1}}, session=session)
            page.shots[vp_key(vp)] = base64.b64decode(img["data"])
    except Exception as exc:  # the page or the protocol failed
        errors.append(f"parity check failed to load the page: {exc}")
    finally:
        chrome.listeners.pop(session, None)
        chrome.dialogs.pop(session, None)
        try:
            await chrome.send("Target.closeTarget", {"targetId": target}, timeout=10)
        except Exception:
            pass
    return page


def _b64png(data: str) -> bytes:
    data = (data or "").split(",", 1)[-1]
    return base64.b64decode(data) if data else b""


async def diff_images(chrome: Chrome, a: bytes, b: bytes, boxes: list[dict] | None = None,
                      threshold: float = 1.0) -> dict:
    """{changed, diff (PNG bytes), units: {label: {share, changed, area, box}}, crops: {label: PNG bytes}}."""
    if not a or not b:
        return {"changed": 1.0, "diff": b"", "units": {}, "crops": {}}
    target = (await chrome.send("Target.createTarget", {"url": "about:blank"}))["targetId"]
    session = (await chrome.send("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
    try:
        expr = (f"{DIFF_JS}('data:image/png;base64,{base64.b64encode(a).decode()}', "
                f"'data:image/png;base64,{base64.b64encode(b).decode()}', {json.dumps(boxes or [])}, {threshold})")
        r = await chrome.send("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True},
                              session=session, timeout=180)
        v = r.get("result", {}).get("value") or {}
        return {"changed": float(v.get("changed", 1.0)), "diff": _b64png(v.get("diff", "")),
                "units": v.get("units") or {}, "crops": {k: _b64png(d) for k, d in (v.get("crops") or {}).items()}}
    finally:
        try:
            await chrome.send("Target.closeTarget", {"targetId": target}, timeout=10)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Comparison
# --------------------------------------------------------------------------- #


def _rgb(c: str) -> tuple[float, ...]:
    nums = [float(x) for x in re.findall(r"[\d.]+", c or "")]
    return tuple(nums[:3]) if len(nums) >= 3 else (0.0, 0.0, 0.0)


def _dist(a: str, b: str) -> float:
    return sum((x - y) ** 2 for x, y in zip(_rgb(a), _rgb(b))) ** 0.5


def _weight(w: str) -> int:
    return {"normal": 400, "bold": 700}.get(str(w), int(w) if str(w).isdigit() else 400)


def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", t).strip().lower()


def _dynamic(t: str) -> bool:
    """Text that changes on every load (numbers, percentages, times, dates)."""
    return bool(re.fullmatch(r"[\d\s.,:%$€£+\-/()]*(am|pm)?", t.strip().lower())) or len(t.strip()) < 2


def _lum(c: str) -> float:
    def ch(v: float) -> float:
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = _rgb(c)
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast(fg: str, bg: str) -> float:
    """WCAG contrast ratio of two CSS colours (1 = invisible, 21 = black on white)."""
    a, b = sorted((_lum(fg), _lum(bg)), reverse=True)
    return round((a + 0.05) / (b + 0.05), 2)


def compare(route: RouteCheck, old: dict, new: dict, old_errors: list[str], new_errors: list[str],
            owners: dict[str, str], legacy_units: dict[str, str] | None = None) -> RouteParity:
    res = RouteParity(route=route, heights=(old.get("height", 0), new.get("height", 0)))
    res.legacy_errors = sorted(set(old_errors))
    res.new_errors = sorted(set(new_errors))
    route_unit = route.unit_id

    def owner(el: dict) -> str | None:
        return next((owners[t] for t in el.get("owners", []) if t in owners), route_unit)

    legacy_norm = {_norm(e) for e in old_errors}
    for e in res.new_errors:
        if _norm(e) not in legacy_norm:
            res.findings.append(Finding("error", f"only in the new app: {e}", route_unit))

    old_text, new_text = _norm(old.get("text", "")), _norm(new.get("text", ""))
    ow, nw = set(re.findall(r"[a-z]{3,}", old_text)), set(re.findall(r"[a-z]{3,}", new_text))
    res.text_match = round(len(ow & nw) / len(ow), 2) if ow else 1.0
    # Text the legacy page shows that the new page does not show: absent, or present but hidden (clipped by a
    # zero-height container, invisible). Blamed on the legacy unit that rendered it, when known.
    new_visible = _norm(new.get("vtext", "")) if "vtext" in new else new_text
    legacy_units = legacy_units or {}
    missing: list[str] = []
    for el in old.get("els", []):
        t = el["t"]
        if _dynamic(t) or _norm(t) in new_visible or t in missing:
            continue
        missing.append(t)
        unit = next((legacy_units[n] for n in el.get("units", []) if n in legacy_units), route_unit)
        if len(missing) <= 25:
            how = ("is in the new page but not visible (hidden, or clipped by a container with no height)"
                   if _norm(t) in new_text else "is not in the new page")
            res.findings.append(Finding("missing text", f'"{t}" is shown by the legacy page but {how}', unit))

    # Same text in both: compare how it looks (n-th occurrence matches n-th occurrence).
    by_text: dict[str, list[dict]] = {}
    for el in new.get("els", []):
        by_text.setdefault(_norm(el["t"]), []).append(el)
    seen: dict[str, int] = {}
    styled: set[tuple] = set()
    for el in old.get("els", []):
        key = _norm(el["t"])
        if _dynamic(el["t"]) or key not in by_text:
            continue
        i = seen.get(key, 0)
        seen[key] = i + 1
        if i >= len(by_text[key]):
            continue
        nu = by_text[key][i]
        diffs = []
        if abs(float(el["fs"].rstrip("px") or 0) - float(nu["fs"].rstrip("px") or 0)) > 1:
            diffs.append(f"font-size {el['fs']} -> {nu['fs']}")
        if abs(_weight(el["fw"]) - _weight(nu["fw"])) >= 200:
            diffs.append(f"font-weight {el['fw']} -> {nu['fw']}")
        if el["ff"].lower() != nu["ff"].lower():
            diffs.append(f"font {el['ff']} -> {nu['ff']}")
        old_c, new_c = contrast(el["c"], el["bg"]), contrast(nu["c"], nu["bg"])
        if old_c >= 3 and new_c < 2:
            diffs.append(f"unreadable: text/background contrast {old_c} -> {new_c}")
        if _dist(el["c"], nu["c"]) > 60:
            diffs.append(f"color {el['c']} -> {nu['c']}")
        if _dist(el["bg"], nu["bg"]) > 60:
            diffs.append(f"background {el['bg']} -> {nu['bg']}")
        if abs(el["x"] - nu["x"]) > 40:
            diffs.append(f"left edge {el['x']}px -> {nu['x']}px")
        if el["w"] > 20 and abs(el["w"] - nu["w"]) / el["w"] > 0.3:
            diffs.append(f"width {el['w']}px -> {nu['w']}px")
        if diffs:
            unit = owner(nu)
            sig = (unit, key, tuple(d.split(" ")[0] for d in diffs))
            if sig in styled:
                continue
            styled.add(sig)
            res.findings.append(Finding("style", f'"{el["t"][:50]}" (<{el["tag"]}> in the legacy page, <{nu["tag"]}> in '
                                        f'the new one): {", ".join(diffs)}', unit))

    oc, nc = old.get("counts", {}), new.get("counts", {})
    for k, v in oc.items():
        n = nc.get(k, 0)
        if v >= 2 and n < v * 0.5 or v >= 1 and n == 0 and k in ("charts", "tables"):
            res.findings.append(Finding("missing content", f"{k}: {v} in the legacy page, {n} in the new one", route_unit))
    return res


# --------------------------------------------------------------------------- #
# Running it
# --------------------------------------------------------------------------- #


def _owners_by_selector(manifest: MigrationManifest) -> dict[str, str]:
    return {u.selector: uid for uid, u in manifest.units.items()
            if u.selector and not u.selector.startswith("[") and u.kind != UnitKind.FILTER}


def _slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", path.strip("/")) or "root"


def skeleton_lines(skeleton: str, label_to_uid: dict[str, str]) -> list[str]:
    """Comparable skeleton lines: nested units by unit id, custom host elements as `host`, runs as `...`."""
    out = []
    for line in (skeleton or "").splitlines():
        t = line.strip()
        if not t:
            continue
        if t.startswith("[") and t.endswith("]"):
            t = f"[{label_to_uid.get(t[1:-1], t[1:-1])}]"
        elif t.startswith("...x"):
            t = "..."
        else:
            tag, _, cls = t.partition(".")
            t = ("host" if "-" in tag else tag) + ("." + cls if cls else "")
        out.append(t)
    return out


def compare_structure(route: RouteCheck, legacy_dom: dict, new_dom: dict, legacy_labels: dict[str, str],
                      new_labels: dict[str, str]) -> list[Finding]:
    """Tags and classes each unit renders, legacy vs new (first instance on the page)."""
    old_by_uid: dict[str, list[str]] = {}
    for label, snap in (legacy_dom or {}).items():
        uid = route.unit_id if label == "__page__" else legacy_labels.get(label)
        if uid and isinstance(snap, dict) and uid not in old_by_uid:
            old_by_uid[uid] = skeleton_lines(snap.get("skeleton", ""), legacy_labels)
    findings = []
    for sel, snap in sorted((new_dom or {}).items()):
        uid = new_labels.get(sel)
        old = old_by_uid.get(uid or "")
        if not uid or old is None or len(old) < 3 or not isinstance(snap, dict):
            continue
        new = skeleton_lines(snap.get("skeleton", ""), new_labels)
        ratio = difflib.SequenceMatcher(None, old, new, autojunk=False).ratio()
        if ratio >= STRUCTURE_RATIO:
            continue
        diff = [d for d in difflib.unified_diff(old, new, "legacy", "new", n=1, lineterm="")][2:]
        excerpt = "\n".join("    " + d for d in diff[:24]) + ("\n    ..." if len(diff) > 24 else "")
        findings.append(Finding("structure", f"the markup differs from what the legacy app rendered ({ratio:.0%} "
                                f"alike; tag.class per element, `-` legacy, `+` new):\n{excerpt}", uid))
    return findings


async def run_parity(target: Path, manifest: MigrationManifest,
                     backend: str | None = None) -> tuple[list[RouteParity] | None, str]:
    from .legacy_dom import boxes_js, legacy_labels, legacy_probe_js, new_labels, new_probe_js

    if sys.platform == "win32":
        return None, "parity check skipped: not supported on Windows yet"
    chrome = find_chrome()
    if chrome is None:
        return None, "parity check skipped: no Chrome, Chromium or Edge found (set NG_MIGRATOR_CHROME)"
    assets = LegacyAssets.load(target)
    if assets is None or not assets.legacy_index:
        return None, "parity check skipped: the legacy app could not be prepared for serving (see PARITY.md notes)"
    new_root = dist_dir(target)
    if new_root is None:
        return None, "parity check skipped: no build output"
    source_root = Path(manifest.source_root)
    legacy_roots = [target / SERVE_DIR, target / VENDOR_DIR, source_root, target / "public"]
    checks = route_checks(manifest)
    owners = _owners_by_selector(manifest)
    old_labels, nu_labels = legacy_labels(manifest), new_labels(manifest)
    old_probe, nu_probe, nu_boxes = legacy_probe_js(old_labels), new_probe_js(nu_labels), boxes_js(nu_labels)
    shots = target / SHOTS_DIR
    (shots / "crops").mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(PARALLEL)

    with StaticServer(legacy_roots, backend) as legacy, StaticServer(new_root, backend) as new:
        async with Chrome(chrome) as browser:
            async def one(check: RouteCheck) -> RouteParity:
                async with sem:
                    old, nu = await asyncio.gather(
                        visit_page(browser, legacy_url(legacy.base_url, check.path, assets.legacy_url_mode),
                                   "legacy", probes={"dom": old_probe}, viewports=VIEWPORTS),
                        visit_page(browser, new.base_url + check.path, "new", probes={"dom": nu_probe},
                                   viewports=VIEWPORTS, boxes=nu_boxes))
                    res = compare(check, old.probe, nu.probe, old.errors, nu.errors, owners, old_labels)
                    res.findings += compare_structure(check, old.extra.get("dom"), nu.extra.get("dom"),
                                                      old_labels, nu_labels)
                    slug = _slug(check.path)
                    worst: dict[str, tuple[float, str, str]] = {}  # unit -> (share, viewport, crop path)
                    for vp in VIEWPORTS:
                        key = vp_key(vp)
                        d = await diff_images(browser, old.shots.get(key, b""), nu.shots.get(key, b""),
                                              nu.boxes.get(key), UNIT_VISUAL_SHARE)
                        res.changed[key] = round(d["changed"], 3)
                        for name, data in (("legacy", old.shots.get(key)), ("new", nu.shots.get(key)), ("diff", d["diff"])):
                            if data:
                                (shots / f"{slug}.{key}.{name}.png").write_bytes(data)
                                res.shots[f"{name} {key}"] = f"{SHOTS_DIR}/{slug}.{key}.{name}.png"
                        for label, u in d["units"].items():
                            uid = nu_labels.get(label)
                            share = float(u.get("share", 0))
                            if not uid or share < UNIT_VISUAL_SHARE or label not in d["crops"]:
                                continue
                            if share > worst.get(uid, (0.0, "", ""))[0]:
                                crop = f"{SHOTS_DIR}/crops/{slug}.{key}.{_slug(uid)}.png"
                                (target / crop).write_bytes(d["crops"][label])
                                worst[uid] = (share, key, crop)
                    for uid, (share, key, crop) in sorted(worst.items()):
                        res.crops[uid] = crop
                        res.findings.append(Finding(
                            "visual", f"{share:.0%} of this component's area looks different at {key} (legacy | new | "
                            f"diff: {crop}). Compare its markup and styles with the legacy snapshot; if only its position "
                            f"moved because something above it changed, leave it.", uid))
                    worst_page = max(res.changed.values(), default=0.0)
                    if worst_page > 0.25:
                        res.findings.append(Finding("visual", f"{worst_page:.0%} of the page differs at its worst viewport "
                                                    f"(diff images in {SHOTS_DIR}/)", check.unit_id, actionable=False))
                    return res

            results = list(await asyncio.gather(*(one(c) for c in checks)))
    close = sum(1 for r in results if not [f for f in r.findings if f.actionable])
    return results, f"parity check: {close}/{len(results)} route(s) without concrete differences"


def parity_by_unit(results: list[RouteParity]) -> dict[str, list[str]]:
    """Actionable findings grouped by the unit that should fix them."""
    out: dict[str, list[str]] = {}
    for r in results:
        for f in r.findings:
            if f.actionable and f.unit_id:
                line = f"parity on route {r.route.path} ({f.kind}): {f.detail}"
                bucket = out.setdefault(f.unit_id, [])
                if line not in bucket and len(bucket) < MAX_LINES_PER_UNIT:
                    bucket.append(line)
    return out


def write_report(target: Path, results: list[RouteParity] | None, note: str, assets: LegacyAssets | None,
                 queued: dict[str, list[str]] | None = None) -> Path:
    lines = ["# Parity with the legacy app", "",
             "Generated by ng-migrator. Every legacy route was loaded in the legacy app and in the migrated app "
             "(headless Chrome, deterministic: seeded random, fixed clock, no animations) at 1920, 1440, 768 and 375 px "
             "wide; this file lists where they differ. Screenshots and diff images are in "
             f"`{SHOTS_DIR}/`.", "", f"_{note}_", ""]
    if assets is not None:
        lines += ["## Global look and feel", ""]
        lines.append(f"- Theme: {'`' + assets.theme_css + '` compiled from legacy `' + str(assets.theme_entry) + '`' if assets.theme_css else 'not migrated'}")
        lines.append(f"- Vendor stylesheets: {len(assets.vendor_css)}; vendor scripts: {len(assets.vendor_js)} "
                     f"({', '.join(assets.vendor_packages) or 'none'})")
        if assets.external:
            lines.append(f"- External resources added to index.html: {len(assets.external)}")
        for n in assets.notes:
            lines.append(f"- Note: {n}")
        lines.append("")
    if queued:
        lines += ["## Sent back for repair", "",
                  f"{len(queued)} unit(s) got a repair task with the differences below: "
                  + ", ".join(f"`{u}`" for u in sorted(queued)), ""]
    if results:
        vps = [vp_key(v) for v in VIEWPORTS]
        lines += ["## Routes", "", "Share of the full page that differs, per viewport:", "",
                  "| route | " + " | ".join(vps) + " | legacy text found | concrete differences | errors (legacy/new) |",
                  "|---|" + "---|" * len(vps) + "---|---|---|"]
        for r in results:
            n = len([f for f in r.findings if f.actionable])
            cells = " | ".join(f"{r.changed[v]:.0%}" if v in r.changed else "-" for v in vps)
            lines.append(f"| `{r.route.path}` | {cells} | {r.text_match:.0%} | {n} | "
                         f"{len(r.legacy_errors)}/{len(r.new_errors)} |")
        lines.append("")
        for r in results:
            if not r.findings and not r.legacy_errors:
                continue
            lines += [f"### `{r.route.path}`", ""]
            if r.shots:
                lines.append("Screenshots: " + ", ".join(f"[{k}]({v})" for k, v in r.shots.items()))
                lines.append("")
            for f in r.findings:
                who = f" — `{f.unit_id}`" if f.unit_id else ""
                lines.append(f"- **{f.kind}**{who}: {f.detail}")
            for e in r.legacy_errors[:5]:
                lines.append(f"- legacy app error (for reference): {e}")
            lines.append("")
    path = target / PARITY_MD
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def summarize(results: list[RouteParity]) -> list[dict]:
    return [{"route": r.route.path, "page_differs": r.changed, "text_match": r.text_match,
             "differences": len([f for f in r.findings if f.actionable])} for r in results]


if __name__ == "__main__":  # pragma: no cover - manual run: python -m ng_migrator.parity <target>
    from .analyzer import load_manifest

    t = Path(sys.argv[1]).resolve()
    res, msg = asyncio.run(run_parity(t, load_manifest(t / ".ng-migrator" / "manifest.json")))
    print(msg)
    print(write_report(t, res, msg, LegacyAssets.load(t)))
    print(json.dumps(summarize(res or []), indent=1))
