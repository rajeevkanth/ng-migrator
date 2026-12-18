"""Stage 1: static analysis of an AngularJS 1.x codebase and topological tiering.

Walks the source tree, parses every .js/.ts file with tree-sitter-javascript, extracts
module declarations, registrations (service, factory, provider, controller, directive,
component, filter, constant, value, config, run), DI tokens, templates, route tables and
$rootScope event usage, then groups everything into five execution tiers. Each tier is
split into waves: units in one wave are independent and can be migrated in parallel.

The analysis is fully deterministic: files, units and edges are always visited in sorted
order, so the same source tree always yields the same manifest.
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import tree_sitter_javascript as tsjs
import tree_sitter_typescript as tsts
from tree_sitter import Language, Node, Parser

from .models import (
    INJECTABLE_KINDS,
    SERVICE_KINDS,
    VIEW_KINDS,
    EventContract,
    EventUsage,
    MigrationManifest,
    MigrationUnit,
    RouteDef,
    SourceSpan,
    ThirdPartyDep,
    Tier,
    UnitKind,
)

IGNORED_DIRS = {"node_modules", "bower_components", "dist", "vendor", ".git", "coverage", ".ng-migrator"}
SOURCE_EXTS = {".js", ".ts"}
TEMPLATE_EXTS = {".html", ".htm"}
IGNORED_FILE_RE = re.compile(
    r"(\.spec\.|\.test\.|_spec\.|_test\.|\.min\.js$|\.d\.ts$|"
    r"^(gruntfile|gulpfile|karma\.conf|protractor\.conf|webpack\.config|rollup\.config|"
    r"babel\.config|\.eslintrc|jest\.config)\b)",
    re.IGNORECASE,
)

REGISTRATION_KINDS = {
    "service": UnitKind.SERVICE,
    "factory": UnitKind.FACTORY,
    "provider": UnitKind.PROVIDER,
    "controller": UnitKind.CONTROLLER,
    "directive": UnitKind.DIRECTIVE,
    "component": UnitKind.COMPONENT,
    "filter": UnitKind.FILTER,
    "constant": UnitKind.CONSTANT,
    "value": UnitKind.VALUE,
}
BLOCK_KINDS = {"config", "run"}
ROUTING_TOKENS = {"$routeProvider", "$stateProvider", "$urlRouterProvider", "$locationProvider"}
EVENT_VERBS = {"$broadcast", "$emit", "$on"}

TIER_LABELS = {
    0: "Constants, values, utilities & event contracts",
    1: "Leaf services",
    2: "Composite services",
    3: "Views: controllers, components, directives, filters",
    4: "Routing & app bootstrap",
}
BASE_TIER = {
    UnitKind.CONSTANT: 0,
    UnitKind.VALUE: 0,
    UnitKind.UTILITY: 0,
    UnitKind.EVENT_BUS: 0,
    UnitKind.SERVICE: 1,
    UnitKind.FACTORY: 1,
    UnitKind.PROVIDER: 1,
    UnitKind.CONTROLLER: 3,
    UnitKind.DIRECTIVE: 3,
    UnitKind.COMPONENT: 3,
    UnitKind.PAGE: 3,
    UnitKind.FILTER: 3,
    UnitKind.ROUTING: 4,
    UnitKind.APP_ROOT: 4,
}

# Existing Angular code of a hybrid app is mirrored here (its relative imports keep working).
PORTED_DIR = "src/app/ported"
PROJECT_MARKERS = ("angular.json", "package.json")
PORT_SKIP_DIRS = IGNORED_DIRS | {"bin", "obj", "packages", "wwwroot", "Scripts"}
TYPE_ONLY_NODES = {"interface_declaration", "type_alias_declaration", "enum_declaration", "import_statement",
                   "comment", "empty_statement", "ambient_declaration"}
INJECTABLE_CLASS_RE = re.compile(r"@Injectable\s*\([^)]*\)\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(\w+)")

EVENT_BUS_ID = "event_bus:EventBusService"
ROUTING_ID = "routing:AppRoutes"
APP_ROOT_ID = "app_root:AppComponent"

_JS_LANGUAGE = Language(tsjs.language())
_TS_LANGUAGE = Language(tsts.language_typescript())  # TypeScript AngularJS code (typed params, static $inject)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _parser(rel: str = "") -> Parser:
    return Parser(_TS_LANGUAGE if rel.endswith(".ts") else _JS_LANGUAGE)


def kebab(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", name)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", s)
    return s.strip("-").lower() or "unit"


def pascal(name: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in kebab(name).split("-") if part)


def camel(name: str) -> str:
    p = pascal(name)
    return p[:1].lower() + p[1:]


def _strip_suffix(name: str, suffixes: tuple[str, ...]) -> str:
    for suf in suffixes:
        if name.endswith(suf) and len(name) > len(suf):
            return name[: -len(suf)]
    return name


def _walk(node: Node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


class _File:
    """A parsed legacy source file."""

    def __init__(self, rel: str, src: bytes, tree):
        self.rel = rel
        self.src = src
        self.root: Node = tree.root_node

    def text(self, node: Node) -> str:
        return self.src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")

    def string_value(self, node: Node | None) -> str | None:
        if node is None:
            return None
        if node.type == "string":
            return "".join(self.text(c) for c in node.named_children)
        if node.type == "template_string" and not any(c.type == "template_substitution" for c in node.children):
            return self.text(node)[1:-1]
        if node.type == "binary_expression":  # 'a/' + 'b.html'
            left = self.string_value(node.child_by_field_name("left"))
            right = self.string_value(node.child_by_field_name("right"))
            if left is not None and right is not None:
                return left + right
        return None

    def span(self, node: Node) -> SourceSpan:
        return SourceSpan(
            file=self.rel,
            start_byte=node.start_byte,
            end_byte=node.end_byte,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
        )


def _member_parts(f: _File, node: Node) -> tuple[Node | None, str | None]:
    """For `a.b`, return (node a, 'b')."""
    if node is None or node.type != "member_expression":
        return None, None
    prop = node.child_by_field_name("property")
    return node.child_by_field_name("object"), f.text(prop) if prop else None


def _args(node: Node) -> list[Node]:
    args = node.child_by_field_name("arguments")
    return [c for c in args.named_children if c.type != "comment"] if args else []


def _is_angular_module_call(f: _File, node: Node) -> bool:
    if node.type != "call_expression":
        return False
    obj, prop = _member_parts(f, node.child_by_field_name("function"))
    return prop == "module" and obj is not None and f.text(obj) == "angular"


# --------------------------------------------------------------------------- #
# Per-file extraction
# --------------------------------------------------------------------------- #


@dataclass
class _Registration:
    kind: str  # registration method name (service, controller, config, ...)
    name: str | None
    module: str | None
    file: _File
    call: Node
    definition: Node | None
    name_expr: Node | None = None  # `.component(homeComponent.selector, homeComponent)`: resolved later


@dataclass
class _Resolved:
    tokens: list[str] = field(default_factory=list)
    spans: list[SourceSpan] = field(default_factory=list)
    body_nodes: list[Node] = field(default_factory=list)  # subtrees to search for templates etc.
    controller_ref: str | None = None  # `controller: 'FooCtrl'` string reference


class _FileIndex:
    """Top-level named declarations in a file, for resolving `.service('X', XService)`."""

    def __init__(self, f: _File):
        self.decls: dict[str, Node] = {}
        self.inject: dict[str, Node] = {}  # Name -> array node from `Name.$inject = [...]`
        self.imports: dict[str, tuple[str, str]] = {}  # local name -> (module specifier, exported name)
        for n in _walk(f.root):
            if n.type == "import_statement":
                spec = f.string_value(n.child_by_field_name("source"))
                for s in _walk(n):
                    if spec and s.type == "import_specifier":
                        name, alias = s.child_by_field_name("name"), s.child_by_field_name("alias")
                        if name is not None:
                            self.imports[f.text(alias or name)] = (spec, f.text(name))
                continue
            if n.type in ("function_declaration", "class_declaration", "abstract_class_declaration",
                          "generator_function_declaration"):
                name = n.child_by_field_name("name")
                if name is not None:
                    self.decls.setdefault(f.text(name), n)
            elif n.type == "variable_declarator":
                name, value = n.child_by_field_name("name"), n.child_by_field_name("value")
                if name is not None and value is not None and value.type in (
                    "function_expression",
                    "function",
                    "arrow_function",
                    "class",
                    "array",
                    "object",
                ):
                    self.decls.setdefault(f.text(name), n)
            elif n.type == "assignment_expression":
                obj, prop = _member_parts(f, n.child_by_field_name("left"))
                right = n.child_by_field_name("right")
                if prop == "$inject" and obj is not None and right is not None and right.type == "array":
                    self.inject[f.text(obj)] = n.parent if n.parent is not None else n


def _params(f: _File, fn: Node) -> list[str]:
    params = fn.child_by_field_name("parameters")
    if params is None:
        single = fn.child_by_field_name("parameter")  # arrow fn `x => ...`
        return [f.text(single)] if single is not None else []
    out = []
    for p in params.named_children:
        if p.type in ("required_parameter", "optional_parameter"):  # TypeScript: `private $http: IHttpService`
            p = p.child_by_field_name("pattern") or p
        if p.type == "identifier":
            out.append(f.text(p))
        elif p.type == "assignment_pattern":
            left = p.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                out.append(f.text(left))
    return out


def _class_ctor_params(f: _File, cls: Node) -> list[str]:
    body = cls.child_by_field_name("body")
    if body is None:
        return []
    for m in body.named_children:  # `static $inject = ['$http', ...]` wins over parameter names
        if m.type in ("public_field_definition", "field_definition"):
            name = m.child_by_field_name("name") or m.child_by_field_name("property")
            value = m.child_by_field_name("value")
            if name is not None and f.text(name) == "$inject" and value is not None and value.type == "array":
                return [v for v in (f.string_value(e) for e in value.named_children) if v]
    for m in body.named_children:
        if m.type == "method_definition":
            name = m.child_by_field_name("name")
            if name is not None and f.text(name) == "constructor":
                return _params(f, m)
    return []


def _decl_value(decl: Node) -> Node | None:
    return decl.child_by_field_name("value") if decl.type == "variable_declarator" else decl


def _resolve_definition(f: _File, idx: _FileIndex, node: Node | None, depth: int = 0, resolver=None) -> _Resolved:
    """Resolve a registration's definition into DI tokens, spans and body subtrees."""
    res = _Resolved()
    if node is None or depth > 4:
        return res
    t = node.type
    if t in ("as_expression", "satisfies_expression", "parenthesized_expression", "non_null_expression") and node.named_children:
        return _resolve_definition(f, idx, node.named_children[0], depth + 1, resolver)
    if t == "array":
        elems = [c for c in node.named_children if c.type != "comment"]
        tokens = [f.string_value(e) for e in elems[:-1]]
        res.tokens = [tok for tok in tokens if tok]
        if elems:
            inner = _resolve_definition(f, idx, elems[-1], depth + 1, resolver)
            res.spans += inner.spans
            res.body_nodes += inner.body_nodes or [elems[-1]]
            res.controller_ref = inner.controller_ref
        return res
    if t in ("function_expression", "function", "arrow_function", "function_declaration", "generator_function_declaration"):
        res.tokens = _params(f, node)
        res.body_nodes.append(node)
        return res
    if t in ("class", "class_declaration", "abstract_class_declaration"):
        res.tokens = _class_ctor_params(f, node)
        res.body_nodes.append(node)
        body = node.child_by_field_name("body")
        for m in body.named_children if body is not None else []:
            key, value = _keyed_values(f, m)
            if key == "controller" and value is not None:  # class-based directive: `public controller = HeaderCtrl`
                ref = f.string_value(value)
                if ref:
                    res.controller_ref = ref.split(" as ")[0].strip()
                else:
                    inner = _resolve_definition(f, idx, value, depth + 1, resolver)
                    res.tokens += inner.tokens
                    res.spans += inner.spans
        return res
    if t == "identifier":
        name = f.text(node)
        decl = idx.decls.get(name)
        if decl is not None:
            res.spans.append(f.span(decl))
            target = _decl_value(decl)
            inner = _resolve_definition(f, idx, target, depth + 1, resolver)
            res.tokens, res.body_nodes, res.controller_ref = inner.tokens, inner.body_nodes, inner.controller_ref
            res.spans += inner.spans
        elif resolver is not None and (found := resolver(f, name)) is not None:
            # Declared in another file (`import { HomeController } from './home.controller'`): its code and DI
            # tokens count; its subtrees belong to that file, so they are not searched for templates here.
            of, oidx, odecl = found
            inner = _resolve_definition(of, oidx, _decl_value(odecl), depth + 1, resolver)
            res.spans += [of.span(_statement(odecl))] + inner.spans
            res.tokens, res.controller_ref = inner.tokens, inner.controller_ref
        if name in idx.inject:
            inj_stmt = idx.inject[name]
            res.spans.append(f.span(inj_stmt))
            arr = next((n for n in _walk(inj_stmt) if n.type == "array"), None)
            if arr is not None:
                res.tokens = [v for v in (f.string_value(e) for e in arr.named_children) if v]
        return res
    if t == "object":  # component definition object
        res.body_nodes.append(node)
        for pair in node.named_children:
            if pair.type != "pair":
                continue
            key = _pair_key(f, pair)
            if key == "controller":
                value = pair.child_by_field_name("value")
                ref = f.string_value(value)
                if ref is not None:
                    res.controller_ref = ref.split(" as ")[0].strip()
                else:
                    inner = _resolve_definition(f, idx, value, depth + 1, resolver)
                    res.tokens += inner.tokens
                    res.spans += inner.spans
                    res.body_nodes += inner.body_nodes
        return res
    return res


def _statement(decl: Node) -> Node:
    """The whole declaration statement (`export const x = {...};`) of a declarator or class."""
    n = decl
    while n.parent is not None and n.parent.type in ("lexical_declaration", "variable_declaration", "export_statement"):
        n = n.parent
    return n


def _keyed_values(f: _File, n: Node) -> tuple[str | None, Node | None]:
    """(key, value) of an object pair or of a class field (`public templateUrl = '...'`)."""
    if n.type == "pair":
        return _pair_key(f, n), n.child_by_field_name("value")
    if n.type in ("public_field_definition", "field_definition"):
        name = n.child_by_field_name("name") or n.child_by_field_name("property")
        return (f.text(name) if name is not None else None), n.child_by_field_name("value")
    return None, None


def _object_string(f: _File, obj: Node | None, key: str) -> str | None:
    """`{selector: 'homeComponent'}` -> 'homeComponent'."""
    while obj is not None and obj.type in ("as_expression", "satisfies_expression", "parenthesized_expression") and obj.named_children:
        obj = obj.named_children[0]
    if obj is None or obj.type != "object":
        return None
    for pair in obj.named_children:
        if pair.type == "pair" and _pair_key(f, pair) == key:
            return f.string_value(pair.child_by_field_name("value"))
    return None


def _pair_key(f: _File, pair: Node) -> str | None:
    key = pair.child_by_field_name("key")
    if key is None:
        return None
    if key.type == "string":
        return f.string_value(key)
    return f.text(key)


def _find_templates(f: _File, nodes: list[Node]) -> tuple[str | None, str | None, str | None]:
    """Return (templateUrl, inline template, controller string ref) found inside the subtrees."""
    template_url = inline = ctrl = None
    for root in nodes:
        for n in _walk(root):
            key, value = _keyed_values(f, n)
            if key is None:
                continue
            if key == "templateUrl" and template_url is None:
                template_url = f.string_value(value)
            elif key == "template" and inline is None:
                inline = f.string_value(value)
                if inline is None and value is not None and value.type in ("array", "call_expression"):
                    inline = f.text(value)  # ['<div>', '</div>'].join('') etc.
            elif key == "controller" and ctrl is None:
                ref = f.string_value(value)
                if ref:
                    ctrl = ref.split(" as ")[0].strip()
    return template_url, inline, ctrl


def _find_registrations(f: _File) -> tuple[list[_Registration], dict[str, list[str]]]:
    regs: list[_Registration] = []
    module_decls: dict[str, list[str]] = {}
    module_vars: dict[str, str] = {}

    def module_of(node: Node | None, depth: int = 0) -> tuple[bool, str | None]:
        """Is `node` an angular module expression? If so, which module."""
        if node is None or depth > 64:
            return False, None
        if node.type == "parenthesized_expression" and node.named_children:
            return module_of(node.named_children[0], depth + 1)
        if node.type == "identifier":
            name = f.text(node)
            return (name in module_vars), module_vars.get(name)
        if node.type != "call_expression":
            return False, None
        if _is_angular_module_call(f, node):
            args = _args(node)
            return True, f.string_value(args[0]) if args else None
        obj, prop = _member_parts(f, node.child_by_field_name("function"))
        if prop in REGISTRATION_KINDS or prop in BLOCK_KINDS:
            return module_of(obj, depth + 1)
        return False, None

    # Pass 1: module declarations + variables bound to modules.
    for n in _walk(f.root):
        if _is_angular_module_call(f, n):
            args = _args(n)
            mod = f.string_value(args[0]) if args else None
            if mod and len(args) >= 2 and args[1].type == "array":
                module_decls[mod] = [v for v in (f.string_value(e) for e in args[1].named_children) if v]
        if n.type == "variable_declarator":
            name, value = n.child_by_field_name("name"), n.child_by_field_name("value")
            if name is not None and value is not None:
                is_mod, mod = module_of(value)
                if is_mod:
                    module_vars[f.text(name)] = mod or "?"

    # Pass 2: registrations.
    for n in _walk(f.root):
        if n.type != "call_expression":
            continue
        obj, prop = _member_parts(f, n.child_by_field_name("function"))
        if prop not in REGISTRATION_KINDS and prop not in BLOCK_KINDS:
            continue
        is_mod, mod = module_of(obj)
        if not is_mod:
            continue
        args = _args(n)
        if prop in BLOCK_KINDS:
            regs.append(_Registration(prop, None, mod, f, n, args[0] if args else None))
            continue
        if not args:
            continue
        if args[0].type == "object":  # .controller({A: fnA, B: fnB})
            for pair in args[0].named_children:
                if pair.type == "pair":
                    regs.append(_Registration(prop, _pair_key(f, pair), mod, f, n, pair.child_by_field_name("value")))
            continue
        name = f.string_value(args[0])
        if name:
            regs.append(_Registration(prop, name, mod, f, n, args[1] if len(args) > 1 else None))
        elif args[0].type in ("member_expression", "identifier"):  # name held by a (possibly imported) object
            regs.append(_Registration(prop, None, mod, f, n, args[1] if len(args) > 1 else None, name_expr=args[0]))
    return regs, module_decls


def _find_events(f: _File) -> list[tuple[int, EventUsage]]:
    out = []
    for n in _walk(f.root):
        if n.type != "call_expression":
            continue
        obj, prop = _member_parts(f, n.child_by_field_name("function"))
        if prop not in EVENT_VERBS:
            continue
        args = _args(n)
        name = f.string_value(args[0]) if args else None
        if not name or name.startswith("$"):  # $destroy, $routeChangeSuccess, ... are framework events
            continue
        via_root = obj is not None and "rootscope" in f.text(obj).lower()
        out.append(
            (n.start_byte, EventUsage(name=name, verb=prop, via_root_scope=via_root, file=f.rel, line=n.start_point[0] + 1))
        )
    return out


def _find_routes(f: _File, nodes: list[Node]) -> list[RouteDef]:
    """Route tables from $routeProvider.when/otherwise and $stateProvider.state, in source order."""
    found: list[tuple[int, int]] = []  # (position of the method name, index into routes)
    routes: list[RouteDef] = []
    for root in nodes:
        for n in _walk(root):
            if n.type != "call_expression":
                continue
            fn = n.child_by_field_name("function")
            _, prop = _member_parts(f, fn)
            args = _args(n)
            before = len(routes)
            if prop == "when" and len(args) >= 2 and args[1].type == "object":
                path = f.string_value(args[0])
                if path is not None:
                    routes.append(_route_from_object(f, args[1], RouteDef(path=path)))
            elif prop == "otherwise" and args:
                if args[0].type == "object":
                    routes.append(_route_from_object(f, args[0], RouteDef(path="**")))
                else:
                    routes.append(RouteDef(path="**", redirect_to=f.string_value(args[0])))
            elif prop == "state" and args:
                if len(args) >= 2 and args[1].type == "object":
                    r = _route_from_object(f, args[1], RouteDef(path="", state_name=f.string_value(args[0])))
                    routes.append(r)
                elif args[0].type == "object":
                    r = _route_from_object(f, args[0], RouteDef(path=""))
                    routes.append(r)
            if len(routes) > before:
                prop_node = fn.child_by_field_name("property") if fn is not None else None
                found.append(((prop_node or n).start_byte, before))
    return [routes[i] for _, i in sorted(found)]


def _route_from_object(f: _File, obj: Node, route: RouteDef) -> RouteDef:
    for pair in obj.named_children:
        if pair.type != "pair":
            continue
        key, value = _pair_key(f, pair), pair.child_by_field_name("value")
        sval = f.string_value(value)
        if key == "url" and sval is not None:
            route.path = sval
        elif key == "templateUrl":
            route.template_url = sval
        elif key == "controller" and sval:
            route.controller = sval.split(" as ")[0].strip()
        elif key == "component":
            route.component = sval
        elif key == "template" and sval and not route.component:
            only = re.fullmatch(r"\s*<([a-z][\w]*-[\w-]*)(\s[^>]*)?>\s*</\1>\s*", sval)
            if only:  # `template: '<home-component></home-component>'` renders that component
                route.component = camel(only.group(1))
        elif key == "redirectTo":
            route.redirect_to = sval
        elif key == "name" and sval:
            route.state_name = sval
        elif key == "parent" and sval:
            route.parent_state = sval
    return route


# --------------------------------------------------------------------------- #
# Analyzer
# --------------------------------------------------------------------------- #


class Analyzer:
    def __init__(self, source_root: Path):
        self.root = source_root.resolve()
        self.manifest = MigrationManifest(source_root=str(self.root))
        self._files: dict[str, _File] = {}
        self._html: dict[str, str] = {}
        self._unit_files: dict[str, _File] = {}
        self._indexes: dict[str, _FileIndex] = {}
        self._external: dict[str, _File | None] = {}
        self._import_deps: dict[str, list[str]] = defaultdict(list)  # unit id -> ported units it imports

    # ---- scanning -------------------------------------------------------- #

    def scan(self) -> tuple[list[str], list[str]]:
        js, html = [], []
        for path in sorted(self.root.rglob("*")):
            rel_parts = path.relative_to(self.root).parts
            if any(part in IGNORED_DIRS for part in rel_parts[:-1]) or not path.is_file():
                continue
            rel = PurePosixPath(*rel_parts).as_posix()
            if path.suffix in SOURCE_EXTS and not IGNORED_FILE_RE.search(path.name):
                js.append(rel)
            elif path.suffix in TEMPLATE_EXTS:
                html.append(rel)
        return js, html

    def run(self) -> MigrationManifest:
        m = self.manifest
        js_files, html_files = self.scan()
        m.js_files, m.html_files = js_files, html_files
        m.files_scanned = len(js_files) + len(html_files)
        for rel in html_files:
            self._html[rel] = (self.root / rel).read_text(encoding="utf-8", errors="replace")

        registrations: list[_Registration] = []
        events: list[tuple[str, int, EventUsage]] = []
        for rel in js_files:
            src = (self.root / rel).read_bytes()
            f = _File(rel, src, _parser(rel).parse(src))
            self._files[rel] = f
            regs, decls = _find_registrations(f)
            registrations += regs
            for mod, requires in decls.items():
                m.modules.setdefault(mod, requires)
            events += [(rel, b, e) for b, e in _find_events(f)]
            if not regs and not decls and rel.endswith(".js"):
                self._add_utility(f)

        self._build_units(self._relocate(registrations))
        self._port_existing_angular()
        self._attach_events(events)
        self._pair_ng_controller_templates()
        self._pair_dialog_templates()
        self._build_route_pages()
        self._follow_includes()
        self._find_requires()
        self._find_view_shapes()
        self._resolve_dependencies()
        self._skip_unused_views()
        self._assign_tiers()
        self._plan_targets()
        self._third_party()
        self._unpaired_templates()
        self._coverage()
        return m

    # ---- unit construction ---------------------------------------------- #

    def _new_id(self, kind: UnitKind, name: str) -> str:
        base = f"{kind.value}:{name}"
        uid, i = base, 2
        while uid in self.manifest.units:
            uid, i = f"{base}#{i}", i + 1
        return uid

    def _add_utility(self, f: _File) -> None:
        has_decl = any(
            c.type
            in (
                "function_declaration",
                "class_declaration",
                "lexical_declaration",
                "variable_declaration",
                "export_statement",
                "expression_statement",
            )
            for c in f.root.named_children
        )
        if not has_decl:
            return
        name = PurePosixPath(f.rel).stem
        uid = self._new_id(UnitKind.UTILITY, name)
        self.manifest.units[uid] = MigrationUnit(
            id=uid, name=name, kind=UnitKind.UTILITY, source_file=f.rel, spans=[f.span(f.root)]
        )
        self._unit_files[uid] = f

    # ---- cross-file resolution (TypeScript/ES module style) ------------- #

    def _index(self, f: _File) -> _FileIndex:
        idx = self._indexes.get(f.rel)
        if idx is None:
            idx = self._indexes[f.rel] = _FileIndex(f)
        return idx

    def _import(self, f: _File, name: str) -> tuple[_File, _FileIndex, Node] | None:
        """`import { name } from './x'` in f: the file and declaration it names (relative imports only)."""
        imp = self._index(f).imports.get(name)
        if imp is None or not imp[0].startswith("."):
            return None
        spec, exported = imp
        tf = self._module_file(f, spec)
        if tf is None:
            return None
        tidx = self._index(tf)
        decl = tidx.decls.get(exported)
        return (tf, tidx, decl) if decl is not None else None

    def _module_file(self, f: _File, spec: str) -> _File | None:
        """The source file a relative module specifier in f names."""
        if not spec.startswith("."):
            return None
        base = _normrel((PurePosixPath(f.rel).parent / spec).as_posix())
        for cand in (base, base + ".ts", base + ".js", base + "/index.ts", base + "/index.js"):
            tf = self._files.get(cand) or self._outside(cand)
            if tf is not None:
                return tf
        return None

    def _outside(self, rel: str) -> _File | None:
        """A file imported from outside the scanned tree (or skipped by it), e.g. `../../Angular/Service/x.ts` in
        a hybrid app. It is parsed for the declarations units import; it is not scanned as part of the app."""
        if rel in self._external:
            return self._external[rel]
        path = (self.root / rel).resolve()
        tf = None
        if path.is_file() and path.suffix in SOURCE_EXTS and not IGNORED_FILE_RE.search(path.name):
            src = path.read_bytes()
            tf = _File(rel, src, _parser(rel).parse(src))
        self._external[rel] = tf
        return tf

    def _lookup(self, f: _File, name: str) -> tuple[_File, _FileIndex, Node] | None:
        idx = self._index(f)
        decl = idx.decls.get(name)
        return (f, idx, decl) if decl is not None else self._import(f, name)

    # ---- existing Angular code (hybrid apps) ---------------------------- #

    def _project_root(self) -> Path:
        """The web project the source root belongs to (nearest folder with angular.json/package.json)."""
        for cand in [self.root, *self.root.parents][:5]:
            if any((cand / marker).is_file() for marker in PROJECT_MARKERS):
                return cand
        return self.root

    def _source(self, rel: str) -> _File | None:
        return self._files.get(rel) or self._outside(rel)

    def _downgraded(self) -> dict[str, tuple[_File, str]]:
        """`.factory('homeService', downgradeInjectable(HomeService))` anywhere in the project (a hybrid app's
        Angular services, made injectable in AngularJS): DI token -> (file declaring the class, class name)."""
        found: dict[str, tuple[_File, str]] = {}
        for dirpath, dirnames, filenames in os.walk(self._project_root()):
            dirnames[:] = sorted(d for d in dirnames if d not in PORT_SKIP_DIRS and not d.startswith("."))
            for name in sorted(filenames):
                if not name.endswith(".ts") or IGNORED_FILE_RE.search(name):
                    continue
                path = Path(dirpath) / name
                try:
                    if b"downgradeInjectable" not in path.read_bytes():
                        continue
                except OSError:
                    continue
                f = self._source(_normrel(os.path.relpath(path, self.root).replace(os.sep, "/")))
                if f is None:
                    continue
                for n in _walk(f.root):
                    if n.type != "call_expression":
                        continue
                    _, verb = _member_parts(f, n.child_by_field_name("function"))
                    args = _args(n)
                    if verb not in ("factory", "service") or len(args) != 2 or args[1].type != "call_expression":
                        continue
                    token, inner = f.string_value(args[0]), args[1]
                    if token is None or f.text(inner.child_by_field_name("function")) != "downgradeInjectable":
                        continue
                    cargs = _args(inner)
                    if cargs and cargs[0].type == "identifier":
                        hit = self._lookup(f, f.text(cargs[0]))
                        if hit is not None:
                            found.setdefault(token, (hit[0], f.text(cargs[0])))
        return found

    @staticmethod
    def _relative_specs(f: _File) -> list[str]:
        specs = []
        for n in f.root.named_children:
            if n.type in ("import_statement", "export_statement"):
                spec = f.string_value(n.child_by_field_name("source"))
                if spec and spec.startswith("."):
                    specs.append(spec)
        return specs

    @staticmethod
    def _types_only(f: _File) -> bool:
        for n in f.root.named_children:
            kind = n.type
            if kind == "export_statement":
                decl = n.child_by_field_name("declaration")
                if decl is None:  # export { x } from / export * from
                    continue
                kind = decl.type
            if kind not in TYPE_ONLY_NODES:
                return False
        return True

    def _port_existing_angular(self) -> None:
        """A hybrid app keeps part of its code in Angular already: services exposed to AngularJS with
        `downgradeInjectable`, and the models/helpers the AngularJS code imports (`../../Angular/Service/x`).
        Those files, and everything they import, become units: ported to Angular 18 (types-only files are copied),
        mirrored under PORTED_DIR, so the AngularJS units that inject or import them depend on the real code."""
        m = self.manifest
        angularjs = {s.file for u in m.units.values() for s in u.spans}
        downgraded = self._downgraded()

        def portable(tf: _File | None) -> bool:
            return tf is not None and tf.rel not in angularjs and b"angular.module" not in tf.src

        seeds = [f for f, _ in downgraded.values()]
        importers: dict[str, list[str]] = defaultdict(list)  # AngularJS file -> ported files it imports
        for rel in sorted(angularjs):
            f = self._files.get(rel)
            for spec in self._relative_specs(f) if f else []:
                tf = self._module_file(f, spec)
                if portable(tf):
                    seeds.append(tf)
                    importers[rel].append(tf.rel)
        files: dict[str, _File] = {}
        edges: dict[str, list[str]] = {}
        queue = sorted({f.rel: f for f in seeds if portable(f)}.values(), key=lambda f: f.rel)
        while queue:
            f = queue.pop(0)
            if f.rel in files:
                continue
            files[f.rel] = f
            deps = []
            for spec in self._relative_specs(f):
                tf = self._module_file(f, spec)
                if portable(tf):
                    deps.append(tf.rel)
                    queue.append(tf)
            edges[f.rel] = _dedupe(deps)
        if not files:
            return
        # Anchored at the web project (stable when files are added), so ported files keep their relative layout.
        common = os.path.commonpath([str(self._project_root())] +
                                    [os.path.dirname(os.path.normpath(self.root / rel)) for rel in files])
        tokens = {(f.rel, cls): tok for tok, (f, cls) in sorted(downgraded.items(), reverse=True)}
        uid_of: dict[str, str] = {}
        for rel in sorted(files):
            f = files[rel]
            target = PORTED_DIR + "/" + os.path.relpath(os.path.normpath(self.root / rel), common).replace(os.sep, "/")
            if target.endswith(".js"):
                target = target[:-3] + ".ts"
            match = INJECTABLE_CLASS_RE.search(f.src.decode("utf-8", "replace"))
            cls = match.group(1) if match else None
            if cls:
                kind, name = UnitKind.SERVICE, tokens.get((rel, cls)) or camel(cls)
            else:
                kind, name = UnitKind.UTILITY, PurePosixPath(rel).name.rsplit(".", 1)[0]
            uid = self._new_id(kind, name)
            m.units[uid] = MigrationUnit(
                id=uid, name=name, kind=kind, source_file=rel, spans=[f.span(f.root)], class_name=cls or "",
                target_ts_path=target, ported_from=rel,
                ported_copy=not cls and rel.endswith(".ts") and self._types_only(f),
            )
            self._unit_files[uid] = f
            uid_of[rel] = uid
        for rel, deps in edges.items():
            self._import_deps[uid_of[rel]] += [uid_of[d] for d in deps]
        for uid in sorted(m.units):
            u = m.units[uid]
            if not u.ported_from:
                for file in sorted({s.file for s in u.spans}):
                    self._import_deps[uid] += [uid_of[d] for d in importers.get(file, [])]
        m.warnings.append(f"hybrid app: {len(files)} existing Angular file(s) are ported "
                          f"({sum(u.ported_copy for u in m.units.values())} copied as types only), "
                          f"{len(downgraded)} downgraded service(s)")

    def _relocate(self, registrations: list[_Registration]) -> list[_Registration]:
        """Registrations whose name or definition lives in another file:
        `.component(homeComponent.selector, homeComponent)`, `.config(HomeRouteConfig)`,
        `.service('homeDataService', homeDataService)` with the definition imported. The unit's code is the
        imported declaration, so the registration moves to that file."""
        out = []
        for reg in registrations:
            if reg.name is None and reg.name_expr is not None:
                ne = reg.name_expr
                if ne.type == "member_expression":
                    obj, prop = _member_parts(reg.file, ne)
                    hit = self._lookup(reg.file, reg.file.text(obj)) if obj is not None and obj.type == "identifier" else None
                    reg.name = _object_string(hit[0], _decl_value(hit[2]), prop) if hit and prop else None
                else:
                    hit = self._lookup(reg.file, reg.file.text(ne))
                    reg.name = hit[0].string_value(_decl_value(hit[2])) if hit else None
                if not reg.name:
                    self.manifest.warnings.append(
                        f"{reg.file.rel}:{reg.call.start_point[0] + 1}: .{reg.kind}({reg.file.text(reg.name_expr)}, ...) "
                        "names a unit this analyzer cannot resolve; it was skipped")
                    continue
            d = reg.definition
            if d is not None and d.type == "call_expression":  # `.directive('header', HeaderDirective.factory())`
                obj, _ = _member_parts(reg.file, d.child_by_field_name("function"))
                hit = self._lookup(reg.file, reg.file.text(obj)) if obj is not None and obj.type == "identifier" else None
                if hit is not None and hit[2].type in ("class_declaration", "abstract_class_declaration"):
                    tf, _, decl = hit
                    if tf is not reg.file:
                        reg.file, reg.call = tf, _statement(decl)
                    reg.definition = decl
                    out.append(reg)
                    continue
            if d is not None and d.type == "identifier" and reg.file.text(d) not in self._index(reg.file).decls:
                hit = self._import(reg.file, reg.file.text(d))
                if hit is not None:
                    tf, _, decl = hit
                    reg.file, reg.call, reg.definition = tf, _statement(decl), _decl_value(decl)
            out.append(reg)
        return out

    def _build_units(self, registrations: list[_Registration]) -> None:
        m = self.manifest
        routing_blocks: list[tuple[_Registration, _Resolved]] = []
        bootstrap_blocks: list[tuple[_Registration, _Resolved]] = []
        controller_refs: dict[str, str] = {}  # unit id -> controller name it delegates to

        for reg in registrations:
            f = reg.file
            idx = self._index(f)
            res = _resolve_definition(f, idx, reg.definition, resolver=self._import)
            args_node = reg.call.child_by_field_name("arguments")
            spans = [f.span(args_node if args_node is not None else reg.call)] + res.spans

            if reg.kind in BLOCK_KINDS:
                is_routing = bool(ROUTING_TOKENS & set(res.tokens)) or bool(_find_routes(f, res.body_nodes))
                (routing_blocks if is_routing else bootstrap_blocks).append((reg, res))
                continue

            kind = REGISTRATION_KINDS[reg.kind]
            uid = self._new_id(kind, reg.name or "anonymous")
            template_url, inline, ctrl_ref = _find_templates(f, res.body_nodes)
            unit = MigrationUnit(
                id=uid,
                name=reg.name or "anonymous",
                kind=kind,
                module=reg.module,
                source_file=f.rel,
                spans=_dedupe_spans(spans),
                di_tokens=_dedupe(res.tokens),
                template_url=template_url,
                inline_template=inline,
            )
            if template_url:
                resolved = self._resolve_template(template_url, f.rel)
                if resolved:
                    unit.template_files.append(resolved)
                else:
                    m.warnings.append(f"{uid}: templateUrl '{template_url}' not found in source tree")
            m.units[uid] = unit
            self._unit_files[uid] = f
            ref = res.controller_ref or ctrl_ref
            if ref and kind in (UnitKind.COMPONENT, UnitKind.DIRECTIVE):
                controller_refs[uid] = ref

        self._absorb_controllers(controller_refs)
        self._build_routing_unit(routing_blocks)
        self._build_app_root(bootstrap_blocks)

    def _units_named(self, name: str, kinds: set[UnitKind]) -> list[MigrationUnit]:
        return [u for u in self.manifest.units.values() if u.name == name and u.kind in kinds]

    def _absorb_controllers(self, controller_refs: dict[str, str]) -> None:
        """`component('x', {controller: 'XCtrl'})`: fold the named controller into the component."""
        m = self.manifest
        for uid, ref in sorted(controller_refs.items()):
            owners = self._units_named(ref, {UnitKind.CONTROLLER})
            if not owners:
                continue
            ctrl = owners[0]
            comp = m.units[uid]
            comp.spans = _dedupe_spans(comp.spans + ctrl.spans)
            comp.di_tokens = _dedupe(comp.di_tokens + ctrl.di_tokens)
            comp.template_files = _dedupe(comp.template_files + ctrl.template_files)
            if ctrl.id in m.units and not self._controller_used_elsewhere(ctrl.name, uid, controller_refs):
                del m.units[ctrl.id]
                m.warnings.append(f"{ctrl.id} folded into {uid} (registered controller used as its controller)")

    @staticmethod
    def _controller_used_elsewhere(name: str, uid: str, refs: dict[str, str]) -> bool:
        return any(r == name and other != uid for other, r in refs.items())

    def _build_routing_unit(self, blocks: list[tuple[_Registration, _Resolved]]) -> None:
        if not blocks:
            return
        m = self.manifest
        unit = MigrationUnit(id=ROUTING_ID, name="AppRoutes", kind=UnitKind.ROUTING)
        for reg, res in blocks:
            f = reg.file
            args_node = reg.call.child_by_field_name("arguments")
            unit.spans += [f.span(args_node if args_node is not None else reg.call)] + res.spans
            unit.di_tokens += res.tokens
            unit.module = unit.module or reg.module
            unit.source_file = unit.source_file or f.rel
            for route in _find_routes(f, res.body_nodes):
                if route.template_url:
                    route.template_file = self._resolve_template(route.template_url, f.rel)
                unit.routes.append(route)
        unit.spans = _dedupe_spans(unit.spans)
        unit.di_tokens = _dedupe(unit.di_tokens)
        m.units[ROUTING_ID] = unit

        # Pair route templates with the controllers they render (the classic AngularJS pairing).
        for route in unit.routes:
            if route.controller and route.template_file:
                for ctrl in self._units_named(route.controller, {UnitKind.CONTROLLER}):
                    if route.template_file not in ctrl.template_files:
                        ctrl.template_files.append(route.template_file)

    def _build_app_root(self, blocks: list[tuple[_Registration, _Resolved]]) -> None:
        m = self.manifest
        unit = MigrationUnit(id=APP_ROOT_ID, name="AppComponent", kind=UnitKind.APP_ROOT)
        for reg, res in blocks:
            f = reg.file
            args_node = reg.call.child_by_field_name("arguments")
            unit.spans += [f.span(args_node if args_node is not None else reg.call)] + res.spans
            unit.di_tokens += res.tokens
            unit.source_file = unit.source_file or f.rel
        unit.spans = _dedupe_spans(unit.spans)
        unit.di_tokens = _dedupe(unit.di_tokens)
        shell = self._find_shell_html()
        if shell:
            unit.template_files.append(shell)
        roots = [mod for mod in m.modules if not any(mod in reqs for reqs in m.modules.values())]
        unit.module = sorted(roots)[0] if roots else None
        if blocks or shell or m.modules:
            m.units[APP_ROOT_ID] = unit

    def _find_shell_html(self) -> str | None:
        with_ng_app = [rel for rel, html in self._html.items() if re.search(r"\bng-app\b|data-ng-app\b", html)]
        if with_ng_app:
            return sorted(with_ng_app, key=lambda r: (r.count("/"), r))[0]
        index = [rel for rel in self._html if PurePosixPath(rel).name == "index.html"]
        return sorted(index, key=lambda r: (r.count("/"), r))[0] if index else None

    def _resolve_template(self, url: str, from_file: str) -> str | None:
        url = url.split("?")[0].lstrip("/")
        candidates = [
            PurePosixPath(url).as_posix(),
            (PurePosixPath(from_file).parent / url).as_posix(),
        ]
        for c in candidates:
            norm = _normpath(c)
            if norm in self._html:
                return norm
        norm_url = _normpath(url)
        matches = [rel for rel in self._html if rel.endswith("/" + norm_url) or rel == norm_url]
        if not matches:  # templateUrl relative to a served root such as app/ or src/
            tail = "/".join(norm_url.split("/")[1:])
            matches = [rel for rel in self._html if tail and (rel == tail or rel.endswith("/" + tail))]
        if not matches:  # Windows-hosted apps: paths are case-insensitive (`./error/x.html` for `Error/x.html`)
            low = {rel.lower(): rel for rel in self._html}
            for c in candidates + [norm_url, "/".join(norm_url.split("/")[1:])]:
                hit = low.get(_normpath(c).lower())
                if hit:
                    return hit
            lows = [rel for rel in self._html if rel.lower().endswith("/" + norm_url.lower())]
            matches = lows
        return sorted(matches, key=lambda r: (len(r), r))[0] if matches else None

    def _pair_ng_controller_templates(self) -> None:
        """Templates using ng-controller="X as vm" belong to controller X."""
        pattern = re.compile(r"""ng-controller\s*=\s*["']\s*([A-Za-z_$][\w$]*)""")
        shell = self._find_shell_html()
        for rel, html in sorted(self._html.items()):
            if rel == shell:  # the app shell's ng-controller (if any) is handled by the app root
                continue
            for name in pattern.findall(html):
                for ctrl in self._units_named(name, {UnitKind.CONTROLLER}):
                    if rel not in ctrl.template_files:
                        ctrl.template_files.append(rel)

    def _pair_dialog_templates(self) -> None:
        """`$uibModal.open({templateUrl: 'x.html', controller: 'XCtrl'})` and similar objects outside route
        tables. When a service opens the dialog, the dialog (template and controller) is migrated with that
        service. When a view opens it, the template is the controller's view."""
        m = self.manifest
        routed = {r.controller for u in m.units.values() for r in u.routes if r.controller}
        for rel in sorted(self._files):
            f = self._files[rel]
            for n in _walk(f.root):
                if n.type != "object":
                    continue
                vals: dict[str, str | None] = {}
                for pair in n.named_children:
                    if pair.type == "pair":
                        vals[_pair_key(f, pair) or ""] = f.string_value(pair.child_by_field_name("value"))
                if "url" in vals or not vals.get("templateUrl") or not vals.get("controller"):
                    continue
                tpl = self._resolve_template(vals["templateUrl"] or "", rel)
                ctrls = self._units_named((vals["controller"] or "").split(" as ")[0].strip(), {UnitKind.CONTROLLER})
                if not tpl or len(ctrls) != 1:
                    continue
                ctrl, owner_id = ctrls[0], self._owner_of(rel, n.start_byte)
                owner = m.units.get(owner_id or "")
                if owner is not None and owner.kind not in VIEW_KINDS and owner.kind != UnitKind.ROUTING:
                    if ctrl.name in routed or [t for t in ctrl.template_files if t != tpl]:
                        continue  # the controller has a life of its own
                    if tpl not in owner.template_files:
                        owner.template_files.append(tpl)
                    owner.spans = _dedupe_spans(owner.spans + ctrl.spans)
                    ctrl.template_files = []
                    ctrl.inlined = (f"dialog controller opened by {owner.id} with {tpl}; the dialog is migrated "
                                    "together with that unit")
                elif tpl not in ctrl.template_files:
                    ctrl.template_files.append(tpl)

    def _build_route_pages(self) -> None:
        """A route that renders a template with no controller or component of its own gets a `page` unit:
        a routed component whose template is that file. Without it the route has nothing to load."""
        m = self.manifest
        routing = m.units.get(ROUTING_ID)
        if routing is None:
            return
        # A controller rendered by several routes with different templates: an Angular component has one
        # template, so the first route keeps the controller and each other template becomes a page that
        # carries the controller's code as context.
        first_template: dict[str, str] = {}
        for route in routing.routes:
            if not (route.controller and route.template_file):
                continue
            ctrls = self._units_named(route.controller, {UnitKind.CONTROLLER})
            if len(ctrls) != 1:
                continue
            ctrl = ctrls[0]
            seen = first_template.setdefault(ctrl.id, route.template_file)
            if seen == route.template_file:
                continue
            if route.template_file in ctrl.template_files:
                ctrl.template_files.remove(route.template_file)
            unit = self._new_page(routing, route)
            unit.spans = list(ctrl.spans)
            unit.di_tokens = list(ctrl.di_tokens)
            route.page_unit = unit.id

        for route in routing.routes:
            if not route.template_file or route.controller or route.component or route.page_unit:
                continue
            owners = [u for u in m.units.values() if route.template_file in u.template_files and u.kind != UnitKind.PAGE]
            if len(owners) == 1 and owners[0].kind in (UnitKind.CONTROLLER, UnitKind.COMPONENT):
                route.page_unit = owners[0].id  # e.g. the template's single ng-controller
                continue
            existing = [u for u in m.units.values() if u.kind == UnitKind.PAGE and route.template_file in u.template_files]
            if existing:
                route.page_unit = existing[0].id
                continue
            route.page_unit = self._new_page(routing, route).id
        self._inherit_parent_controllers(routing)

    def _inherit_parent_controllers(self, routing: MigrationUnit) -> None:
        """A ui-router parent state whose template is only a `<ui-view>` but which names a controller: that
        controller's scope is what its child states' templates bind to. Each child page carries the
        controller's code, and the parent route renders its children directly."""
        m = self.manifest
        by_state = {r.state_name: r for r in routing.routes if r.state_name}

        def parent(r):
            name = r.parent_state or (r.state_name.rsplit(".", 1)[0] if r.state_name and "." in r.state_name else None)
            return by_state.get(name) if name else None

        heirs: dict[str, list[str]] = {}
        for route in routing.routes:
            page = m.units.get(route.page_unit or "")
            if page is None or page.kind != UnitKind.PAGE:
                continue
            anc = parent(route)
            while anc is not None:
                if anc.controller and not anc.template_file:
                    ctrls = self._units_named(anc.controller, {UnitKind.CONTROLLER})
                    if len(ctrls) == 1:
                        page.spans = _dedupe_spans(page.spans + ctrls[0].spans)
                        page.di_tokens = _dedupe(page.di_tokens + ctrls[0].di_tokens)
                        heirs.setdefault(ctrls[0].id, []).append(page.id)
                anc = parent(anc)
        for cid, pages in sorted(heirs.items()):
            ctrl = m.units[cid]
            if ctrl.template_files:
                continue
            for r in routing.routes:
                if r.controller == ctrl.name and not r.template_file:
                    r.controller = None
            ctrl.inlined = (f"controller of an abstract parent state; its code is migrated into the child pages "
                            f"{', '.join(sorted(set(pages)))}")

    def _new_page(self, routing: MigrationUnit, route) -> MigrationUnit:
        label = route.state_name or re.sub(r"/:[^/]+", "", route.path or "").strip("/") or "home"
        name = camel(re.sub(r"[^A-Za-z0-9]+", " ", label)) + "Page"
        unit = MigrationUnit(
            id=self._new_id(UnitKind.PAGE, name), name=name, kind=UnitKind.PAGE,
            module=routing.module, source_file=route.template_file, template_files=[route.template_file],
        )
        self.manifest.units[unit.id] = unit
        return unit

    def _follow_includes(self) -> None:
        """Partials pulled in by ng-include="'x.html'" (or any attribute naming a project .html file, such as
        include-with-scope="x.html") are part of the including unit's view, so they join its templates.
        A partial that is already another unit's template stays with that unit."""
        m = self.manifest
        # Directives that only load the HTML file their attribute names (templateUrl: (el, attrs) =>
        # attrs.x) have no Angular equivalent; their static call sites are inlined below instead.
        loader = re.compile(r"templateUrl\s*:\s*function\s*\([^)]*\)\s*\{\s*return\s+[\w$]+\.[\w$]+\s*;?\s*\}")
        for u in m.units.values():
            if u.kind == UnitKind.DIRECTIVE and not u.template_files:
                src = "\n".join(self._files[sp.file].src[sp.start_byte : sp.end_byte].decode("utf-8", "replace")
                                for sp in u.spans if sp.file in self._files)
                if loader.search(src):
                    u.inlined = (f"`{kebab(u.name)}=\"file.html\"` loads a template chosen at runtime; the engine inlines "
                                 "every static use into the template that contains it, so no Angular code is needed")
        # Any quoted project .html path in the markup: ng-include="'x.html'", include-with-scope="x.html",
        # ng-click="open('modal.html')" (dialogs opened with a template chosen in the view).
        attr = re.compile(r"""['"]\s*([\w./-]+\.html)\s*['"]""")
        dynamic = re.compile(r"""ng-include\s*=\s*["'](?!\s*')([^"']+)["']""")
        owned = {t: u.id for u in sorted(m.units.values(), key=lambda u: u.id) for t in u.template_files}
        for u in sorted(m.units.values(), key=lambda u: u.id):
            queue = list(u.template_files)
            while queue:
                rel = queue.pop(0)
                html = self._html.get(rel, "")
                for url in attr.findall(html):
                    inc = self._resolve_template(url, rel)
                    if not inc or inc in u.template_files:
                        continue
                    if owned.get(inc, u.id) != u.id:
                        # Another unit renders this partial: use that unit's element instead of the markup.
                        u.included_units.setdefault(inc, owned[inc])
                        continue
                    u.template_files.append(inc)
                    queue.append(inc)
                for expr in dynamic.findall(html):
                    m.warnings.append(f"{u.id}: dynamic ng-include \"{expr.strip()}\" in {rel} cannot be resolved statically")

    def _find_requires(self) -> None:
        """`require: '^parent'` (or '^^', '?^', arrays of them): the directive talks to an ancestor directive's
        controller, so it depends on that unit, and the parent's prompt shows what its children call."""
        m = self.manifest
        by_name = {u.name: u.id for u in sorted(m.units.values(), key=lambda x: x.id)
                   if u.kind in (UnitKind.DIRECTIVE, UnitKind.COMPONENT)}
        req = re.compile(r"""\brequire\s*:\s*(\[[^\]]*\]|(['"])[^'"]*\2|\{[^}]*\})""")
        for u in sorted(m.units.values(), key=lambda x: x.id):
            if u.kind not in (UnitKind.DIRECTIVE, UnitKind.COMPONENT):
                continue
            src = "\n".join(self._files[sp.file].src[sp.start_byte: sp.end_byte].decode("utf-8", "replace")
                            for sp in u.spans if sp.file in self._files)
            for match in req.finditer(src):
                for name in re.findall(r"""['"][?^]*([A-Za-z_$][\w$]*)['"]""", match.group(1)):
                    target = by_name.get(name)
                    if target and target != u.id and target not in u.requires:
                        u.requires.append(target)

    def _find_view_shapes(self) -> None:
        """Directives that render a template: element or attribute? An attribute directive with a template and
        `transclude` (e.g. `<div class="col-lg-6" ba-panel ba-panel-title="x">`) wraps its element's content;
        Angular needs a component with an attribute selector for that, not a @Directive."""
        m = self.manifest
        all_html = "\n".join(self._html.values())
        for u in sorted(m.units.values(), key=lambda x: x.id):
            if u.kind != UnitKind.DIRECTIVE or u.inlined:
                continue
            src = "\n".join(self._files[sp.file].src[sp.start_byte: sp.end_byte].decode("utf-8", "replace")
                            for sp in u.spans if sp.file in self._files)
            has_template = bool(u.template_files or u.inline_template or re.search(r"\btemplate(Url)?\s*:", src))
            if not has_template:
                continue
            u.has_view = True
            if re.search(r"\breplace\s*:\s*true", src):
                root = self._template_root(u)
                if root is not None:
                    u.host_tag, u.host_attrs = root
                    u.attribute_component = True
                    continue
            restrict = re.search(r"""\brestrict\s*:\s*['"]([A-Za-z]+)['"]""", src)
            letters = restrict.group(1).upper() if restrict else "EA"
            legacy = kebab(u.name)
            as_element = bool(re.search(rf"<{re.escape(legacy)}(?![\w-])", all_html))
            if "A" in letters and ("E" not in letters or not as_element):
                u.attribute_component = True

    def _template_root(self, u: MigrationUnit) -> tuple[str, str] | None:
        """(tag, attribute text) of a static template's single root element."""
        html = self._html.get(u.template_files[0], "") if u.template_files else (u.inline_template or "")
        html = re.sub(r"<!--.*?-->", "", html, flags=re.S).strip()
        m = re.match(r"<([a-zA-Z][\w-]*)((?:\s+[^>]*?)?)\s*(/?)>", html)
        if not m or "{{" in m.group(1):
            return None
        return m.group(1).lower(), re.sub(r"\s+", " ", m.group(2)).strip()

    def _skip_unused_views(self) -> None:
        """A directive or component that no template in the app uses (by element or attribute) and no route
        renders does nothing at runtime: it gets no task."""
        m = self.manifest
        used = {d for u in m.units.values() for d in u.internal_deps}
        all_html = "\n".join(self._html.values()) + "\n".join(u.inline_template or "" for u in m.units.values())
        tags = {t.lower() for t in re.findall(r"<([a-zA-Z][\w-]*)", all_html)}
        attrs = {a.lower() for a in re.findall(r"[\s\[(]([a-zA-Z][\w-]*)(?=[\s=>/\])])", all_html)}
        js_text = "\n".join(f.src.decode("utf-8", "replace") for _, f in sorted(self._files.items()))
        for u in sorted(m.units.values(), key=lambda x: x.id):
            if u.kind not in (UnitKind.DIRECTIVE, UnitKind.COMPONENT) or u.inlined or u.id in used:
                continue
            legacy = kebab(u.name)
            # Markup built in JavaScript (template functions, $compile strings) counts too.
            if re.search(rf"<{re.escape(legacy)}(?![\w-])", js_text) or (
                    "-" in legacy and re.search(rf"(?<![\w-]){re.escape(legacy)}(?![\w-])", js_text)):
                continue
            if legacy in tags or legacy in attrs or any(legacy in kebab(c) for c in re.findall(r"[\w-]+", " ".join(
                    r.component or "" for x in m.units.values() for r in x.routes))):
                continue
            u.inlined = "not used by any template or route in the legacy app, so there is nothing to migrate"
            m.warnings.append(f"{u.id}: not used by any template or route; skipped")

    def _attach_events(self, events: list[tuple[str, int, EventUsage]]) -> None:
        m = self.manifest
        if not events:
            return
        for rel, byte, usage in events:
            owner = self._owner_of(rel, byte)
            usage.unit_id = owner
            contract = m.events.setdefault(usage.name, EventContract(name=usage.name))
            contract.via_root_scope = contract.via_root_scope or usage.via_root_scope
            bucket = contract.listeners if usage.verb == "$on" else contract.emitters
            if owner and owner not in bucket:
                bucket.append(owner)
            if owner:
                m.units[owner].events.append(usage)
            else:
                m.warnings.append(f"event '{usage.name}' at {rel}:{usage.line} is outside any registered unit")
        m.units[EVENT_BUS_ID] = MigrationUnit(id=EVENT_BUS_ID, name="EventBusService", kind=UnitKind.EVENT_BUS)

    def _owner_of(self, rel: str, byte: int) -> str | None:
        best: tuple[int, str] | None = None
        for uid, unit in self.manifest.units.items():
            for span in unit.spans:
                if span.file == rel and span.start_byte <= byte < span.end_byte:
                    size = span.end_byte - span.start_byte
                    if best is None or size < best[0]:
                        best = (size, uid)
        return best[1] if best else None

    # ---- dependency graph & tiers --------------------------------------- #

    def _resolve_dependencies(self) -> None:
        m = self.manifest
        injectables: dict[str, str] = {}
        for uid in sorted(m.units):
            u = m.units[uid]
            if u.kind in INJECTABLE_KINDS:
                injectables.setdefault(u.name, uid)
                if u.kind == UnitKind.PROVIDER:
                    injectables.setdefault(u.name + "Provider", uid)
            elif u.kind == UnitKind.FILTER:
                injectables.setdefault(u.name + "Filter", uid)

        for uid in sorted(m.units):
            u = m.units[uid]
            internal, builtin, external = [], [], []
            for tok in u.di_tokens:
                if tok in injectables and injectables[tok] != uid:
                    internal.append(injectables[tok])
                elif tok.startswith("$"):
                    builtin.append(tok)
                else:
                    external.append(tok)
            if u.events and u.id != EVENT_BUS_ID:
                internal.append(EVENT_BUS_ID)
            if u.kind == UnitKind.ROUTING:
                for r in u.routes:
                    if r.page_unit:
                        internal.append(r.page_unit)
                    for name in (r.controller, r.component):
                        for target in self._units_named(name or "", {UnitKind.CONTROLLER, UnitKind.COMPONENT}):
                            internal.append(target.id)
            if u.kind == UnitKind.APP_ROOT and ROUTING_ID in m.units:
                internal.append(ROUTING_ID)
            internal += self._template_usage(u)
            if u.kind != UnitKind.ROUTING:  # `$uibModal.open({component: 'aliasesModalComponent'})`
                for name in self._opened_components(u):
                    internal += [t.id for t in self._units_named(name, {UnitKind.COMPONENT}) if t.id != uid]
            internal += u.requires + [v for _, v in sorted(u.included_units.items())]
            internal += [d for d in self._import_deps.get(uid, []) if d != uid]
            u.internal_deps = _dedupe(internal)
            u.builtin_deps = _dedupe(builtin)
            u.external_deps = _dedupe(external)

    def _opened_components(self, unit: MigrationUnit) -> list[str]:
        names = []
        for span in unit.spans:
            f = self._files.get(span.file)
            if f is not None:
                code = f.src[span.start_byte:span.end_byte].decode("utf-8", "replace")
                names += re.findall(r"""\bcomponent\s*:\s*['"]([A-Za-z_$][\w$]*)['"]""", code)
        return sorted(set(names))

    def _template_usage(self, unit: MigrationUnit) -> list[str]:
        """Pipes, child components and attribute directives referenced from a unit's templates."""
        html = "\n".join(self._html.get(t, "") for t in unit.template_files) + (unit.inline_template or "")
        if not html.strip():
            return []
        used: list[str] = []
        pipes = set(re.findall(r"\|\s*([A-Za-z_$][\w$]*)", html))
        tags = {t.lower() for t in re.findall(r"<([a-zA-Z][\w-]*)", html)}
        attrs = {a.lower() for a in re.findall(r"\s([a-zA-Z][\w-]*)(?=[\s=>/])", html)}
        controllers = set(re.findall(r"""ng-controller\s*=\s*["']\s*([A-Za-z_$][\w$]*)""", html)) if unit.kind == UnitKind.PAGE else set()
        for other in sorted(self.manifest.units.values(), key=lambda x: x.id):
            if other.id == unit.id:
                continue
            if other.inlined:
                continue
            if other.kind == UnitKind.CONTROLLER and other.name in controllers:
                used.append(other.id)
                continue
            if other.kind == UnitKind.FILTER and other.name in pipes:
                used.append(other.id)
            elif other.kind in (UnitKind.COMPONENT, UnitKind.DIRECTIVE):
                legacy = kebab(other.name)
                if legacy in tags or (other.kind == UnitKind.DIRECTIVE and legacy in attrs):
                    used.append(other.id)
        return used

    def _break_cycles(self) -> None:
        """Iterative DFS in sorted order; every back edge is removed and recorded."""
        m = self.manifest
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {uid: WHITE for uid in m.units}
        for start in sorted(m.units):
            if color[start] != WHITE:
                continue
            stack = [(start, iter(sorted(m.units[start].internal_deps)))]
            color[start] = GRAY
            while stack:
                node, children = stack[-1]
                nxt = next(children, None)
                if nxt is None:
                    color[node] = BLACK
                    stack.pop()
                    continue
                if nxt not in color:
                    continue
                if color[nxt] == GRAY:
                    unit = m.units[node]
                    unit.internal_deps.remove(nxt)
                    unit.deferred_deps.append(nxt)
                    m.cycles_broken.append([node, nxt])
                    m.warnings.append(f"circular dependency broken: {node} -> {nxt} (deferred)")
                elif color[nxt] == WHITE:
                    color[nxt] = GRAY
                    stack.append((nxt, iter(sorted(m.units[nxt].internal_deps))))

    def _assign_tiers(self) -> None:
        m = self.manifest
        self._break_cycles()
        for uid in sorted(m.units):
            u = m.units[uid]
            tier = BASE_TIER[u.kind]
            if u.kind in SERVICE_KINDS and any(m.units[d].kind in SERVICE_KINDS for d in u.internal_deps):
                tier = 2
            u.tier = tier
        # Ported Angular files go after what they import (a helper may import a service).
        changed = True
        while changed:
            changed = False
            for uid in sorted(m.units):
                u = m.units[uid]
                if u.ported_from:
                    tier = max([u.tier] + [min(m.units[d].tier, 2) for d in u.internal_deps])
                    if tier != u.tier:
                        u.tier, changed = tier, True
        # A unit may only depend on units in the same or an earlier tier.
        for uid in sorted(m.units):
            u = m.units[uid]
            for dep in list(u.internal_deps):
                if m.units[dep].tier > u.tier:
                    u.internal_deps.remove(dep)
                    u.deferred_deps.append(dep)
                    m.warnings.append(
                        f"{uid} (tier {u.tier}) injects {dep} (tier {m.units[dep].tier}); dependency deferred"
                    )
        # Waves: Kahn levels over intra-tier edges.
        for t in sorted(TIER_LABELS):
            members = sorted(uid for uid, u in m.units.items() if u.tier == t)
            waves = _levels({uid: [d for d in m.units[uid].internal_deps if m.units[d].tier == t] for uid in members})
            for w, wave in enumerate(waves):
                for uid in wave:
                    m.units[uid].wave = w
            m.tiers.append(Tier(index=t, label=TIER_LABELS[t], waves=waves))

    # ---- target planning ------------------------------------------------ #

    def _plan_targets(self) -> None:
        used: set[str] = {u.target_ts_path for u in self.manifest.units.values() if u.ported_from}
        for uid in sorted(self.manifest.units):
            u = self.manifest.units[uid]
            if u.ported_from:  # planned when found: the mirrored path and the existing class name
                continue
            path, cls, selector = _plan(u)
            stem, ext = path[: -len(".ts")], ".ts"
            i = 2
            while path in used:
                path, i = f"{stem}-{i}{ext}", i + 1
            used.add(path)
            u.target_ts_path, u.class_name, u.selector = path, cls, selector

    # ---- dependencies outside the codebase ------------------------------- #

    def _third_party(self) -> None:
        m = self.manifest
        seen: set[str] = set()
        for manifest_name, keys in (("package.json", ("dependencies",)), ("bower.json", ("dependencies",))):
            path = self.root / manifest_name
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                m.warnings.append(f"could not parse {manifest_name}")
                continue
            for key in keys:
                for name, version in sorted((data.get(key) or {}).items()):
                    if name not in seen:
                        seen.add(name)
                        m.third_party.append(ThirdPartyDep(name=name, version=str(version), source=manifest_name))
        declared = set(m.modules)
        for requires in m.modules.values():
            for mod in requires:
                if mod not in declared and mod not in seen:
                    seen.add(mod)
                    m.third_party.append(ThirdPartyDep(name=mod, source="angular.module"))

    def _unpaired_templates(self) -> None:
        m = self.manifest
        used = {t for u in m.units.values() for t in u.template_files}
        used |= {r.template_file for u in m.units.values() for r in u.routes if r.template_file}
        m.unpaired_templates = sorted(rel for rel in self._html if rel not in used)

    def _coverage(self) -> None:
        """Legacy code that produced no unit: route configuration that yielded no routes, view templates no
        unit owns, views with no routes at all. A registration style the analyzer does not follow shows up
        here instead of as a quietly incomplete migration."""
        m = self.manifest
        gaps: list[str] = []
        owned = {s.file for u in m.units.values() for s in u.spans}
        routing = m.units.get(ROUTING_ID)
        route_files = {s.file for s in routing.spans} if routing else set()
        for rel in sorted(self._files):
            code = self._files[rel].src.decode("utf-8", "replace")
            if re.search(r"\$(state|route)Provider\b", code) and re.search(r"\.(state|when)\s*\(", code) \
                    and rel not in route_files:
                gaps.append(f"{rel} configures routes ($stateProvider/$routeProvider) but no route was read from it")
        views = [u for u in m.units.values() if u.kind in (UnitKind.COMPONENT, UnitKind.CONTROLLER, UnitKind.PAGE)]
        if views and not (routing and routing.routes):
            gaps.append(f"no routes were found, but the app has {len(views)} view unit(s): the new app would have "
                        "no pages to navigate to")
        templates = [t for t in m.unpaired_templates if not t.endswith(("index.html", "index.htm"))]
        if templates:
            gaps.append(f"{len(templates)} template(s) are used by no unit (dead, or registered in a way the analyzer "
                        f"does not follow): {', '.join(templates[:8])}{' ...' if len(templates) > 8 else ''}")
        silent = [rel for rel in sorted(self._files) if rel.endswith(".ts") and rel not in owned
                  and re.search(r"\bangular\b|\bng\.I[A-Z]", self._files[rel].src.decode("utf-8", "replace"))
                  and not rel.endswith((".module.ts", "index.ts"))]
        if silent:
            gaps.append(f"{len(silent)} AngularJS TypeScript file(s) belong to no unit: {', '.join(silent[:8])}"
                        f"{' ...' if len(silent) > 8 else ''}")
        m.coverage_gaps = gaps
        m.warnings += [f"coverage: {g}" for g in gaps]

    # ---- source extraction for prompts ---------------------------------- #

    def unit_source(self, unit: MigrationUnit) -> str:
        return render_unit_source(self.root, unit)


# --------------------------------------------------------------------------- #
# Module-level helpers
# --------------------------------------------------------------------------- #


def _normrel(p: str) -> str:
    """Like _normpath, but a path that leaves the root keeps its leading `..` parts."""
    parts: list[str] = []
    for part in p.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == ".." and parts and parts[-1] != "..":
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts)


def _normpath(p: str) -> str:
    parts: list[str] = []
    for part in p.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _dedupe_spans(spans: list[SourceSpan]) -> list[SourceSpan]:
    """Drop exact duplicates and spans fully contained in another span of the same file."""
    uniq = {(s.file, s.start_byte, s.end_byte): s for s in spans}
    out = []
    for key, s in uniq.items():
        contained = any(
            o is not s and o.file == s.file and o.start_byte <= s.start_byte and s.end_byte <= o.end_byte
            for o in uniq.values()
        )
        if not contained:
            out.append(s)
    return sorted(out, key=lambda s: (s.file, s.start_byte))


def _levels(graph: dict[str, list[str]]) -> list[list[str]]:
    remaining = {n: set(d for d in deps if d in graph) for n, deps in graph.items()}
    waves: list[list[str]] = []
    while remaining:
        ready = sorted(n for n, deps in remaining.items() if not deps)
        if not ready:  # cannot happen after cycle breaking; keep deterministic anyway
            ready = sorted(remaining)[:1]
        waves.append(ready)
        for n in ready:
            del remaining[n]
        for deps in remaining.values():
            deps.difference_update(ready)
    return waves


_FEATURE_NOISE = {"app", "src", "js", "scripts", "client", "public", "www", "source", "modules", "components"}


def _feature_dir(unit: MigrationUnit, default: str) -> str:
    if not unit.source_file:
        return default
    parts = list(PurePosixPath(unit.source_file).parent.parts)
    while parts and parts[0].lower() in _FEATURE_NOISE:
        parts.pop(0)
    return "/".join(kebab(p) for p in parts) or default


def _plan(u: MigrationUnit) -> tuple[str, str, str | None]:
    """Return (target ts path, exported class/symbol name, selector or pipe name)."""
    k = u.kind
    if k == UnitKind.EVENT_BUS:
        return "src/app/core/event-bus.service.ts", "EventBusService", None
    if k == UnitKind.ROUTING:
        return "src/app/app.routes.ts", "routes", None
    if k == UnitKind.APP_ROOT:
        return "src/app/app.component.ts", "AppComponent", "app-root"
    if k in (UnitKind.SERVICE, UnitKind.FACTORY, UnitKind.PROVIDER):
        base = _strip_suffix(u.name, ("Service", "Factory", "Provider", "Svc"))
        return f"src/app/{_feature_dir(u, 'core')}/{kebab(base)}.service.ts", f"{pascal(base)}Service", None
    if k in (UnitKind.CONSTANT, UnitKind.VALUE):
        return f"src/app/{_feature_dir(u, 'core')}/{kebab(u.name)}.constant.ts", u.name, None
    if k == UnitKind.UTILITY:
        return f"src/app/{_feature_dir(u, 'shared')}/{kebab(u.name)}.utils.ts", "", None
    if k == UnitKind.FILTER:
        base = _strip_suffix(u.name, ("Filter",))
        return f"src/app/{_feature_dir(u, 'shared')}/{kebab(base)}.pipe.ts", f"{pascal(base)}Pipe", camel(base)
    if k == UnitKind.CONTROLLER:
        base = _strip_suffix(u.name, ("Controller", "Ctrl"))
        return f"src/app/{_feature_dir(u, 'shared')}/{kebab(base)}.component.ts", f"{pascal(base)}Component", f"app-{kebab(base)}"
    if k == UnitKind.COMPONENT:
        base = _strip_suffix(u.name, ("Component",))
        return f"src/app/{_feature_dir(u, 'shared')}/{kebab(base)}.component.ts", f"{pascal(base)}Component", f"app-{kebab(base)}"
    if k == UnitKind.PAGE:
        base = _strip_suffix(u.name, ("Page",))
        return f"src/app/{_feature_dir(u, 'pages')}/{kebab(base)}-page.component.ts", f"{pascal(base)}PageComponent", f"app-{kebab(base)}-page"
    if k == UnitKind.DIRECTIVE:
        base = _strip_suffix(u.name, ("Directive",))
        if u.attribute_component:
            return f"src/app/{_feature_dir(u, 'shared')}/{kebab(base)}.component.ts", f"{pascal(base)}Component", f"[app{pascal(base)}]"
        if u.template_files or u.inline_template or u.has_view:
            return f"src/app/{_feature_dir(u, 'shared')}/{kebab(base)}.component.ts", f"{pascal(base)}Component", f"app-{kebab(base)}"
        return f"src/app/{_feature_dir(u, 'shared')}/{kebab(base)}.directive.ts", f"{pascal(base)}Directive", f"[app{pascal(base)}]"
    raise ValueError(f"unplanned kind {k}")


def render_unit_source(source_root: Path, unit: MigrationUnit) -> str:
    """The minimal legacy JS for a unit: its registration call plus resolved declarations."""
    chunks: list[str] = []
    cache: dict[str, bytes] = {}
    verb = _registration_verb(unit)
    for span in unit.spans:
        if span.file not in cache:
            cache[span.file] = (source_root / span.file).read_bytes()
        text = cache[span.file][span.start_byte : span.end_byte].decode("utf-8", errors="replace")
        header = f"// {span.file}:{span.start_line}-{span.end_line}"
        if text.startswith("(") and unit.kind != UnitKind.UTILITY:  # the registration's argument list
            header += f"  (registered via angular.module('{unit.module or '?'}').{verb})"
        chunks.append(f"{header}\n{text}")
    return "\n\n".join(chunks)


def _registration_verb(unit: MigrationUnit) -> str:
    return {
        UnitKind.SERVICE: "service",
        UnitKind.FACTORY: "factory",
        UnitKind.PROVIDER: "provider",
        UnitKind.CONTROLLER: "controller",
        UnitKind.DIRECTIVE: "directive",
        UnitKind.COMPONENT: "component",
        UnitKind.FILTER: "filter",
        UnitKind.CONSTANT: "constant",
        UnitKind.VALUE: "value",
    }.get(unit.kind, "config/run")


def analyze(source_root: Path) -> MigrationManifest:
    return Analyzer(source_root).run()


def write_manifest(manifest: MigrationManifest, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")


def load_manifest(path: Path) -> MigrationManifest:
    return MigrationManifest.model_validate_json(path.read_text(encoding="utf-8"))


def summarize(manifest: MigrationManifest) -> dict[int, dict[str, int]]:
    """tier -> {kind: count}, used by the CLI summary table."""
    out: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for u in manifest.units.values():
        out[u.tier][u.kind.value] += 1
    return {t: dict(v) for t, v in sorted(out.items())}
