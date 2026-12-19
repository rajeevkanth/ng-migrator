# ng-migrator

`ng-migrator` rewrites an AngularJS 1.x codebase as a new, standalone **Angular 18** app. It doesn't use ngUpgrade or a hybrid bootstrap.

GitHub Copilot does the code generation. `ng-migrator` handles everything that must be deterministic:

| Stage | Who | What |
|---|---|---|
| 1. Analyze | engine | tree-sitter parses every `.js`/`.ts` file. It extracts modules, registrations, DI tokens, templates, routes and `$rootScope` events, then sorts units into **tiers** (0–4) and **waves** (independent units within a tier). |
| 2. Scaffold | engine | Runs `ng new` (Angular CLI 18, standalone, SCSS, routing, no SSR), applies strict TypeScript, adds Vitest, and installs replacement libraries from `package-map.json`. |
| 3. Generate | **Copilot** + engine | The MCP server leases one unit at a time. Each task carries the unit's legacy source and templates, plus the declaration-only interfaces of the units it injects. Copilot writes the Angular 18 code and calls `submit_artifact`, and the engine writes the files. |
| 4. Self-heal | engine + **Copilot** | At the end of each tier the engine runs `ng build` (or `tsc --noEmit`), maps `TSxxxx`/`NGxxxx` errors back to units, and queues repair tasks. After 3 failed repairs, a unit is replaced with a compiling `TODO` stub and logged in `MANUAL_REVIEW.md`. |

Tiers:

| Tier | Contents |
|---|---|
| 0 | Constants, values, pure utilities, and the generated `EventBusService` (typed replacement for `$rootScope` events) |
| 1 | Leaf services (only AngularJS built-ins or tier 0) |
| 2 | Composite services (inject other services; circular dependencies are broken and flagged) |
| 3 | Controllers, components, directives and filters, paired with their `.html` templates |
| 4 | Routing (`$routeProvider` / `$stateProvider`) and the app root |

The coding standard is `rules/angularjs-to-angular-18.instructions.md`, sanitized at load time. The sanitizer removes the sections that recommend ngUpgrade or a hybrid path, or forbid a big-bang rewrite (Mode C rules C-001 and C-003 to C-007, "Migration paths", "Decision tree", "Common ngUpgrade gotchas"). It then appends a greenfield override.

## Requirements

- [uv](https://docs.astral.sh/uv/), which provides `uvx`. uv also downloads Python 3.11+ if it's missing.
- Node.js 18.19 or later and npm (for the Angular 18 CLI)
  - VS Code often starts MCP servers with a minimal `PATH` that doesn't include nvm, so the engine looks for `npx` itself: nvm (default alias, then the newest version), Volta, fnm, Homebrew and `/usr/local/bin`. If your Node lives somewhere else, set `NG_MIGRATOR_NODE_BIN` to the folder that contains `npx`, in the server's `env` in `mcp.json`.
- VS Code with GitHub Copilot (agent mode, with MCP servers enabled)

## Quick start (no clone, no virtualenv)

In the VS Code workspace you'll migrate from, run:

```bash
uvx --from git+https://github.com/rajeevkanth/ng-migrator ng-migrator copilot-setup
```

That writes three files into the workspace:

- `.github/agents/ng-migrator.agent.md`: the Copilot custom agent
- `.mcp.json`: the MCP server entry, in the current Copilot format
- `.vscode/mcp.json`: the same entry, in VS Code's older editor-managed format

`copilot-setup` detects how it was launched. Because it was run from a Git URL, the files it writes start the server the same way, with `uvx --from git+https://github.com/rajeevkanth/ng-migrator ng-migrator mcp`. They contain no machine-specific paths, so the files can be committed and shared. The rulebook is bundled in the package, so `--rules` is optional.

| Option | Effect |
|---|---|
| `--global` | Install once for every workspace: the agent goes to your VS Code user profile (`prompts/ng-migrator.agent.md`, read by classic Copilot Chat) and to `~/.copilot/agents/` (read by Copilot agent-host sessions, `$COPILOT_HOME` if set), and the server is merged into the user `mcp.json`. Nothing is written to the workspace. `--user-dir` points at another profile, such as VS Code Insiders. |
| `--pin` | Pin to the exact commit you ran (reproducible; update by re-running with `--pin`) |
| `--source git --git-url URL` | Point at a specific repository or fork |
| `--source pypi` | Use `uvx ng-migrator`, once the package is published to PyPI |
| `--source local` | Use this machine's installed executable (development) |

Without `--pin`, `uvx` caches the first version it downloads. Run `uvx --refresh --from git+… ng-migrator --help` to pick up new commits.

## Developing ng-migrator

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/ng-migrator copilot-setup        # editable install -> configs use .venv/bin/ng-migrator
```

## First migration run

In VS Code, open Copilot Chat, select the **ng-migrator** agent and say:

```text
Migrate /path/to/legacy-app into /path/to/modern-angular-app
```

That's the whole start. The agent calls `start_migration`, and the server checks Node.js and npm, analyzes the legacy code, scaffolds the Angular 18 workspace (`ng new`, packages, assets) in the background, usually in 2–6 minutes, and reports progress in the chat. Then Copilot generates every unit, the engine builds each tier, and after the last tier it loads every route in headless Chrome. Trust the ng-migrator MCP server when VS Code asks.

Optional terminal tools (`NG="uvx --from git+https://github.com/rajeevkanth/ng-migrator ng-migrator"`):

```bash
$NG doctor                                            # Node.js, npm and registry access
$NG analyze ../legacy-app --out migration-manifest.json   # Stage 1 only
$NG run ../legacy-app --target ../modern-angular-app --dry-run --dump-prompts ./prompts   # preview every prompt
$NG run ../legacy-app --target ../modern-angular-app  # Stages 1-2 from the terminal instead of chat
$NG status --target ../modern-angular-app --watch     # progress
$NG check --target ../modern-angular-app              # runtime check of the current build, read-only
$NG parity --target ../modern-angular-app             # compare with the legacy app, writes PARITY.md
```

The run's state is saved in `<target>/.ng-migrator/`, so you can stop and resume at any time: ask the agent to continue. Asking it to migrate into the same target again re-analyzes and queues only new or changed units. To start over, delete the target folder (or `run ... --reset`).

### `run` options

| Option | Default | Meaning |
|---|---|---|
| `--target` | `modern-angular-app` | Angular workspace to create (or reuse, if `angular.json` exists) |
| `--rules` | bundled rulebook | Rulebook to sanitize and serve to Copilot |
| `--concurrency` | 5 | Maximum leased tasks at once, which caps the number of Copilot subagents working in parallel |
| `--check` | `ng` | Per-tier check: `ng` (full `ng build`) or `tsc` (faster `tsc --noEmit`). The last tier always uses `ng build`. |
| `--max-repairs` | 3 | Repair attempts per unit before it's stubbed |
| `--dry-run` / `--dump-prompts DIR` | | Plan only. Optionally write every unit's prompt and the sanitized rulebook to `DIR`. |
| `--skip-install` / `--skip-vitest` | | Skip npm installs or the Vitest setup |
| `--skip-checks` | | Skip the Node.js / npm-registry preflight that runs before scaffolding |
| `--no-runtime-check` | Don't load every route in headless Chrome after the final build |
| `--no-parity` | Don't compare every route with the legacy app after the final build |

## What "done" means

A run finishes only when the app builds **and** runs: after the final `ng build`, the engine serves the build and opens every route of the legacy app in headless Chrome (Chrome, Chromium or Edge must be installed). Console errors, exceptions and pages that render nothing go back to Copilot as repairs, mapped to the responsible unit through source maps. Run the same check yourself, read-only, with:

```bash
ng-migrator check --target ./modern-app
```

The check server has no backend of its own. Routes whose API calls it can't answer (an authorization guard, for example) are reported as **not verified** rather than as defects, and the run still finishes. To verify them, run the legacy backend and give its base URL: tell the agent to call `run_build` with `api_backend` set to it, set `NG_MIGRATOR_API_BACKEND` for the MCP server, or pass `--api-backend URL` to `check` and `parity`. Extra headers, such as an auth cookie, go in `NG_MIGRATOR_API_HEADERS` as JSON.

It must also **look and behave like the legacy app**:

- **Global look and feel.** Setup brings over what the legacy build assembled globally:
  - bower packages are installed into `legacy-vendor/`, and their CSS and scripts (jQuery plugins, chart and map libraries) go into `angular.json`, in dependency order; AngularJS and its plugins are left out.
  - the Sass theme is compiled (gulp-inject blocks filled, Dart Sass incompatibilities rewritten) into `src/legacy-theme/theme.css`.
  - vendor image folders, and external fonts and scripts from `index.html`, are copied over.
  - component hosts that the legacy DOM didn't have (`replace: true` directives, routed views) get `display: contents`.
- **Hybrid apps.** If the AngularJS code uses services that already exist in Angular (registered with `downgradeInjectable`), or imports models from the Angular side, the engine finds those files and everything they import. It copies types-only files and gives Copilot a small "port this file to Angular 18" task for the rest, under `src/app/ported/`. The migrated components then inject the real services instead of placeholders.
- **Legacy DOM snapshots.** During setup the engine serves the legacy app with a small instrumentation script, loads every route in headless Chrome and records the markup each directive, component and controller actually rendered. Each Copilot prompt includes its unit's snapshot, so the new component reproduces the legacy element structure and class names that the legacy theme styles. Snapshots are in `.ng-migrator/legacy-dom/`.
- **Parity check.** After the runtime check, the engine serves the legacy app too and compares every route side by side, deterministically (seeded random numbers, a fixed clock, no animations): full-page screenshots and diff images at 1920, 1440, 768 and 375 px wide, the components whose area changed (with legacy | new | diff crops), markup structure per component against the legacy snapshot, text that went missing, elements whose font, colour or position changed, charts or tables that disappeared, and errors only the new app has. Concrete differences go back to Copilot once per unit as "Match the legacy app" repairs. Everything that remains is listed in `PARITY.md`, with the screenshots in `.ng-migrator/parity/`. Run it yourself, read-only, with `ng-migrator parity --target ./modern-app`; turn it off with `run --no-parity`.

Coverage: routes that render a template with no controller get their own page component, partials pulled in with `ng-include` are part of the including unit, and the legacy `assets/`, `img/`, `images/`, `fonts/`, `media/` and `static/` folders are copied into `public/` with the same URLs. LESS stylesheets are not migrated.

Re-running `ng-migrator run` on an existing target resumes: unchanged units keep their results, and only new or changed units are queued.

## MCP tools (used by the agent)

| Tool | Purpose |
|---|---|
| `start_migration` | Stages 1-2 in the background: preflight, analysis, `ng new`, packages, assets, work queue (resumes an existing run) |
| `setup_status` | Progress of `start_migration`; waits up to ~25 s per call |
| `analyze(source_dir)` | Stage 1 summary |
| `get_rulebook(target_dir)` | Sanitized rulebook, loaded once per conversation |
| `next_task(target_dir)` | Returns `migrate`, `repair`, `build`, `wait` or `done` |
| `submit_artifact(...)` | Code for a leased unit: `ts_code`, `html_code`, `scss_code`, `spec_code`, `public_interface_summary`, `additional_files` |
| `release_task(...)` | Hand a lease back |
| `reopen_unit(target_dir, unit_id, reason)` | Queue a repair for a unit already submitted, when the agent finds a defect in it (at most 2 per unit) |
| `reclaim_tasks(target_dir)` | Free leases held by an earlier chat (also done by `start_migration` on resume) |
| `run_build(target_dir)` | Tier build, error mapping, repair queueing and stubs; after the last tier, the runtime and parity checks. Runs in the background: each call answers within about 45 s with the result or `state: running`, so call it again until the result arrives |
| `status(target_dir)` | Progress |

The engine enforces planned file paths and exported names, because downstream tiers import them before they exist. It refuses writes outside `src/` and won't let a unit overwrite a file owned by another unit.

## Corporate networks (blocked PyPI or npm)

Many company-managed devices block the public package registries (`files.pythonhosted.org` for Python packages, `registry.npmjs.org` for npm) and provide an internal mirror instead, such as Artifactory, Nexus or Azure Artifacts. On those networks `uvx` fails while installing ng-migrator's dependencies, and `ng new` fails while scaffolding.

Run `ng-migrator doctor` (or `uvx --from git+https://github.com/rajeevkanth/ng-migrator ng-migrator doctor`) to see which registry is blocked. `ng-migrator run` performs the npm part of the same check before it scaffolds. Then point both tools at your organization's mirror:

```bash
# Python packages: uv reads this file, including when VS Code starts the MCP server
mkdir -p ~/.config/uv
cat > ~/.config/uv/uv.toml <<'TOML'
[[index]]
url = "https://<your-mirror>/pypi/simple/"
default = true
TOML

# npm packages (Angular CLI, ng new, npm install)
npm config set registry https://<your-mirror>/npm/
```

Ask your IT or platform team for the mirror URLs. `doctor` treats a mirror that answers through HTTPS inspection (a company certificate) as reachable, because npm and uv use the system's trusted certificates.

## Library mapping

`<target>/package-map.json` is created from defaults on the first run and is yours to edit. The defaults include `angular-ui-bootstrap` → `@ng-bootstrap/ng-bootstrap@^17`, `moment` → `date-fns`, `angular-translate` → `@ngx-translate/core`, and `ui-router`/`ngRoute` → `@angular/router`. The replacements are installed with npm, and each prompt names them so that the generated code imports the right packages.

## Limitations

- `.ts` sources are parsed with the JavaScript grammar. Registrations are still found, but typed syntax can confuse DI extraction.
- `EventBusService` payloads start as `unknown`. Tighten `AppEvents` in `src/app/core/event-bus.service.ts` once the consumers have been migrated.
- Directives that compile HTML at runtime, `ng-include` chains and dynamic `templateUrl` functions are flagged in warnings and need a human.
- Throughput depends on how many subagents Copilot runs in parallel. Without subagents, units are processed one at a time, still in tier and wave order.

## Development

```bash
.venv/bin/pytest -q
```
