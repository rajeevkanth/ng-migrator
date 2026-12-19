"""Pydantic schemas shared by every stage: manifest, AST units, agent output, work queue, build diagnostics."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


# --------------------------------------------------------------------------- #
# Stage 1: static analysis
# --------------------------------------------------------------------------- #


class UnitKind(str, Enum):
    CONSTANT = "constant"
    VALUE = "value"
    UTILITY = "utility"
    EVENT_BUS = "event_bus"
    SERVICE = "service"
    FACTORY = "factory"
    PROVIDER = "provider"
    CONTROLLER = "controller"
    DIRECTIVE = "directive"
    COMPONENT = "component"
    PAGE = "page"  # a routed template with no controller of its own
    FILTER = "filter"
    ROUTING = "routing"
    APP_ROOT = "app_root"


INJECTABLE_KINDS = {UnitKind.CONSTANT, UnitKind.VALUE, UnitKind.SERVICE, UnitKind.FACTORY, UnitKind.PROVIDER}
SERVICE_KINDS = {UnitKind.SERVICE, UnitKind.FACTORY, UnitKind.PROVIDER}
VIEW_KINDS = {UnitKind.CONTROLLER, UnitKind.DIRECTIVE, UnitKind.COMPONENT, UnitKind.PAGE, UnitKind.FILTER}


class SourceSpan(BaseModel):
    """A byte range in a legacy source file that belongs to a unit."""

    file: str  # relative to the source root, POSIX separators
    start_byte: int
    end_byte: int
    start_line: int  # 1-based
    end_line: int


class EventUsage(BaseModel):
    name: str
    verb: str  # "$broadcast" | "$emit" | "$on"
    via_root_scope: bool
    file: str
    line: int
    unit_id: str | None = None


class EventContract(BaseModel):
    name: str
    emitters: list[str] = Field(default_factory=list)  # unit ids
    listeners: list[str] = Field(default_factory=list)
    via_root_scope: bool = False


class RouteDef(BaseModel):
    path: str
    controller: str | None = None
    component: str | None = None
    template_url: str | None = None
    template_file: str | None = None
    redirect_to: str | None = None
    state_name: str | None = None  # ui-router state name
    page_unit: str | None = None  # unit id of the page component that renders template_file
    parent_state: str | None = None  # ui-router `parent:` key (dotted state names imply it otherwise)


class MigrationUnit(BaseModel):
    id: str  # e.g. "service:UserService"
    name: str
    kind: UnitKind
    module: str | None = None
    source_file: str | None = None
    spans: list[SourceSpan] = Field(default_factory=list)
    di_tokens: list[str] = Field(default_factory=list)  # raw DI names, in order
    internal_deps: list[str] = Field(default_factory=list)  # resolved project unit ids
    builtin_deps: list[str] = Field(default_factory=list)  # $http, $q, ...
    external_deps: list[str] = Field(default_factory=list)  # third-party / unresolved tokens
    deferred_deps: list[str] = Field(default_factory=list)  # edges removed to break cycles
    template_url: str | None = None
    template_files: list[str] = Field(default_factory=list)
    inline_template: str | None = None
    events: list[EventUsage] = Field(default_factory=list)
    routes: list[RouteDef] = Field(default_factory=list)
    tier: int = -1
    wave: int = 0
    # Target-side plan (deterministic so downstream tiers can import before generation).
    class_name: str = ""
    target_ts_path: str = ""  # relative to the Angular workspace root
    selector: str | None = None
    # Set when the engine handles the unit itself and Copilot gets no task, with the reason.
    inlined: str | None = None
    # Directives/components this one requires as an ancestor (`require: '^parent'`), as unit ids.
    requires: list[str] = Field(default_factory=list)
    # Included partials (ng-include, $uibModal templates in markup) owned by another unit: path -> unit id.
    included_units: dict[str, str] = Field(default_factory=dict)
    # A directive with a template given as a function (no static template to pair).
    has_view: bool = False
    # An attribute directive that renders a template around its element's content (transclude): it becomes
    # a component with an attribute selector and <ng-content>, and the host keeps its own classes.
    attribute_component: bool = False
    # `replace: true` with a static template: the legacy template's root element is the host (users write
    # `<aside appX>`), so the DOM matches the legacy app's. host_attrs is the root's attribute text.
    host_tag: str | None = None
    host_attrs: str = ""
    # Existing Angular (2+) code of a hybrid app (a `downgradeInjectable` service, or a file it or the AngularJS
    # code imports), relative to the source root. It is ported to Angular 18, not rewritten from AngularJS.
    ported_from: str | None = None
    # A ported file that holds only types (interfaces, type aliases, enums): the engine copies it as is.
    ported_copy: bool = False


class Tier(BaseModel):
    index: int
    label: str
    waves: list[list[str]] = Field(default_factory=list)  # each wave runs in parallel

    @property
    def unit_ids(self) -> list[str]:
        return [u for wave in self.waves for u in wave]


class ThirdPartyDep(BaseModel):
    name: str
    version: str | None = None
    source: str  # "package.json" | "bower.json" | "angular.module"


class MigrationManifest(BaseModel):
    source_root: str
    files_scanned: int = 0
    js_files: list[str] = Field(default_factory=list)
    html_files: list[str] = Field(default_factory=list)
    modules: dict[str, list[str]] = Field(default_factory=dict)  # module -> required modules
    units: dict[str, MigrationUnit] = Field(default_factory=dict)
    tiers: list[Tier] = Field(default_factory=list)
    events: dict[str, EventContract] = Field(default_factory=dict)
    third_party: list[ThirdPartyDep] = Field(default_factory=list)
    cycles_broken: list[list[str]] = Field(default_factory=list)
    unpaired_templates: list[str] = Field(default_factory=list)
    coverage_gaps: list[str] = Field(default_factory=list)  # legacy code the analysis did not turn into units
    warnings: list[str] = Field(default_factory=list)

    def unit(self, unit_id: str) -> MigrationUnit:
        return self.units[unit_id]


# --------------------------------------------------------------------------- #
# Stage 3: agent output (submitted by Copilot through MCP)
# --------------------------------------------------------------------------- #


class GeneratedFile(BaseModel):
    path: str = Field(description="Workspace-relative path under src/, e.g. src/app/users/user.model.ts")
    content: str


class MigratedArtifact(BaseModel):
    """What the Copilot agent submits for a migrate / repair task (validated by submit_artifact)."""

    ts_file_path: str = Field(description="Workspace-relative path of the main .ts file (echo the planned path).")
    ts_code: str = Field(description="Complete contents of the main .ts file.")
    html_file_path: str = Field(default="", description="Workspace-relative path of the external template, or empty.")
    html_code: str = Field(default="", description="Complete external template, or empty if none/inline.")
    scss_code: str = Field(default="", description="Component styles, or empty.")
    spec_code: str = Field(default="", description="Vitest spec (.spec.ts) for the unit, or empty.")
    public_interface_summary: str = Field(
        description="TypeScript declaration-only summary of the exported API (class/interface/type signatures, "
        "selector, inputs/outputs, pipe name, injection token names). No implementations."
    )
    additional_files: list[GeneratedFile] = Field(
        default_factory=list,
        description="Optional extra files (e.g. shared model interfaces). Keep to a minimum.",
    )


# --------------------------------------------------------------------------- #
# Stage 4: build diagnostics & run state
# --------------------------------------------------------------------------- #


class BuildDiagnostic(BaseModel):
    code: str  # "TS2339" / "NG8001"
    message: str
    file: str | None = None  # workspace-relative, POSIX
    line: int | None = None
    column: int | None = None

    def render(self) -> str:
        loc = f"{self.file}:{self.line}:{self.column}" if self.file else "<unknown location>"
        return f"{loc} - error {self.code}: {self.message}"


class BuildResult(BaseModel):
    ok: bool
    exit_code: int
    command: str
    output: str
    diagnostics: list[BuildDiagnostic] = Field(default_factory=list)


class UnitStatus(str, Enum):
    PENDING = "pending"
    LEASED = "leased"  # handed to an agent, awaiting submit_artifact
    GENERATED = "generated"  # files written, awaiting a green build
    NEEDS_REPAIR = "needs_repair"  # last build reported errors in this unit's files
    PASSED = "passed"  # its tier built cleanly
    STUBBED = "stubbed"  # circuit breaker tripped


class UnitResult(BaseModel):
    unit_id: str
    status: UnitStatus = UnitStatus.PENDING
    written_files: list[str] = Field(default_factory=list)
    public_interface_summary: str = ""
    repair_attempts: int = 0
    releases: int = 0  # times an agent gave the task back without submitting
    parity_rounds: int = 0  # repair tasks queued because the unit differs from the legacy app
    reopens: int = 0  # times the agent reopened the unit (reopen_unit) to fix a defect it found
    last_errors: list[str] = Field(default_factory=list)
    lease_token: str | None = None
    lease_kind: str | None = None  # "migrate" | "repair"
    leased_at: float | None = None


class RunState(BaseModel):
    """Persisted to <target>/.ng-migrator/state.json so an interrupted run can resume."""

    source_root: str
    target_root: str
    max_repairs: int = 3
    concurrency: int = 5
    check: str = "ng"  # "ng" (ng build) | "tsc" (tsc --noEmit, final tier still uses ng build)
    current_tier: int = 0
    current_wave: int = 0
    results: dict[str, UnitResult] = Field(default_factory=dict)
    completed_tiers: list[int] = Field(default_factory=list)
    build_history: list[str] = Field(default_factory=list)  # short summaries
    runtime_check: bool = True  # after the final build, load every route in headless Chrome
    parity_check: bool = True  # then compare every route with the legacy app (PARITY.md)
    parity_done: bool = False
    api_backend: str | None = None  # base URL the check servers forward API calls to (else NG_MIGRATOR_API_BACKEND)
    unverified_routes: list[str] = Field(default_factory=list)  # failed only for lack of a backend (last check)
    finished: bool = False


class TaskKind(str, Enum):
    MIGRATE = "migrate"  # generate a unit from legacy source
    REPAIR = "repair"  # fix compiler errors in a unit's generated files
    BUILD = "build"  # all units of the current wave are in: call run_build
    WAIT = "wait"  # other agents hold leases on the remaining work
    DONE = "done"


class WorkTask(BaseModel):
    """What next_task hands to the Copilot agent."""

    kind: TaskKind
    unit_id: str | None = None
    tier: int | None = None
    wave: int | None = None
    lease_token: str | None = None
    instructions: str = ""  # full prompt for MIGRATE / REPAIR
    message: str = ""  # short human-readable status
