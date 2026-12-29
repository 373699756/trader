"""Static import analysis for the active Trader business and delivery boundaries."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from tests.helpers.shared.python_source import ParseSourceTree

_CHECKOUT = Path(__file__).resolve().parents[3] / "src/trader"
_BUSINESSES = frozenset({"download", "training", "recommendation"})
_SHARED_APPLICATION_MODULES = frozenset(
    {
        "trader.infra.shutdown",
        "trader.infra.workers",
        "trader.infra.cache_contracts",
        "trader.infra.sqlite_observation",
        "trader.infra.serialization.canonical_codec",
    }
)
_SHARED_APPLICATION_SYMBOLS = {
    "trader.infra.workers": frozenset(
        {
            "WorkerExecutor",
            "ManagedWorkerExecutor",
            "WorkerResourceRejectedError",
            "SubmitOrReject",
            "SubmitWithBackpressure",
        }
    ),
    "trader.infra.shutdown": frozenset({"ShutdownDeadline", "ShutdownStep", "ShutdownBudget"}),
    "trader.infra.future_cleanup": frozenset({"CloseAfterFutures"}),
    # Context-local counters and lifecycle accounting; no database access capability.
    "trader.infra.sqlite_observation": frozenset({"SQLiteActivity", "SQLiteObservation", "IndependentSQLiteWork"}),
}
_READ_ONLY_MODULES = frozenset(
    {
        "trader.recommendation.application.pipeline.freeze_publish.read_only_queries",
        "trader.recommendation.application.pipeline.freeze_publish.event_stream",
    }
)
_RESOURCE_CREATION_OWNERS = {
    "trader.infra.workers.BoundedExecutor": frozenset({"trader.bootstrap"}),
    "concurrent.futures.ThreadPoolExecutor": frozenset({"trader.infra.workers"}),
    "concurrent.futures.ProcessPoolExecutor": frozenset(),
    "trader.infra.http_transport.RequestsHttpTransport": frozenset({"trader.bootstrap"}),
    "trader.infra.isolated_http.IsolatedHttpExecutor": frozenset({"trader.bootstrap"}),
    "trader.infra.clock.shanghai.ShanghaiClock": frozenset({"trader.bootstrap"}),
}


@dataclass(frozen=True)
class SourceImport:
    module: str
    member: str | None
    line: int
    deferred: bool = False
    type_checking: bool = False

    @property
    def targets(self) -> tuple[str, ...]:
        return (self.module, f"{self.module}.{self.member}") if self.member is not None else (self.module,)


def _import_module(node: ast.ImportFrom, package: str) -> str:
    module = node.module or ""
    if not node.level:
        return module
    parts = package.split(".")
    if node.level > len(parts):
        raise ValueError(f"relative import escapes package at line {node.lineno}")
    return ".".join((*parts[:len(parts) - node.level + 1], *((module,) if module else ())))


class _ImportVisitor(ast.NodeVisitor):
    def __init__(self, tree: ast.Module, package: str) -> None:
        self.imports: list[SourceImport] = []
        self._package = package
        self._deferred = False
        self._type_checking = False
        self._typing_aliases = {"typing"}
        self._type_checking_aliases = {"TYPE_CHECKING"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self._typing_aliases.update(
                    alias.asname or alias.name for alias in node.names if alias.name == "typing"
                )
            elif isinstance(node, ast.ImportFrom) and node.module == "typing":
                self._type_checking_aliases.update(
                    alias.asname or alias.name for alias in node.names if alias.name == "TYPE_CHECKING"
                )

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.append(SourceImport(alias.name, None, node.lineno, self._deferred, self._type_checking))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = _import_module(node, self._package)
        for alias in node.names:
            self.imports.append(SourceImport(module, alias.name, node.lineno, self._deferred, self._type_checking))

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        previous = self._deferred
        self._deferred = True
        self.generic_visit(node)
        self._deferred = previous

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_If(self, node: ast.If) -> None:
        test = node.test
        negated = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            test = test.operand
        type_guard = (
            isinstance(test, ast.Name)
            and test.id in self._type_checking_aliases
            or isinstance(test, ast.Attribute)
            and isinstance(test.value, ast.Name)
            and test.value.id in self._typing_aliases
            and test.attr == "TYPE_CHECKING"
        )
        previous = self._type_checking
        self._type_checking = previous or (type_guard and not negated)
        for child in node.body:
            self.visit(child)
        self._type_checking = previous or (type_guard and negated)
        for child in node.orelse:
            self.visit(child)
        self._type_checking = previous


def ParseSourceImports(source: str | ast.Module, module: str, *, is_package: bool = False) -> tuple[SourceImport, ...]:
    tree = ast.parse(source) if isinstance(source, str) else source
    visitor = _ImportVisitor(tree, module if is_package else module.rpartition(".")[0])
    visitor.visit(tree)
    return tuple(visitor.imports)


def SourceModuleName(path: Path, root: Path) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join((root.name, *parts))


@cache
def _checkout_imports(path: Path) -> tuple[SourceImport, ...]:
    return ParseSourceImports(ParseSourceTree(path), SourceModuleName(path, _CHECKOUT), is_package=path.name == "__init__.py")


def SourceImports(path: Path, root: Path) -> tuple[SourceImport, ...]:
    """Only checkout sources stay immutable when temporary directories are reused."""
    if root == _CHECKOUT:
        return _checkout_imports(path)
    return ParseSourceImports(
        path.read_text(encoding="utf-8"), SourceModuleName(path, root), is_package=path.name == "__init__.py"
    )


def SourceImportTargets(path: Path, root: Path) -> frozenset[str]:
    return frozenset(target for imported in SourceImports(path, root) for target in imported.targets)


class _ResourceCallVisitor(ast.NodeVisitor):
    def __init__(self, module: str, *, is_package: bool) -> None:
        self._module = module
        self._package = module if is_package else module.rpartition(".")[0]
        self._bindings: dict[str, str] = {}
        self.violations: list[str] = []

    def _qualified(self, node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return self._bindings.get(node.id, "")
        if isinstance(node, ast.Attribute):
            owner = self._qualified(node.value)
            return f"{owner}.{node.attr}" if owner else ""
        return ""

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._bindings[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = _import_module(node, self._package)
        for alias in node.names:
            if alias.name != "*":
                self._bindings[alias.asname or alias.name] = f"{module}.{alias.name}"

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        qualified = self._qualified(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self._bindings[target.id] = qualified

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for expression in (*node.decorator_list, *node.args.defaults, *(value for value in node.args.kw_defaults if value is not None)):
            self.visit(expression)
        previous = self._bindings
        self._bindings = dict(previous)
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            self._bindings.pop(argument.arg, None)
        for variadic in (node.args.vararg, node.args.kwarg):
            if variadic is not None:
                self._bindings.pop(variadic.arg, None)
        for statement in node.body:
            self.visit(statement)
        self._bindings = previous
        self._bindings.pop(node.name, None)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for expression in (*node.decorator_list, *node.bases, *(keyword.value for keyword in node.keywords)):
            self.visit(expression)
        previous = self._bindings
        self._bindings = dict(previous)
        for statement in node.body:
            self.visit(statement)
        self._bindings = previous
        self._bindings.pop(node.name, None)

    def visit_Call(self, node: ast.Call) -> None:
        target = self._qualified(node.func)
        allowed = _RESOURCE_CREATION_OWNERS.get(target)
        if allowed is not None and self._module not in allowed:
            self.violations.append(f"{node.lineno}: resource {target} created outside its composition owner")
        self.generic_visit(node)


def ResourceCreationViolations(source: str | ast.Module, module: str, *, is_package: bool = False) -> tuple[str, ...]:
    """Resolve imported constructor bindings, including aliases and module attributes."""
    visitor = _ResourceCallVisitor(module, is_package=is_package)
    visitor.visit(ast.parse(source) if isinstance(source, str) else source)
    return tuple(visitor.violations)


def BusinessSourceFiles(root: Path, layer: str) -> tuple[Path, ...]:
    files: list[Path] = []
    for business in sorted(_BUSINESSES):
        boundary = root / business / layer
        boundary_files = sorted(path for path in boundary.rglob("*.py") if path.name != "__init__.py")
        if not boundary_files:
            raise AssertionError(f"missing or empty active boundary: {business}/{layer}")
        files.extend(boundary_files)
    return tuple(files)


def LayerImportViolations(module: str, imports: tuple[SourceImport, ...]) -> tuple[SourceImport, ...]:
    return tuple(
        imported
        for imported in imports
        if imported.member == "*" or any(_forbidden_target(module, imported, target) for target in imported.targets)
    )


def _forbidden_target(module: str, imported: SourceImport, target: str) -> bool:
    owner = module.split(".")
    dependency = target.split(".")
    if len(owner) < 2:
        return False
    business, layer = owner[1], owner[2] if len(owner) > 2 else ""
    if business in _BUSINESSES and layer in {"domain", "application"} and dependency[0] == "flask":
        return True
    if len(dependency) < 2 or dependency[0] != "trader":
        return False
    target_owner, target_layer = dependency[1], dependency[2] if len(dependency) > 2 else ""
    head = _scoring_head(owner)
    target_head = _scoring_head(dependency)
    if head and target_head and head != target_head:
        return True
    delivery = {"http_api", "web", "entrypoints", "bootstrap"}
    if business in _BUSINESSES and layer in {"domain", "application"}:
        if target_owner in delivery:
            return True
        if business == "recommendation" and layer == "application" and target_owner in {"download", "training"}:
            # Existing immutable publication values are the only application
            # handoff from another business; implementation imports stay closed.
            return imported.module != "trader.training.domain.model_publication" or module not in {
                "trader.recommendation.application.ports.loaded_profile",
                "trader.recommendation.application.pipeline.local_score.model_capability",
            }
        if target_owner in _BUSINESSES:
            return target_layer in (
                {"application", "infra", "entrypoints"} if layer == "domain" else {"infra", "entrypoints"}
            )
        if target_owner == "infra":
            if layer == "domain":
                return imported.module != "trader.infra.serialization.canonical_codec"
            if business in {"download", "training"}:
                return imported.member not in _SHARED_APPLICATION_SYMBOLS.get(imported.module, frozenset())
            if imported.module == "trader.infra.sqlite_observation":
                return imported.member not in _SHARED_APPLICATION_SYMBOLS[imported.module]
            return imported.module not in _SHARED_APPLICATION_MODULES
    if business == "infra":
        return target_owner in delivery or target_owner in _BUSINESSES
    if business in _BUSINESSES and layer == "infra":
        return target_owner in delivery or target_owner in _BUSINESSES and target_layer == "entrypoints"
    if business in {"http_api", "web"}:
        if target_owner in {"infra", "bootstrap", "entrypoints", "download", "training"}:
            return True
        if target_owner == "recommendation":
            if imported.module == "trader.recommendation.application.research_boards":
                return imported.member != "ResearchBoards" or module not in {
                    "trader.http_api.route_services",
                    "trader.http_api.response.research_boards",
                }
            if imported.module == "trader.recommendation.application.history_quotes":
                return (module, imported.member) not in {
                    ("trader.http_api.handlers.product_handler", "HistoryQuoteMonth"),
                    ("trader.http_api.route_services", "HistoryQuotes"),
                }
            return target_layer != "domain" and imported.module not in _READ_ONLY_MODULES
    return False


def _scoring_head(module: list[str]) -> tuple[str, str, str] | None:
    if len(module) < 5 or module[3] not in {"tomorrow", "d25"} or module[4] not in {"v1", "v2", "v3", "v5"}:
        return None
    if tuple(module[1:3]) not in {("training", "infra"), ("recommendation", "application")}:
        return None
    return module[1], module[3], module[4]


def SourceBoundaryViolations(root: Path) -> tuple[str, ...]:
    return tuple(
        f"{path.relative_to(root)}:{imported.line} -> {imported.targets[-1]}"
        for path in sorted(root.rglob("*.py"))
        for imported in LayerImportViolations(SourceModuleName(path, root), SourceImports(path, root))
    )


def CoreIoViolations(tree: ast.Module, layer: str) -> tuple[str, ...]:
    aliases: dict[str, str] = {}
    violations: list[str] = []
    io_modules = {"flask", "requests", "sqlite3", "subprocess", "socket", "urllib", "http", "aiohttp", "httpx"}
    for node in ast.walk(tree):
        imported: tuple[str, ...] = ()
        if isinstance(node, ast.Import):
            imported = tuple(alias.name for alias in node.names)
            aliases.update(
                (alias.asname or alias.name.split(".")[0], alias.name if alias.asname else alias.name.split(".")[0])
                for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom):
            imported = (node.module or "",)
            aliases.update((alias.asname or alias.name, f"{node.module}.{alias.name}") for alias in node.names)
        if layer == "domain" and isinstance(node, (ast.Import, ast.ImportFrom)):
            violations.extend(
                f"{node.lineno}: external I/O import {name}" for name in imported if name.split(".")[0] in io_modules
            )

    def qualified_name(node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{qualified_name(node.value)}.{node.attr}"
        return ""

    file_operations = {
        "read_text",
        "read_bytes",
        "write_text",
        "write_bytes",
        "iterdir",
        "glob",
        "rglob",
        "mkdir",
        "unlink",
    }
    clock_reads = {"time.time", "time.monotonic", "time.perf_counter", "os.getenv", "os.environ.get"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = qualified_name(node.func)
        if name in {"json.load", "json.loads"}:
            violations.append(f"{node.lineno}: JSON decoding belongs at an explicit adapter")
        if layer == "domain" and (
            name in {"open", "builtins.open", *clock_reads}
            or isinstance(node.func, ast.Attribute)
            and node.func.attr in {*file_operations, "now", "today"}
        ):
            violations.append(f"{node.lineno}: domain file/configuration/clock access {name}")
    return tuple(violations)


def SourceImportGraph(root: Path, *, import_time_only: bool = False) -> dict[str, frozenset[str]]:
    modules = {SourceModuleName(path, root): path for path in sorted(root.rglob("*.py"))}
    graph: dict[str, frozenset[str]] = {}
    for module, path in modules.items():
        targets: set[str] = set()
        source_parts = module.split(".")
        initializing_packages = {".".join(source_parts[:index]) for index in range(1, len(source_parts))}
        for imported in SourceImports(path, root):
            if imported.type_checking or import_time_only and imported.deferred:
                continue
            for target in imported.targets:
                # Ancestors of this source are already initializing; other
                # package initializers are dependencies of a submodule import.
                parts = target.split(".")
                targets.add(target)
                targets.update(
                    prefix
                    for index in range(1, len(parts))
                    if (prefix := ".".join(parts[:index])) not in initializing_packages
                )
        graph[module] = frozenset(targets.intersection(modules) - {module})
    return graph


def ImportCycles(graph: Mapping[str, frozenset[str]]) -> tuple[tuple[str, ...], ...]:
    completed: set[str] = set()
    visiting: list[str] = []
    cycles: set[tuple[str, ...]] = set()

    def visit(module: str) -> None:
        if module in visiting:
            cycles.add((*visiting[visiting.index(module) :], module))
            return
        if module in completed:
            return
        visiting.append(module)
        for dependency in sorted(graph[module]):
            visit(dependency)
        visiting.pop()
        completed.add(module)

    for module in sorted(graph):
        visit(module)
    return tuple(sorted(cycles))


__all__ = [
    "BusinessSourceFiles",
    "CoreIoViolations",
    "ImportCycles",
    "LayerImportViolations",
    "ParseSourceImports",
    "ResourceCreationViolations",
    "SourceBoundaryViolations",
    "SourceImport",
    "SourceImportGraph",
    "SourceImportTargets",
    "SourceImports",
    "SourceModuleName",
]
