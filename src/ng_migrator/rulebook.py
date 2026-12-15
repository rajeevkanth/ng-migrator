"""Rulebook loader and Mode-C sanitizer.

The RoninForge rulebook defaults to an incremental ngUpgrade hybrid and treats a
big-bang rewrite as an anti-pattern (Mode C). This engine performs a greenfield
parallel rewrite, so those sections are removed and an explicit override is
appended. Everything else (Angular 18 target patterns, Mode A/B anti-patterns,
the remaining Mode C rules such as C-009 event-bus guidance) is kept verbatim.

The output is byte-stable for a given input file; it is served to the Copilot agent once per
session through the `get_rulebook` MCP tool.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

GREENFIELD_OVERRIDE = (
    "You are executing a clean greenfield parallel rewrite into Angular 18. "
    "Do NOT use UpgradeModule, downgradeComponent, or hybrid bootstrap patterns. "
    "Write 100% native standalone Angular 18 code."
)

# Sections removed by heading. Rule IDs are matched exactly; keyword patterns catch
# hybrid-path material regardless of how the rulebook revision titles it.
DROP_RULE_IDS = ("C-001", "C-003", "C-004", "C-005", "C-006", "C-007")
DROP_HEADING_PATTERNS = (
    r"^migration paths\b",
    r"^path [abc]\b",
    r"^decision tree\b",
    r"ngupgrade",
    r"upgrademodule",
    r"downgrade(component|injectable)",
    r"\bhybrid\b",
    r"big[- ]bang",
    r"strangler",
    r"^references$",
)

ENGINE_PREAMBLE = """\
# ng-migrator engine contract

You are one worker in an automated, parallel AngularJS 1.x -> Angular 18 migration engine.
The engine (the `ng-migrator` MCP server) hands you ONE legacy unit per task (a service,
factory, provider, constant, value, controller, directive, component, filter, utility,
routing config or the app root) plus the public interfaces of the already-migrated units it
depends on. You write the Angular 18 code and return it by calling the `submit_artifact`
tool. Do not write the files yourself: the engine writes them, then compiles the workspace
with `ng build` under `"strict": true` and `strictTemplates`.

Hard requirements for every submission:
1. Write the main TypeScript file to exactly the planned `ts_file_path` and export exactly
   the planned class / symbol name. Downstream units import it by that path and name.
2. Import dependencies ONLY via the import paths given in the "Dependency interfaces"
   section, using paths relative to your own file. Never invent services that are not listed;
   if legacy code uses something unavailable, implement it locally or leave a typed
   `// TODO(ng-migrator):` with a compiling fallback.
3. Standalone everything: no NgModule, no `CommonModule` blanket import, `inject()` instead of
   constructor DI, signals for state, `input()`/`output()`/`model()`, `@if`/`@for`/`@switch`,
   `ChangeDetectionStrategy.OnPush`, `provideHttpClient` style HttpClient usage.
4. Controllers become routed or embedded standalone components. Directives with a template
   become components; attribute-only directives become standalone `@Directive`s with `host`
   bindings. Filters become standalone pure pipes. Factories/services/providers become
   `@Injectable({ providedIn: 'root' })` services. Constants/values become exported `const`s
   (with an `InjectionToken` only when the legacy code relied on DI overriding them).
5. `$rootScope.$broadcast` / `$emit` / `$on` usage is replaced by the provided
   `EventBusService` (see C-009). Never port the event bus literally.
6. Templates: external `templateUrl` + `styleUrl` pointing at sibling files with the same
   stem (`./x.component.html`, `./x.component.scss`) when you return html_code / scss_code.
   If html_code is empty the component must use an inline `template`.
7. No `any` unless unavoidable; prefer precise interfaces. Code must compile on its own.
8. spec_code: a small Vitest spec using TestBed (`describe`/`it`/`expect` globals,
   `vi` for mocks). Never import from 'jasmine' or 'karma'.
9. public_interface_summary: declaration-only TypeScript (like a .d.ts) of every export,
   prefixed with a comment line `// import from '<ts_file_path>'`. For components include the
   selector and the input()/output() signatures; for pipes include the pipe name. No bodies.
10. ts_code, html_code, scss_code and spec_code contain raw file contents, never Markdown fences.

When a repair task gives you compiler errors for files produced earlier, submit the full
corrected artifact (all fields), fixing the root cause rather than suppressing errors with `any`,
`// @ts-ignore` or non-null assertions.

---

"""


@dataclass
class SanitizedRulebook:
    text: str
    source_path: Path
    removed_sections: list[str] = field(default_factory=list)
    original_lines: int = 0

    @property
    def line_count(self) -> int:
        return self.text.count("\n") + 1


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _strip_front_matter(text: str) -> str:
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            return text[end + 4 :].lstrip("\n")
    return text


def _should_drop(heading: str) -> bool:
    plain = re.sub(r"[`*_]", "", heading).strip().lower()
    for rule_id in DROP_RULE_IDS:
        if plain.startswith(rule_id.lower()):
            return True
    return any(re.search(p, plain) for p in DROP_HEADING_PATTERNS)


def sanitize(text: str) -> tuple[str, list[str]]:
    """Remove hybrid / big-bang-forbidding sections. Returns (text, removed_headings)."""
    body = _strip_front_matter(text)
    out: list[str] = []
    removed: list[str] = []
    drop_level: int | None = None  # heading level whose subtree is being dropped
    in_fence = False

    for line in body.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            if drop_level is None:
                out.append(line)
            continue
        if not in_fence:
            m = _HEADING_RE.match(line)
            if m:
                level = len(m.group(1))
                if drop_level is not None and level <= drop_level:
                    drop_level = None
                if drop_level is None and _should_drop(m.group(2)):
                    drop_level = level
                    removed.append(m.group(2))
                    continue
        if drop_level is None:
            out.append(line)

    cleaned = "\n".join(out)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip() + "\n"
    return cleaned, removed


RULEBOOK_NAME = "angularjs-to-angular-18.instructions.md"


def default_rules_path() -> Path:
    """The rulebook bundled in the wheel, or the repo copy when running from a checkout."""
    bundled = Path(__file__).with_name("rules") / RULEBOOK_NAME
    if bundled.is_file():
        return bundled
    checkout = Path(__file__).resolve().parents[2] / "rules" / RULEBOOK_NAME
    if checkout.is_file():
        return checkout
    raise FileNotFoundError(f"bundled rulebook {RULEBOOK_NAME} not found; pass --rules")


def load_rulebook(path: Path | None = None) -> SanitizedRulebook:
    path = path or default_rules_path()
    raw = path.read_text(encoding="utf-8")
    cleaned, removed = sanitize(raw)
    text = (
        ENGINE_PREAMBLE
        + cleaned
        + "\n---\n\n# OVERRIDE (takes precedence over anything above)\n\n"
        + GREENFIELD_OVERRIDE
        + "\nAny remaining guidance above that recommends ngUpgrade, bridge files, "
        "`@angular/upgrade/static`, `@angular/elements` strangler shells or an incremental hybrid "
        "path does not apply to this engine.\n"
    )
    return SanitizedRulebook(
        text=text, source_path=path, removed_sections=removed, original_lines=raw.count("\n") + 1
    )
