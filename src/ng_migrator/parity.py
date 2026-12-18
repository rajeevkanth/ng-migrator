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
VIEWPORT = (1440, 900)
PARALLEL = 3
MIN_WAIT = {"legacy": 8.0, "new": 8.0}  # apps often hold a preloader for several seconds (the new one copies it)
STABLE_S = 2.0
MAX_WAIT_S = 25.0
MAX_LINES_PER_UNIT = 30

PROBE = r"""(() => {
  const vis = el => { const r = el.getBoundingClientRect(); if (r.width < 1 || r.height < 1) return false;
    const s = getComputedStyle(el); return s.visibility !== 'hidden' && s.display !== 'none' && +s.opacity > 0.05; };
  const bgOf = el => { for (let e = el; e; e = e.parentElement) { const b = getComputedStyle(e).backgroundColor;
    if (b && b !== 'transparent' && !/rgba\(.*,\s*0\)$/.test(b)) return b; } return 'rgb(255, 255, 255)'; };
  const els = [];
  for (const el of document.querySelectorAll('body *')) {
    if (els.length >= 600) break;
    if (['SCRIPT', 'STYLE', 'NOSCRIPT'].includes(el.tagName) || !vis(el)) continue;
    const own = [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').replace(/\s+/g, ' ').trim();
    if (!own || own.length > 80) continue;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    const owners = []; for (let e = el; e && e !== document.body; e = e.parentElement) if (e.tagName.includes('-')) owners.push(e.tagName.toLowerCase());
    els.push({ t: own, tag: el.tagName.toLowerCase(), x: Math.round(r.left + scrollX), y: Math.round(r.top + scrollY),
      w: Math.round(r.width), h: Math.round(r.height), fs: s.fontSize, fw: s.fontWeight, c: s.color, bg: bgOf(el),
      ff: s.fontFamily.split(',')[0].replace(/["']/g, '').trim(), owners });
  }
  const n = sel => [...document.querySelectorAll(sel)].filter(vis).length;
  return { els, text: (document.body.innerText || '').replace(/\s+/g, ' ').trim(), height: document.documentElement.scrollHeight,
    counts: { charts: n('canvas, svg, .amcharts-chart-div, .ct-chart, .morris-chart, .leaflet-container'),
      tables: n('table'), rows: n('tr'), 'form controls': n('input, select, textarea'), buttons: n('button, .btn'),
      images: n('img'), icons: n('i[class], .icon, [class*="ion-"], [class*="fa-"]'), links: n('a[href]') } };
})()"""

DIFF_JS = r"""(async (a, b) => {
  const load = s => new Promise((ok, bad) => { const i = new Image(); i.onload = () => ok(i); i.onerror = bad; i.src = s; });
  const [A, B] = await Promise.all([load(a), load(b)]);
  const W = A.width, H = A.height, c = document.createElement('canvas'); c.width = W; c.height = H;
  const x = c.getContext('2d');
  x.drawImage(A, 0, 0, W, H); const da = x.getImageData(0, 0, W, H).data;
  x.clearRect(0, 0, W, H); x.drawImage(B, 0, 0, W, H); const db = x.getImageData(0, 0, W, H).data;
  const out = x.createImageData(W, H); let changed = 0;
  for (let i = 0; i < da.length; i += 4) {
    const d = (Math.abs(da[i] - db[i]) + Math.abs(da[i + 1] - db[i + 1]) + Math.abs(da[i + 2] - db[i + 2])) / 3;
    const g = (da[i] + da[i + 1] + da[i + 2]) / 3 * 0.35 + 140;
    if (d > 40) { changed++; out.data[i] = 230; out.data[i + 1] = 30; out.data[i + 2] = 30; }
    else { out.data[i] = g; out.data[i + 1] = g; out.data[i + 2] = g; }
    out.data[i + 3] = 255;
  }
  x.putImageData(out, 0, 0);
  return { changed: changed / (W * H), diff: c.toDataURL('image/png') };
})"""


@dataclass
class Finding:
    kind: str  # error | missing text | style | missing content | visual
    detail: str
    unit_id: str | None = None
    actionable: bool = True


@dataclass
class RouteParity:
    route: RouteCheck
    changed: float = 0.0  # share of the first screen that differs
    text_match: float = 1.0
    heights: tuple[int, int] = (0, 0)
    findings: list[Finding] = field(default_factory=list)
    legacy_errors: list[str] = field(default_factory=list)
    new_errors: list[str] = field(default_factory=list)
    shots: dict[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Browser
# --------------------------------------------------------------------------- #


async def _visit(chrome: Chrome, url: str, which: str) -> tuple[dict, list[str], bytes]:
    errors: list[str] = []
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

    chrome.listeners[session] = [on_event]
    probe: dict = {}
    shot = b""
    try:
        for domain in ("Runtime.enable", "Network.enable", "Page.enable"):
            await chrome.send(domain, session=session)
        await chrome.send("Emulation.setDeviceMetricsOverride", {"width": VIEWPORT[0], "height": VIEWPORT[1],
                          "deviceScaleFactor": 1, "mobile": False}, session=session)
        await chrome.send("Page.navigate", {"url": url}, session=session)
        waited, last, stable = 0.0, None, 0.0
        sig = "document.body ? document.body.innerText.length + ':' + document.getElementsByTagName('*').length : ''"
        while waited < MAX_WAIT_S:
            await asyncio.sleep(0.5)
            waited += 0.5
            r = await chrome.send("Runtime.evaluate", {"expression": sig, "returnByValue": True}, session=session)
            cur = r.get("result", {}).get("value")
            stable = stable + 0.5 if cur == last else 0.0
            last = cur
            if waited >= MIN_WAIT[which] and stable >= STABLE_S:
                break
        r = await chrome.send("Runtime.evaluate", {"expression": PROBE, "returnByValue": True}, session=session)
        probe = r.get("result", {}).get("value") or {}
        img = await chrome.send("Page.captureScreenshot", {"format": "png"}, session=session)
        shot = base64.b64decode(img["data"])
    except Exception as exc:  # the page or the protocol failed
        errors.append(f"parity check failed to load the page: {exc}")
    finally:
        chrome.listeners.pop(session, None)
        try:
            await chrome.send("Target.closeTarget", {"targetId": target})
        except Exception:
            pass
    return probe, errors, shot


async def _diff(chrome: Chrome, a: bytes, b: bytes) -> tuple[float, bytes]:
    if not a or not b:
        return 1.0, b""
    target = (await chrome.send("Target.createTarget", {"url": "about:blank"}))["targetId"]
    session = (await chrome.send("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
    try:
        expr = f"{DIFF_JS}('data:image/png;base64,{base64.b64encode(a).decode()}', 'data:image/png;base64,{base64.b64encode(b).decode()}')"
        r = await chrome.send("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True}, session=session)
        v = r.get("result", {}).get("value") or {}
        data = v.get("diff", "").split(",", 1)[-1]
        return float(v.get("changed", 1.0)), base64.b64decode(data) if data else b""
    finally:
        await chrome.send("Target.closeTarget", {"targetId": target})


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


def compare(route: RouteCheck, old: dict, new: dict, old_errors: list[str], new_errors: list[str],
            owners: dict[str, str]) -> RouteParity:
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
    missing = []
    for el in old.get("els", []):
        t = el["t"]
        if _dynamic(t) or _norm(t) in new_text or t in missing:
            continue
        missing.append(t)
    for t in missing[:25]:
        res.findings.append(Finding("missing text", f'"{t}" is shown by the legacy page but not by the new one', route_unit))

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


async def run_parity(target: Path, manifest: MigrationManifest) -> tuple[list[RouteParity] | None, str]:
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
    shots = target / SHOTS_DIR
    shots.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(PARALLEL)

    with StaticServer(legacy_roots) as legacy, StaticServer(new_root) as new:
        async with Chrome(chrome) as browser:
            async def one(check: RouteCheck) -> RouteParity:
                async with sem:
                    old, oe, oshot = await _visit(browser, legacy_url(legacy.base_url, check.path, assets.legacy_url_mode), "legacy")
                    nu, ne, nshot = await _visit(browser, new.base_url + check.path, "new")
                    res = compare(check, old, nu, oe, ne, owners)
                    changed, diff = await _diff(browser, oshot, nshot)
                    res.changed = round(changed, 3)
                    slug = _slug(check.path)
                    for name, data in (("legacy", oshot), ("new", nshot), ("diff", diff)):
                        if data:
                            (shots / f"{slug}.{name}.png").write_bytes(data)
                            res.shots[name] = f"{SHOTS_DIR}/{slug}.{name}.png"
                    if changed > 0.25:
                        res.findings.append(Finding("visual", f"{changed:.0%} of the first screen differs (see "
                                                    f"{res.shots.get('diff', 'the diff image')})", check.unit_id,
                                                    actionable=False))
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
             "(headless Chrome, 1440x900); this file lists where they differ. Screenshots and diff images are in "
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
        lines += ["## Routes", "", "| route | screen differs | legacy text found | concrete differences | errors (legacy/new) |",
                  "|---|---|---|---|---|"]
        for r in results:
            n = len([f for f in r.findings if f.actionable])
            lines.append(f"| `{r.route.path}` | {r.changed:.0%} | {r.text_match:.0%} | {n} | "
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
    return [{"route": r.route.path, "screen_differs": r.changed, "text_match": r.text_match,
             "differences": len([f for f in r.findings if f.actionable])} for r in results]


if __name__ == "__main__":  # pragma: no cover - manual run: python -m ng_migrator.parity <target>
    from .analyzer import load_manifest

    t = Path(sys.argv[1]).resolve()
    res, msg = asyncio.run(run_parity(t, load_manifest(t / ".ng-migrator" / "manifest.json")))
    print(msg)
    print(write_report(t, res, msg, LegacyAssets.load(t)))
    print(json.dumps(summarize(res or []), indent=1))
