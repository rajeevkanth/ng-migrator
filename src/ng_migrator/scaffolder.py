"""Stage 2: create and harden the Angular 18 target workspace.

1. `ng new` (Angular CLI 18, standalone, SCSS, routing, no SSR) into the target directory.
2. Strict TypeScript, and tsconfig.app.json widened to every src/**/*.ts so `ng build`
   type-checks generated units that nothing imports yet (the default only compiles what
   main.ts reaches).
3. Vitest via @analogjs/vitest-angular.
4. package-map.json: legacy library -> Angular 18 replacement, then `npm install`.
5. Engine-owned files: app.config.ts with provideRouter / provideHttpClient.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .models import MigrationManifest
from .toolchain import node_env

# Pins chosen for Angular 18 compatibility. Edit <target>/package-map.json to change them.
DEFAULT_PACKAGE_MAP: dict[str, dict] = {
    "angular-ui-bootstrap": {"replacement": ["@ng-bootstrap/ng-bootstrap@^17", "@popperjs/core@^2"], "notes": "ui.bootstrap -> NgbModule standalone imports"},
    "ui.bootstrap": {"alias_of": "angular-ui-bootstrap"},
    "angular-route": {"replacement": [], "notes": "Use @angular/router (provideRouter)."},
    "ngRoute": {"alias_of": "angular-route"},
    "angular-ui-router": {"replacement": [], "notes": "Use @angular/router (provideRouter); states become Routes."},
    "@uirouter/angularjs": {"alias_of": "angular-ui-router"},
    "ui.router": {"alias_of": "angular-ui-router"},
    "angular-resource": {"replacement": [], "notes": "Use HttpClient services."},
    "ngResource": {"alias_of": "angular-resource"},
    "restangular": {"replacement": [], "notes": "Use HttpClient services."},
    "angular-cookies": {"replacement": [], "notes": "Use document.cookie via a small service or ngx-cookie-service."},
    "ngCookies": {"alias_of": "angular-cookies"},
    "angular-sanitize": {"replacement": [], "notes": "Angular sanitizes by default; use DomSanitizer only when required."},
    "ngSanitize": {"alias_of": "angular-sanitize"},
    "angular-animate": {"replacement": [], "notes": "Use provideAnimationsAsync() from @angular/platform-browser/animations/async."},
    "ngAnimate": {"alias_of": "angular-animate"},
    "angular-material": {"replacement": ["@angular/material@^18", "@angular/cdk@^18"], "notes": "AngularJS Material -> Angular Material 18"},
    "ngMaterial": {"alias_of": "angular-material"},
    "angular-translate": {"replacement": ["@ngx-translate/core@^15", "@ngx-translate/http-loader@^8"], "notes": "$translate -> TranslateService"},
    "pascalprecht.translate": {"alias_of": "angular-translate"},
    "angular-toastr": {"replacement": ["ngx-toastr@^19"], "notes": "toastr -> ToastrService (provideToastr())"},
    "toastr": {"alias_of": "angular-toastr"},
    "ui-select": {"replacement": ["@ng-select/ng-select@^13"], "notes": "ui-select -> ng-select"},
    "ui.select": {"alias_of": "ui-select"},
    "moment": {"replacement": ["date-fns@^3"], "notes": "moment -> date-fns functions"},
    "angular-moment": {"alias_of": "moment"},
    "lodash": {"replacement": ["lodash-es@^4", "@types/lodash-es@^4"], "notes": "import { x } from 'lodash-es'"},
    "underscore": {"alias_of": "lodash"},
    "jquery": {"replacement": [], "notes": "Remove; use Angular bindings / signal-based viewChild."},
    "angular": {"replacement": [], "notes": "Replaced by Angular 18 itself."},
}

APP_CONFIG_TS = """\
import { ApplicationConfig, provideZoneChangeDetection } from '@angular/core';
import { provideHttpClient, withFetch } from '@angular/common/http';
import { provideRouter, withComponentInputBinding } from '@angular/router';

import { routes } from './app.routes';

export const appConfig: ApplicationConfig = {
  providers: [
    provideZoneChangeDetection({ eventCoalescing: true }),
    provideRouter(routes, withComponentInputBinding()),
    provideHttpClient(withFetch()),
  ],
};
"""


# Top-level folders of the legacy source served as static files (copied to public/ unchanged).
STATIC_ASSET_DIRS = ("assets", "img", "images", "fonts", "media", "static")


@dataclass
class ScaffoldReport:
    commands: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    npm_packages: list[str] = field(default_factory=list)
    library_notes: dict[str, str] = field(default_factory=dict)


def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas, leaving string literals untouched."""
    out, i, n = [], 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(c)
            i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def read_jsonc(path: Path) -> dict:
    return json.loads(strip_jsonc(path.read_text(encoding="utf-8")))


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def project_name(target: Path) -> str:
    name = re.sub(r"[^a-z0-9-]+", "-", target.name.lower()).strip("-")
    if not name or not name[0].isalpha():
        name = "app-" + name if name else "modern-app"
    return name


class Scaffolder:
    def __init__(
        self,
        target: Path,
        *,
        dry_run: bool = False,
        skip_install: bool = False,
        skip_vitest: bool = False,
        log: Callable[[str], None] = print,
    ):
        self.target = target.resolve()
        self.dry_run = dry_run
        self.skip_install = skip_install
        self.skip_vitest = skip_vitest
        self.log = log
        self.report = ScaffoldReport()

    # ---- subprocess ------------------------------------------------------ #

    def _run(self, cmd: list[str], cwd: Path, *, fatal: bool = True) -> bool:
        line = " ".join(shlex.quote(c) for c in cmd)
        self.report.commands.append(f"(cd {cwd} && {line})")
        if self.dry_run:
            self.log(f"[dry-run] {line}")
            return True
        self.log(f"$ {line}")
        proc = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, env=node_env())
        if proc.returncode != 0:
            tail = "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-25:])
            msg = f"command failed ({proc.returncode}): {line}\n{tail}"
            if fatal:
                raise RuntimeError(msg)
            self.report.warnings.append(msg)
            self.log(f"warning: {msg}")
            return False
        return True

    # ---- steps ----------------------------------------------------------- #

    def create_workspace(self) -> None:
        if (self.target / "angular.json").exists():
            self.report.skipped.append("ng new (angular.json already present)")
            return
        if self.target.exists() and any(p.name != ".ng-migrator" for p in self.target.iterdir()):
            raise RuntimeError(f"{self.target} exists, is not empty and is not an Angular workspace")
        parent = self.target.parent
        if not self.dry_run:
            parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "npx", "-y", "@angular/cli@18", "new", project_name(self.target),
            "--standalone", "--style=scss", "--routing=true", "--ssr=false", "--skip-git", "--defaults",
            f"--directory={self.target.name}",
        ]
        if self.skip_install:
            cmd.append("--skip-install")
        self._run(cmd, parent)

    def enforce_strict_tsconfig(self) -> None:
        if self.dry_run:
            self.report.commands.append("edit tsconfig.json: strict, noImplicitAny, strictTemplates")
            self.report.commands.append("edit tsconfig.app.json: include src/**/*.ts (exclude specs)")
            return
        ts = self.target / "tsconfig.json"
        cfg = read_jsonc(ts)
        co = cfg.setdefault("compilerOptions", {})
        co.update({"strict": True, "noImplicitAny": True, "noImplicitReturns": True, "noFallthroughCasesInSwitch": True})
        ng = cfg.setdefault("angularCompilerOptions", {})
        ng.update({"strictTemplates": True, "strictInjectionParameters": True, "strictInputAccessModifiers": True})
        write_json(ts, cfg)

        app = self.target / "tsconfig.app.json"
        app_cfg = read_jsonc(app)
        app_cfg["files"] = ["src/main.ts"]
        app_cfg["include"] = sorted(set(app_cfg.get("include", [])) | {"src/**/*.d.ts", "src/**/*.ts"})
        app_cfg["exclude"] = sorted(set(app_cfg.get("exclude", [])) | {"src/**/*.spec.ts", "src/test-setup.ts"})
        write_json(app, app_cfg)

    def setup_vitest(self) -> None:
        if self.skip_vitest:
            self.report.skipped.append("vitest")
            return
        if (self.target / "vite.config.mts").exists() or (self.target / "vite.config.ts").exists():
            self.report.skipped.append("vitest (vite config already present)")
            return
        # Non-fatal: the analog plugin's latest release may require a newer Angular than 18.
        ok = self._run(
            ["npx", "--no-install", "ng", "add", "@analogjs/vitest-angular", "--skip-confirmation"],
            self.target,
            fatal=False,
        )
        if not ok:
            self.report.warnings.append(
                "Vitest setup failed; run `npx ng add @analogjs/vitest-angular@<version compatible with Angular 18>` manually."
            )

    def apply_package_map(self, manifest: MigrationManifest) -> None:
        map_path = self.target / "package-map.json"
        if map_path.exists() and not self.dry_run:
            package_map = json.loads(map_path.read_text(encoding="utf-8"))
        else:
            package_map = DEFAULT_PACKAGE_MAP
            if not self.dry_run:
                write_json(map_path, package_map)
        packages: list[str] = []
        for dep in manifest.third_party:
            entry = package_map.get(dep.name)
            if entry and "alias_of" in entry:
                entry = package_map.get(entry["alias_of"])
            if not entry:
                self.report.library_notes[dep.name] = "no mapping: add one to package-map.json if it is still needed"
                continue
            self.report.library_notes[dep.name] = entry.get("notes", "")
            packages += [p for p in entry.get("replacement", []) if p not in packages]
        self.report.npm_packages = packages
        if packages and not self.skip_install:
            self._run(["npm", "install", "--save", *packages], self.target, fatal=False)

    def write_engine_files(self) -> None:
        if self.dry_run:
            self.report.commands.append("write src/app/app.config.ts (provideRouter + provideHttpClient)")
            return
        config = self.target / "src" / "app" / "app.config.ts"
        if (self.target / ".ng-migrator" / "state.json").exists() and config.exists():
            # Resuming: the app root unit may have added providers to it since the first run.
            self.report.skipped.append("app.config.ts (kept: resuming an existing run)")
        else:
            config.write_text(APP_CONFIG_TS, encoding="utf-8")
        (self.target / ".ng-migrator").mkdir(exist_ok=True)

    def copy_static_assets(self, manifest: MigrationManifest) -> None:
        """Copy the legacy app's static asset folders (images, fonts, ...) into public/, keeping their URLs:
        <source>/assets/img/x.png is served at /assets/img/x.png. Existing files are not overwritten."""
        source = Path(manifest.source_root)
        copied = 0
        for name in STATIC_ASSET_DIRS:
            src_dir = source / name
            if not src_dir.is_dir():
                continue
            dest_dir = self.target / "public" / name
            if self.dry_run:
                self.log(f"[dry-run] copy {src_dir} -> {dest_dir}")
                continue
            for f in sorted(src_dir.rglob("*")):
                if not f.is_file() or f.suffix.lower() in (".js", ".ts", ".html", ".scss", ".sass", ".less"):
                    continue
                out = dest_dir / f.relative_to(src_dir)
                if out.exists():
                    continue
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, out)
                copied += 1
            self.report.commands.append(f"copy {src_dir} -> {dest_dir}")
        if copied:
            self.log(f"copied {copied} static asset file(s) into public/")

    def scaffold(self, manifest: MigrationManifest) -> ScaffoldReport:
        self.create_workspace()
        self.enforce_strict_tsconfig()
        self.setup_vitest()
        self.apply_package_map(manifest)
        self.copy_static_assets(manifest)
        self.write_engine_files()
        return self.report


def library_guidance(target: Path, manifest: MigrationManifest) -> dict[str, str]:
    """Legacy library -> replacement guidance for prompts (reads the workspace's package-map.json)."""
    map_path = target / "package-map.json"
    package_map = json.loads(map_path.read_text(encoding="utf-8")) if map_path.exists() else DEFAULT_PACKAGE_MAP
    out: dict[str, str] = {}
    for dep in manifest.third_party:
        entry = package_map.get(dep.name)
        if entry and "alias_of" in entry:
            entry = package_map.get(entry["alias_of"])
        if entry:
            repl = ", ".join(entry.get("replacement", [])) or "no package (built into Angular / remove)"
            out[dep.name] = f"{repl}. {entry.get('notes', '')}".strip()
    return out
